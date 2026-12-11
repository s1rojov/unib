"""Tahlil jarayoni (worker). Veb-ilova bilan faqat PostgreSQL orqali aloqa qiladi.

Supervisor bazadan jonli sessiyalarni o'qiydi va har biriga SessionRunner oqimini
ishga tushiradi. Runner kameraga ulanadi, kadrlarni xotirada tahlil qiladi va faqat
natijani bazaga yozadi. Sessiya yakunlanganini ko'rgach to'xtaydi.
"""
from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import timedelta

import numpy as np
from django.conf import settings
from django.db import close_old_connections, connections
from django.db.models import F
from django.utils import timezone

from core import services
from core.models import (
    CameraCheck,
    CameraEvent,
    HeadcountSample,
    RecognitionSettings,
    Session,
    Student,
    VisibilityInterval,
)

from .attention import HIDDEN, AttentionAccumulator, PitchBaseline, classify
from .engine import FaceEngine
from .hub import CameraHub, FaceMark
from .matcher import (
    RELIABLE,
    UNCERTAIN,
    UNKNOWN,
    Candidate,
    ConfirmationTracker,
    Decision,
    Gallery,
    MatchParams,
    VisibilityTracker,
    decide_frame,
    estimate_pitch_ratio,
    estimate_yaw_deg,
)
from .preview import PreviewServer
from .tracker import FaceTracker, HeadcountSampler

log = logging.getLogger("vision.worker")

HEARTBEAT_SECONDS = 2.0
GALLERY_RELOAD_SECONDS = 10.0
INTERVAL_FLUSH_SECONDS = 5.0
HEADCOUNT_SECONDS = 5.0
# Andoza hisoblash eng qimmat bosqich (~5 ms/yuz): 40 o'quvchida har kadrda hammasini hisoblash
# 5 kadr/s talabini buzadi. Tanilgan yuz kuzatiladi va sekundiga bir marta qayta tekshiriladi.
MAX_EMBED_PER_FRAME = 10
REVERIFY_SECONDS = 1.0
IDENTITY_TTL_SECONDS = 10.0  # shuncha vaqt qayta tasdiqlanmasa, ism kuzatuvdan olinadi
CONFIRM_MIN_GAP_SECONDS = 0.3
MIN_VOTE_SHARE = 0.6  # bitta odamning sifatli kadrlarida shu ulushi bitta o'quvchiga mos kelishi kerak


class SessionRunner(threading.Thread):
    def __init__(self, session_id: int, hub: CameraHub):
        super().__init__(name=f"session-{session_id}", daemon=True)
        self.session_id = session_id
        self.hub = hub
        self.hub_key = f"session-{session_id}"
        self.entry = None
        self.names: dict[int, str] = {}
        self.halt = threading.Event()
        # statistika
        self.frames = 0
        self.faces = 0
        self.unknown = 0
        self._proc_ms: list[float] = []
        self._fps_marks: list[float] = []
        self.uncertain_sent: dict[int, float] = {}

    # --- yordamchi DB yozuvlari (har bir oqim o'z ulanishidan foydalanadi) ---
    def _event(self, kind, attempt=0):
        if self.halt.is_set():
            return  # sessiya yopilgan — kechikkan hodisa yozilmaydi
        try:
            services.record_camera_event(self.camera_id, self.session_id, kind, attempt)
            if kind == CameraEvent.Kind.CONNECTED:
                services.set_session_status(self.session_id, Session.Status.ACTIVE)
            else:
                services.set_session_status(self.session_id, Session.Status.DISCONNECTED)
                Session.objects.filter(pk=self.session_id).update(reconnect_attempts=F("reconnect_attempts") + 1)
        except Exception:
            log.exception("session %s: event write failed", self.session_id)
        finally:
            connections.close_all()  # grabber oqimining ulanishi

    # FrameGrabber tinglovchisi
    def on_connect(self):
        self._event(CameraEvent.Kind.CONNECTED)

    def on_disconnect(self, attempt):
        self._event(CameraEvent.Kind.DISCONNECTED, attempt)

    def on_connect_failed(self, attempt):
        self._event(CameraEvent.Kind.CONNECT_FAILED, attempt)

    def run(self):
        entry = None
        try:
            s = Session.objects.select_related("camera").get(pk=self.session_id)
            if not s.is_live:
                return
            self.camera_id = s.camera_id
            cfg = RecognitionSettings.get()
            self.max_fps = max(0.5, cfg.max_fps)
            services.set_session_status(self.session_id, Session.Status.CONNECTING)
            url = s.camera.rtsp_url

            # Sanash uchun past chegara; tanishga faqat det_score_threshold dan o'tgan yuzlar kiradi
            engine = FaceEngine(det_score_threshold=min(cfg.det_score_threshold, cfg.headcount_score_threshold))
            self.setup(s, cfg)

            self.hub.reconnect_max = cfg.reconnect_max_seconds
            entry = self.entry = self.hub.acquire(self.camera_id, url, self.hub_key, listener=self)
            entry.session_id = self.session_id
            del url
            log.info("session %s: runner started camera=%s gallery=%d", self.session_id, self.camera_id, len(self.gallery))

            last_seq = 0
            next_hb = time.monotonic()
            next_gallery = time.monotonic() + GALLERY_RELOAD_SECONDS
            next_flush = time.monotonic() + INTERVAL_FLUSH_SECONDS
            next_count = time.monotonic() + HEADCOUNT_SECONDS
            min_period = 1.0 / self.max_fps
            last_proc = 0.0

            while not self.halt.is_set():
                now_m = time.monotonic()
                if now_m >= next_hb:
                    next_hb = now_m + HEARTBEAT_SECONDS
                    if not self._heartbeat():
                        self.halt.set()
                        break
                if now_m >= next_gallery:
                    next_gallery = now_m + GALLERY_RELOAD_SECONDS
                    self.gallery = self._load_gallery()
                if now_m >= next_flush:
                    next_flush = now_m + INTERVAL_FLUSH_SECONDS
                    self.visibility.expire(timezone.now())
                    self._flush_intervals()
                    self._flush_attention()
                if now_m >= next_count:
                    next_count = now_m + HEADCOUNT_SECONDS
                    self._flush_headcount()

                frame, frame_time, seq = entry.grabber.latest()
                if frame is None or seq == last_seq or (now_m - last_proc) < min_period:
                    self.halt.wait(0.01)
                    continue
                last_seq, last_proc = seq, now_m
                t0 = time.perf_counter()
                self._process(engine, frame, frame_time)
                del frame
                self._proc_ms.append((time.perf_counter() - t0) * 1000.0)
                self._fps_marks.append(time.monotonic())
        except Exception:
            log.exception("session %s: runner crashed", self.session_id)
        finally:
            if entry is not None:
                if entry.session_id == self.session_id:
                    entry.session_id = None
                    entry.marks = []
                    entry.people = None
                self.hub.release(self.camera_id, self.hub_key, listener=self)
            try:
                if hasattr(self, "visibility"):
                    self.visibility.close_all()
                    self._flush_intervals()
                if hasattr(self, "attention"):
                    self._flush_attention()
                if hasattr(self, "headcount"):
                    self._flush_headcount()
                self._heartbeat(final=True)
            except Exception:
                log.exception("session %s: final flush failed", self.session_id)
            self.gallery = None  # andozalar xotiradan tushiriladi
            connections.close_all()
            log.info("session %s: runner stopped", self.session_id)

    def setup(self, s: Session, cfg: RecognitionSettings):
        """Tahlil holatini tayyorlaydi (kamerasiz — testlarda ham shu ishlatiladi)."""
        self.class_id = s.school_class_id
        self.params = MatchParams.from_settings(cfg)
        self.detect_max_width = cfg.detect_max_width
        self.det_score = cfg.det_score_threshold
        self.frontal_max_yaw = cfg.frontal_max_yaw_deg
        self.head_down_delta = cfg.head_down_delta
        self.tracker = FaceTracker(hold_seconds=cfg.headcount_hold_seconds)
        self.headcount = HeadcountSampler()
        self.attention = AttentionAccumulator(origin=s.started_at.timestamp())
        self.pitch = PitchBaseline()
        self.confirm = ConfirmationTracker(self.params.confirm_frames, self.params.confirm_window_seconds,
                                           CONFIRM_MIN_GAP_SECONDS)
        # Qayta ishga tushganda (worker restart) avval tasdiqlanganlar qayta hisoblanmaydi
        self.confirm.confirmed |= set(
            s.records.filter(camera_status="recognized").values_list("student_id", flat=True)
        )
        self.visibility = VisibilityTracker(self.params.visibility_gap_seconds)
        self.gallery = self._load_gallery()

    def _load_gallery(self) -> Gallery:
        ids, vecs = services.load_gallery_rows(self.class_id)
        # F-20: xatti-harakat faqat roziligi bor oʻquvchi uchun yigʻiladi; oʻqituvchi belgisi ham shu yerda yangilanadi
        self.consented = services.behavior_consented_ids(self.class_id)
        self._refresh_watch()
        self.names = dict(Student.objects.filter(school_class_id=self.class_id).values_list("id", "full_name"))
        return Gallery(ids, vecs)

    def _refresh_watch(self):
        self._watch_confirmed = len(self.confirm.confirmed)
        self.watch = services.behavior_watch_ids(self.session_id, self.consented, self.confirm.confirmed)
        self.attention.retain(self.watch)
        self.pitch.retain(self.consented)

    def _process(self, engine: FaceEngine, frame: np.ndarray, frame_time):
        faces = engine.detect(frame, self.detect_max_width)
        self.frames += 1
        self.faces += len(faces)
        t = frame_time.timestamp()
        # 1) Odam soni: andoza kerak emas, faqat ramkalar va boshning yo'nalishi
        tracks = self.tracker.update([tuple(float(v) for v in row[:4]) for row in faces], t)
        for tr, row in zip(tracks, faces):
            tr.frontal = estimate_yaw_deg(row[4:14]) <= self.frontal_max_yaw
            if tr.student_id is not None and t - tr.verified_at > IDENTITY_TTL_SECONDS:
                tr.student_id = None
        # 2) Ism: faqat sinfda yuz rasmi bor o'quvchilar bo'lsa
        if len(self.gallery):
            self._recognize(engine, frame, frame_time, t, tracks, faces)
        self.headcount.add(self.tracker, t, self.confirm.confirmed)
        # 3) Jonli ko'rish belgilari (faqat xotirada)
        if self.entry is not None:
            self.entry.marks = [self._mark(tr, row) for tr, row in zip(tracks, faces)]
            self.entry.people = len(self.tracker.present(t))
            self.entry.marks_at = time.monotonic()

    def _recognize(self, engine, frame, frame_time, t, tracks, faces):
        p = self.params
        # Juda kichik yuzlar uchun andoza hisoblanmaydi (CPU tejash) — ular baribir ishonchsiz
        skip_below = p.min_face_px * 0.6
        due = [
            (tr.analyzed_at, i)
            for i, (tr, row) in enumerate(zip(tracks, faces))
            if row[14] >= self.det_score and min(row[2], row[3]) >= skip_below
            and (tr.student_id is None or t - tr.analyzed_at >= REVERIFY_SECONDS)
        ]
        due.sort()  # eng uzoq tekshirilmagan yuz birinchi
        picked, candidates = [], []
        for _, i in due[:MAX_EMBED_PER_FRAME]:
            df = engine.analyze(frame, faces[i])
            q_ok = df.quality.passes(p.min_face_px, p.min_blur_var, p.max_yaw_deg)
            candidates.append(Candidate(q_ok, *self.gallery.best_two(df.feature)))
            picked.append((tracks[i], q_ok))
            tracks[i].analyzed_at = t
        for d, (tr, q_ok) in zip(decide_frame(candidates, p), picked):
            name = self.names.get(d.student_id, "") if d.student_id else ""
            stable = False
            if q_ok:
                stable = tr.vote(d.student_id if d.kind == RELIABLE else None) >= MIN_VOTE_SHARE
            if d.kind == RELIABLE and not stable:
                d = Decision(UNCERTAIN, d.student_id, d.score)
            if d.kind == RELIABLE:
                # Kuzatuvdagi boshqa ism — odam almashgan: yangi moslik ustun
                self.tracker.identify(tr, d.student_id, t)
                if self.confirm.add(d.student_id, frame_time):
                    if services.camera_mark_recognized(self.session_id, d.student_id, frame_time, d.score):
                        log.info("session %s: student %s recognized score=%.3f",
                                 self.session_id, d.student_id, d.score)
                tr.mark = ("reliable", f"{name} {d.score:.2f}", q_ok)
            elif d.kind == UNCERTAIN:
                if d.student_id not in self.confirm.confirmed:
                    prev = self.uncertain_sent.get(d.student_id, -1.0)
                    if d.score > prev + 0.01:
                        self.uncertain_sent[d.student_id] = d.score
                        services.camera_mark_uncertain(self.session_id, d.student_id, frame_time, d.score)
                tr.mark = ("uncertain", f"? {name} {d.score:.2f}", q_ok)
            else:
                self.unknown += 1
                tr.mark = ("unknown", "notanish", True) if q_ok else ("low_quality", "sifat past", False)
        # F-14: ko'rinish faqat tasdiqlangan o'quvchiga yoziladi (bir kadrlik xato moslik kirmaydi)
        for tr in tracks:
            if tr.student_id in self.confirm.confirmed:
                self.visibility.observe(tr.student_id, frame_time)
        self._observe_behavior(tracks, faces, t)

    def _observe_behavior(self, tracks, faces, t):
        """F-20: kamera tanigan yoki oʻqituvchi «Keldi» degan (va roziligi bor) oʻquvchi qayoqqa qaragani."""
        if len(self.confirm.confirmed) != self._watch_confirmed:
            self._refresh_watch()  # yangi tasdiqlangan oʻquvchi — 10 s kutmasdan kuzatiladi
        seen = set()
        for tr, row in zip(tracks, faces):
            sid = tr.student_id
            # Juda kichik yuzda tayanch nuqtalar ishonchsiz — bosh yoʻnalishi hisoblanmaydi
            if sid not in self.watch or min(row[2], row[3]) < self.params.min_face_px:
                continue
            seen.add(sid)
            landmarks = row[4:14]
            yaw = estimate_yaw_deg(landmarks)
            ratio = estimate_pitch_ratio(landmarks)
            if yaw <= self.frontal_max_yaw:
                self.pitch.add(sid, ratio)
            state = classify(yaw, ratio, self.pitch.baseline(sid), self.frontal_max_yaw, self.head_down_delta)
            self.attention.observe(sid, state, t)
        # Kuzatuvchi yuzni hozir koʻrmayapti, lekin oʻquvchi joyida deb hisoblanmoqda (boshini eggan/oʻgirilgan)
        for tr in self.tracker.present(t):
            if tr.student_id in self.watch and tr.student_id not in seen and tr.last_seen < t:
                seen.add(tr.student_id)
                self.attention.observe(tr.student_id, HIDDEN, t)

    def _mark(self, tr, row) -> FaceMark:
        """Jonli ko'rish uchun yuz belgisi (faqat xotirada)."""
        box = tuple(int(v) for v in row[:4])
        size = int(min(row[2], row[3]))
        big = size >= self.params.min_face_px
        if not len(self.gallery):
            return FaceMark(box, "person", "", size, big)
        if tr.student_id is not None:
            kind = "recognized" if tr.student_id in self.confirm.confirmed else "reliable"
            label = tr.mark[1] if tr.mark and tr.mark[0] == "reliable" else self.names.get(tr.student_id, "")
            return FaceMark(box, kind, label, size, True)
        if size < self.params.min_face_px * 0.6:
            return FaceMark(box, "small", f"{size}px kichik", size, False)
        if tr.mark is None or tr.mark[0] == "reliable":
            return FaceMark(box, "person", "", size, big)
        return FaceMark(box, tr.mark[0], tr.mark[1], size, tr.mark[2])

    def _flush_headcount(self):
        w = self.headcount.flush()
        if w is None:
            return  # kadr yo'q (kamera uzilgan): «0 odam» yozilmaydi
        HeadcountSample.objects.create(
            session_id=self.session_id, at=timezone.now(), people=w.people, visible=w.visible,
            frontal=w.frontal, identified=w.identified,
        )
        Session.objects.filter(pk=self.session_id).update(people_now=w.people, frontal_now=w.frontal)

    def _flush_attention(self):
        services.record_attention(self.session_id, self.attention.flush(timezone.now().timestamp()))

    def _flush_intervals(self):
        for iv in self.visibility.pending():
            if iv.db_id is None:
                obj = VisibilityInterval.objects.create(
                    session_id=self.session_id, student_id=iv.student_id,
                    started_at=iv.started_at, ended_at=iv.last_seen_at, frames=iv.frames,
                )
                iv.db_id = obj.pk
            else:
                VisibilityInterval.objects.filter(pk=iv.db_id).update(ended_at=iv.last_seen_at, frames=iv.frames)
            iv.dirty = False

    def _heartbeat(self, final=False) -> bool:
        """Statistikani yozadi va sessiya hali jonli ekanini tekshiradi."""
        now = timezone.now()
        mono = time.monotonic()
        self._fps_marks = [t for t in self._fps_marks if t >= mono - 10.0]
        span = (mono - self._fps_marks[0]) if len(self._fps_marks) > 1 else 0.0
        fps = (len(self._fps_marks) - 1) / span if span > 0 else 0.0
        proc = float(np.mean(self._proc_ms[-50:])) if self._proc_ms else 0.0
        self._proc_ms = self._proc_ms[-50:]
        update = dict(
            worker_heartbeat_at=now,
            frames_processed=F("frames_processed") + self.frames,
            faces_detected=F("faces_detected") + self.faces,
            unknown_faces=F("unknown_faces") + self.unknown,
            avg_fps=round(fps, 2),
            avg_process_ms=round(proc, 1),
        )
        if self.frames:
            update["last_frame_at"] = now
            Session.objects.filter(pk=self.session_id, first_frame_at__isnull=True).update(first_frame_at=now)
        self.frames = self.faces = self.unknown = 0
        Session.objects.filter(pk=self.session_id).update(**update)
        if final:
            return False
        status = Session.objects.filter(pk=self.session_id).values_list("status", flat=True).first()
        return status in Session.LIVE


def run_camera_check(check_id: int, hub: CameraHub):
    """F-15: kamera o'rnatish tekshiruvi — kadr saqlanmaydi, faqat yuzlar statistikasi."""
    key = f"check-{check_id}"
    chk = None
    try:
        chk = CameraCheck.objects.select_related("camera").get(pk=check_id)
        cfg = RecognitionSettings.get()
        entry = hub.acquire(chk.camera_id, chk.camera.rtsp_url, key, ttl=60)
        frame = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            frame, _, _ = entry.grabber.latest()
            if frame is not None:
                break
            time.sleep(0.2)
        if frame is None:
            chk.status = CameraCheck.Status.FAILED
            chk.result = {"error": "Kameradan kadr olinmadi"}
        else:
            engine = FaceEngine(det_score_threshold=cfg.det_score_threshold)
            h, w = frame.shape[:2]
            faces = engine.detect(frame, cfg.detect_max_width)
            items = []
            for row in faces:
                q = engine.analyze(frame, row, with_feature=False).quality
                items.append({
                    "x": int(row[0]), "y": int(row[1]),
                    "size": round(q.size_px), "blur": round(q.blur_var, 1), "yaw": round(q.yaw_deg, 1),
                    "ok": q.passes(cfg.min_face_px, cfg.min_blur_var, cfg.max_yaw_deg),
                })
            del frame
            items.sort(key=lambda i: i["y"])
            sizes = [i["size"] for i in items]
            chk.status = CameraCheck.Status.DONE
            chk.result = {
                "width": w, "height": h,
                "faces": len(items),
                "faces_ok": sum(1 for i in items if i["ok"]),
                "min_size": min(sizes) if sizes else None,
                "median_size": float(np.median(sizes)) if sizes else None,
                "min_face_px": cfg.min_face_px,
                "items": items,
            }
        chk.finished_at = timezone.now()
        chk.save(update_fields=["status", "result", "finished_at"])
    except Exception:
        log.exception("camera check %s failed", check_id)
        CameraCheck.objects.filter(pk=check_id).update(
            status=CameraCheck.Status.FAILED, result={"error": "Ichki xato"}, finished_at=timezone.now()
        )
    finally:
        if chk is not None:
            hub.release(chk.camera_id, key)
        connections.close_all()


class Supervisor:
    def __init__(self):
        self.hub = CameraHub()
        self.preview = None
        self.runners: dict[int, SessionRunner] = {}
        self.last_start: dict[int, float] = {}
        self.checks: dict[int, threading.Thread] = {}
        self.stopping = threading.Event()

    def install_signals(self):
        def _stop(signum, frame):
            log.info("signal %s: stopping", signum)
            self.stopping.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

    def tick(self):
        close_old_connections()
        services.close_expired_sessions()
        # Jonli sessiyalar
        live = set(Session.objects.filter(status__in=Session.LIVE).values_list("pk", flat=True))
        for sid in live:
            r = self.runners.get(sid)
            if r is None or not r.is_alive():
                if len(self._alive_runners()) >= max(1, settings.WORKER_THREADS):
                    log.warning("session %s: no free worker slot", sid)
                    continue
                if time.monotonic() - self.last_start.get(sid, -1e9) < 5.0:
                    continue  # yiqilgan runnerni darhol qayta ishga tushirmaslik
                self.last_start[sid] = time.monotonic()
                r = SessionRunner(sid, self.hub)
                self.runners[sid] = r
                r.start()
        for sid, r in list(self.runners.items()):
            if sid not in live:
                r.halt.set()
            if not r.is_alive():
                self.runners.pop(sid, None)
        # Kamera tekshiruvlari
        for chk_id in CameraCheck.objects.filter(status=CameraCheck.Status.PENDING).values_list("pk", flat=True)[:2]:
            if chk_id in self.checks:
                continue
            CameraCheck.objects.filter(pk=chk_id, status=CameraCheck.Status.PENDING).update(
                status=CameraCheck.Status.RUNNING
            )
            t = threading.Thread(target=run_camera_check, args=(chk_id, self.hub), daemon=True,
                                 name=f"check-{chk_id}")
            self.checks[chk_id] = t
            t.start()
        for chk_id, t in list(self.checks.items()):
            if not t.is_alive():
                self.checks.pop(chk_id, None)
        self.hub.reap()  # jonli ko'rish to'xtagan kameralarni yopish
        # Worker o'chib qolganda "running" bo'lib qolgan tekshiruvlar
        CameraCheck.objects.filter(
            status=CameraCheck.Status.RUNNING, requested_at__lt=timezone.now() - timedelta(minutes=5)
        ).exclude(pk__in=list(self.checks)).update(
            status=CameraCheck.Status.FAILED, result={"error": "Vaqt tugadi"}, finished_at=timezone.now()
        )

    def _alive_runners(self):
        return [r for r in self.runners.values() if r.is_alive()]

    def run_forever(self):
        log.info("worker started (threads=%d)", settings.WORKER_THREADS)
        if settings.CAMERA_PREVIEW_ENABLED:
            try:
                self.preview = PreviewServer(self.hub, settings.WORKER_PREVIEW_BIND, settings.WORKER_PREVIEW_PORT)
                self.preview.start()
            except OSError as e:
                log.error("preview server could not start: %s", e)
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("supervisor tick failed")
                connections.close_all()
            self.stopping.wait(settings.WORKER_POLL_SECONDS)
        for r in self.runners.values():
            r.halt.set()
        for r in self.runners.values():
            r.join(timeout=20)
        if self.preview is not None:
            self.preview.stop()
        self.hub.stop_all()
        log.info("worker stopped")
