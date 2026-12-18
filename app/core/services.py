"""Biznes-mantiq: sessiya hayot sikli, davomat belgilari, andozalar, hisobotlar.

Veb (views) va worker shu funksiyalardan foydalanadi; ruxsatlar shu yerda ham tekshiriladi.
"""
from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.utils import timezone

from . import crypto
from .models import (
    AttendanceRecord,
    AuditLog,
    Camera,
    CameraEvent,
    Consent,
    FaceTemplate,
    ObserverAnnotation,
    PsychologistNote,
    RecognitionSettings,
    SchoolClass,
    Session,
    Student,
    StudentLessonStat,
    SurveyInvite,
    TeacherAssignment,
    User,
    VisibilityInterval,
    WellbeingResponse,
    WellbeingSurvey,
)
from . import wellbeing as wb

log = logging.getLogger(__name__)
Mark = AttendanceRecord.Mark
CamStatus = AttendanceRecord.CameraStatus


# ---------------------------------------------------------------------------
# Audit (F-11)
# ---------------------------------------------------------------------------
def audit(actor, action, obj, *, field="", old="", new="", session=None, after_confirmation=False, note=""):
    AuditLog.objects.create(
        actor=actor if getattr(actor, "pk", None) else None,
        action=action,
        object_type=obj.__class__.__name__,
        object_id=str(obj.pk),
        session=session,
        field=field,
        old_value="" if old is None else str(old),
        new_value="" if new is None else str(new),
        after_confirmation=after_confirmation,
        note=note[:255],
    )


# ---------------------------------------------------------------------------
# Ruxsatlar (har bir so'rovda server tomonda)
# ---------------------------------------------------------------------------
def teacher_assigned(user: User, school_class_id: int, room_id: int | None = None) -> bool:
    qs = TeacherAssignment.objects.filter(teacher=user, school_class_id=school_class_id)
    if room_id is not None:
        qs = qs.filter(room_id=room_id)
    return qs.exists()


def can_view_session(user: User, session: Session) -> bool:
    if user.is_admin:
        return True
    return user.is_teacher and session.teacher_id == user.pk and teacher_assigned(
        user, session.school_class_id, session.room_id
    )


def can_edit_marks(user: User, session: Session) -> bool:
    """Tasdiqdan oldin — sessiya o'qituvchisi; tasdiqdan keyin — faqat administrator (audit bilan)."""
    if user.is_admin:
        return True
    return can_view_session(user, session) and session.status != Session.Status.CONFIRMED


def visible_sessions(user: User):
    qs = Session.objects.select_related("school_class", "room", "teacher", "camera")
    if user.is_admin:
        return qs
    assigned = TeacherAssignment.objects.filter(teacher=user).values_list("school_class_id", "room_id")
    cond = Q(pk__in=[])
    for class_id, room_id in assigned:
        cond |= Q(school_class_id=class_id, room_id=room_id)
    return qs.filter(teacher=user).filter(cond)


# ---------------------------------------------------------------------------
# Sessiya hayot sikli (F-03, F-07, F-09)
# ---------------------------------------------------------------------------
class SessionError(Exception):
    pass


def start_session(teacher: User, assignment: TeacherAssignment, pilot_blind: bool = False) -> Session:
    if not teacher.is_teacher or assignment.teacher_id != teacher.pk:
        raise PermissionDenied("Bu sinf va xona sizga biriktirilmagan")
    camera = assignment.room.active_camera()
    if camera is None:
        raise SessionError("Bu xonaga faol kamera biriktirilmagan")
    if not camera.rtsp_url_encrypted:
        raise SessionError("Kameraning RTSP manzili kiritilmagan")
    close_expired_sessions()
    cfg = RecognitionSettings.get()
    try:
        with transaction.atomic():
            session = Session.objects.create(
                school_class=assignment.school_class,
                room=assignment.room,
                camera=camera,
                teacher=teacher,
                status=Session.Status.OPEN,
                max_duration_minutes=cfg.session_max_minutes,
                pilot_blind=pilot_blind,
            )
            students = Student.objects.filter(school_class=assignment.school_class, is_active=True)
            eligible = set(
                FaceTemplate.objects.filter(student__in=students).values_list("student_id", flat=True)
            )
            AttendanceRecord.objects.bulk_create(
                [
                    AttendanceRecord(session=session, student=s, camera_eligible=s.pk in eligible)
                    for s in students
                ]
            )
    except IntegrityError:
        raise SessionError("Bu kamerada boshqa faol sessiya bor. Avval uni yakunlang.")
    audit(teacher, "session_start", session, session=session, note=f"camera={camera.pk}")
    log.info("session %s opened camera=%s class=%s", session.pk, camera.pk, session.school_class_id)
    return session


@dataclass
class StartOption:
    """«Yangi sessiya» sahifasi uchun bitta biriktiruv: sinf, xona va ishga tayyorligi."""

    assignment: TeacherAssignment
    camera: Camera | None
    students: int
    with_photos: int
    live_session: Session | None  # shu kamerada davom etayotgan sessiya
    problem: str  # bo'sh bo'lsa — boshlash mumkin

    @property
    def ready(self) -> bool:
        return not self.problem

    @property
    def own_live(self) -> bool:
        return bool(self.live_session and self.live_session.teacher_id == self.assignment.teacher_id)


def start_options(teacher: User) -> list[StartOption]:
    """O'qituvchining biriktiruvlari: kamera holati, o'quvchilar va rasmlar soni, boshlash mumkinmi."""
    assignments = list(
        TeacherAssignment.objects.filter(teacher=teacher)
        .select_related("school_class", "room")
        .order_by("school_class__name", "room__name")
    )
    class_ids = {a.school_class_id for a in assignments}
    students = dict(
        Student.objects.filter(school_class_id__in=class_ids, is_active=True)
        .values("school_class_id").annotate(n=Count("id")).values_list("school_class_id", "n")
    )
    with_photos = dict(
        Student.objects.filter(school_class_id__in=class_ids, is_active=True, templates__isnull=False)
        .values("school_class_id").annotate(n=Count("id", distinct=True)).values_list("school_class_id", "n")
    )
    live = {
        s.camera_id: s
        for s in Session.objects.filter(status__in=Session.LIVE).select_related("school_class", "teacher")
    }
    out = []
    for a in assignments:
        cam = a.room.active_camera()
        live_s = live.get(cam.pk) if cam else None
        if cam is None:
            problem = "Xonaga faol kamera biriktirilmagan"
        elif not cam.rtsp_url_encrypted:
            problem = "Kamera manzili kiritilmagan"
        elif live_s is not None:
            problem = "Kamera band: shu xonada dars davom etyapti"
        else:
            problem = ""
        out.append(StartOption(a, cam, students.get(a.school_class_id, 0), with_photos.get(a.school_class_id, 0),
                               live_s, problem))
    return out


def delete_sessions(user: User, session_ids) -> tuple[int, int]:
    """Sessiyalarni butunlay o'chirish (faqat administrator).

    Davomat yozuvlari, ko'rinish oraliqlari, kamera hodisalari va kuzatuv belgilari birga o'chadi;
    audit jurnali saqlanadi (sessiya havolasi bo'shatiladi). Davom etayotgan sessiyalar o'chirilmaydi —
    worker ularga yozayotgan bo'ladi, avval yakunlash kerak. (o'chirilgan, o'tkazib yuborilgan) qaytaradi.
    """
    if not user.is_admin:
        raise PermissionDenied
    deleted = skipped = 0
    for pk in session_ids:
        with transaction.atomic():
            s = (Session.objects.select_for_update().select_related("school_class", "room", "teacher")
                 .filter(pk=pk).first())
            if s is None:
                continue
            if s.is_live:
                skipped += 1
                continue
            n_records = s.records.count()
            n_present = s.records.filter(status=AttendanceRecord.Status.PRESENT).count()
            note = (f"{s.school_class} · {s.room} · {timezone.localtime(s.started_at):%d.%m.%Y %H:%M} · "
                    f"{s.teacher.display_name} · {s.get_status_display()} · keldi {n_present}/{n_records}")
            audit(user, "session_delete", s, old=s.status, note=note)
            s.delete()
            deleted += 1
    return deleted, skipped


def end_session(session: Session, user: User | None, reason=Session.EndReason.TEACHER) -> Session:
    with transaction.atomic():
        s = Session.objects.select_for_update().get(pk=session.pk)
        if not s.is_live:
            return s
        s.status = Session.Status.ENDED
        s.ended_at = timezone.now()
        s.end_reason = reason
        s.auto_closed = reason == Session.EndReason.TIMEOUT
        s.save(update_fields=["status", "ended_at", "end_reason", "auto_closed"])
    audit(user, "session_end", s, session=s, new=reason)
    log.info("session %s ended reason=%s", s.pk, reason)
    return s


def close_expired_sessions() -> int:
    """F-09: maksimal davomiylikdan oshgan sessiyalar avtomatik yopiladi (tasdiqlanmagan)."""
    now = timezone.now()
    n = 0
    for s in Session.objects.filter(status__in=Session.LIVE).only("pk", "started_at", "max_duration_minutes"):
        if s.started_at + timedelta(minutes=s.max_duration_minutes) <= now:
            end_session(s, None, Session.EndReason.TIMEOUT)
            n += 1
    return n


def confirm_session(session: Session, user: User) -> Session:
    """Yakuniy davomatni tasdiqlash. Kamera aniqlagan, lekin belgilanmagan yozuvlar
    o'qituvchi tasdig'i bilan «Keldi», hal qilinmagan «Tekshirish kerak» — «Kelmadi»."""
    if not can_view_session(user, session):
        raise PermissionDenied
    with transaction.atomic():
        s = Session.objects.select_for_update().get(pk=session.pk)
        if s.status != Session.Status.ENDED:
            raise SessionError("Faqat yakunlangan sessiyani tasdiqlash mumkin")
        if s.camera_results_hidden:
            raise SessionError("Avval mustaqil yoʻqlamani yakunlang")
        now = timezone.now()
        for rec in s.records.select_for_update().filter(teacher_mark=""):
            rec.teacher_mark = Mark.PRESENT if rec.camera_status == CamStatus.RECOGNIZED else Mark.ABSENT
            rec.teacher_marked_at = now
            rec.teacher_marked_by = user
            rec.recompute()
            rec.save()
        s.status = Session.Status.CONFIRMED
        s.confirmed_at = now
        s.confirmed_by = user
        s.save(update_fields=["status", "confirmed_at", "confirmed_by"])
    audit(user, "session_confirm", s, session=s)
    return s


def set_mark(record: AttendanceRecord, user: User, value: str) -> AttendanceRecord:
    """O'qituvchi/administrator «Keldi»/«Kelmadi» belgisi (F-07). value='' — belgini olib tashlash."""
    if value not in ("", Mark.PRESENT, Mark.ABSENT):
        raise ValidationError("Notoʻgʻri qiymat")
    session = record.session
    if not can_edit_marks(user, session):
        raise PermissionDenied("Bu yozuvni oʻzgartirish huquqi yoʻq")
    if session.camera_results_hidden:
        raise SessionError("Avval mustaqil yoʻqlamani yakunlang")
    with transaction.atomic():
        s = Session.objects.select_for_update().get(pk=session.pk)
        rec = AttendanceRecord.objects.select_for_update().get(pk=record.pk)
        confirmed = s.status == Session.Status.CONFIRMED
        if confirmed and value == "":
            raise ValidationError("Tasdiqlangan sessiyada belgini olib tashlab boʻlmaydi")
        old = rec.teacher_mark
        if old == value:
            return rec
        rec.teacher_mark = value
        rec.teacher_marked_at = timezone.now() if value else None
        rec.teacher_marked_by = user if value else None
        rec.recompute()
        rec.save()
    audit(
        user, "mark", rec, field="teacher_mark", old=old or "—", new=value or "—", session=s,
        after_confirmation=confirmed, note=f"student={rec.student_id}",
    )
    return rec


def save_ground_truth(session: Session, user: User, marks: dict[int, str]) -> None:
    """Pilot: o'qituvchi kamera natijasini ko'rmasdan oldin mustaqil yo'qlama qiladi."""
    if not can_view_session(user, session):
        raise PermissionDenied
    if not session.pilot_blind or session.ground_truth_at is not None:
        raise SessionError("Mustaqil yoʻqlama bu sessiyada mavjud emas yoki allaqachon saqlangan")
    with transaction.atomic():
        recs = {r.pk: r for r in session.records.select_for_update()}
        missing = [pk for pk in recs if marks.get(pk) not in (Mark.PRESENT, Mark.ABSENT)]
        if missing:
            raise ValidationError("Barcha oʻquvchilar uchun belgi qoʻyilishi kerak")
        for pk, rec in recs.items():
            rec.ground_truth = marks[pk]
            rec.save(update_fields=["ground_truth"])
        Session.objects.filter(pk=session.pk).update(ground_truth_at=timezone.now())
    audit(user, "ground_truth", session, session=session)


def mark_displayed(session: Session, record_ids: list[int]) -> int:
    """Kechikish metrikasi uchun: natija brauzerda birinchi ko'rsatilgan vaqt."""
    return AttendanceRecord.objects.filter(
        session=session, pk__in=record_ids, camera_status=CamStatus.RECOGNIZED, displayed_at__isnull=True
    ).update(displayed_at=timezone.now())


# ---------------------------------------------------------------------------
# Worker yozuvlari (kamera). Sessiya qatori qulflanadi: yopilgan sessiyaga yozib bo'lmaydi.
# ---------------------------------------------------------------------------
def camera_mark_recognized(session_id: int, student_id: int, frame_time: datetime, score: float) -> bool:
    with transaction.atomic():
        live = Session.objects.select_for_update().filter(pk=session_id, status__in=Session.LIVE).exists()
        if not live:
            return False
        rec, _ = AttendanceRecord.objects.select_for_update().get_or_create(
            session_id=session_id, student_id=student_id, defaults={"camera_eligible": True}
        )
        if rec.camera_status == CamStatus.RECOGNIZED:
            return False  # sessiyada faqat bir marta hisoblanadi
        rec.camera_status = CamStatus.RECOGNIZED
        rec.camera_first_seen_at = frame_time
        rec.camera_score = round(float(score), 4)
        rec.camera_written_at = timezone.now()
        rec.recompute()
        rec.save()
    return True


def camera_mark_uncertain(session_id: int, student_id: int, frame_time: datetime, score: float) -> bool:
    with transaction.atomic():
        live = Session.objects.select_for_update().filter(pk=session_id, status__in=Session.LIVE).exists()
        if not live:
            return False
        rec = AttendanceRecord.objects.select_for_update().filter(
            session_id=session_id, student_id=student_id
        ).first()
        if rec is None or rec.camera_status == CamStatus.RECOGNIZED:
            return False
        if rec.uncertain_score is not None and rec.uncertain_score >= score:
            return False
        rec.camera_status = CamStatus.UNCERTAIN
        rec.uncertain_score = round(float(score), 4)
        rec.uncertain_seen_at = frame_time
        rec.recompute()
        rec.save()
    return True


def set_session_status(session_id: int, status: str) -> bool:
    """Worker holat o'tishlari: faqat jonli sessiyalar orasida (yakunlanganini qayta ochmaydi)."""
    return bool(
        Session.objects.filter(pk=session_id, status__in=Session.LIVE).exclude(status=status).update(status=status)
    )


def record_camera_event(camera_id: int, session_id: int | None, kind: str, attempt: int = 0):
    CameraEvent.objects.create(camera_id=camera_id, session_id=session_id, kind=kind, attempt=attempt)
    if kind in (CameraEvent.Kind.CONNECTED, CameraEvent.Kind.DISCONNECTED, CameraEvent.Kind.CONNECT_FAILED):
        status = Camera.Status.ONLINE if kind == CameraEvent.Kind.CONNECTED else Camera.Status.OFFLINE
        Camera.objects.filter(pk=camera_id).exclude(status=status).update(
            status=status, status_changed_at=timezone.now()
        )


def load_gallery_rows(school_class_id: int) -> tuple[list[int], np.ndarray]:
    """Faqat tanlangan sinfning faol o'quvchilari andozalari (yuz rasmlaridan)."""
    rows = FaceTemplate.objects.filter(
        student__school_class_id=school_class_id,
        student__is_active=True,
    ).values_list("student_id", "vector_encrypted")
    ids, vecs = [], []
    for sid, token in rows:
        try:
            vecs.append(crypto.decrypt_embedding(token))
            ids.append(sid)
        except Exception:
            log.warning("template decrypt failed for student=%s", sid)
    return ids, (np.stack(vecs) if vecs else np.zeros((0, 128), np.float32))


# ---------------------------------------------------------------------------
# Yuz andozalarini o'chirish
# ---------------------------------------------------------------------------
def delete_templates(student: Student, user: User, template_ids: list[int] | None = None) -> int:
    if not user.is_admin:
        raise PermissionDenied
    qs = FaceTemplate.objects.filter(student=student)
    if template_ids is not None:
        qs = qs.filter(pk__in=template_ids)
    n, _ = qs.delete()
    if not FaceTemplate.objects.filter(student=student).exists():
        # Rasmi qolmagan o'quvchi jonli sessiyalarda endi faqat qo'lda belgilanadi
        AttendanceRecord.objects.filter(
            student=student, session__status__in=Session.LIVE
        ).update(camera_eligible=False)
    audit(user, "templates_delete", student, new=str(n))
    return n


# ---------------------------------------------------------------------------
# Andoza yaratish (F-02)
# ---------------------------------------------------------------------------
@dataclass
class SampleResult:
    name: str
    ok: bool
    message: str
    quality: float | None = None
    template: FaceTemplate | None = None  # qabul qilingan rasmdan yaratilgan andoza


def enroll_samples(student: Student, files, user: User) -> list[SampleResult]:
    """Yuklangan namunalardan andoza yaratadi. Rasmlar faqat xotirada ishlanadi."""
    from django.conf import settings as dj

    from vision.engine import decode_image, face_thumbnail, with_shared_engine

    if not user.is_admin:
        raise PermissionDenied
    cfg = RecognitionSettings.get()
    existing = student.templates.count()
    results: list[SampleResult] = []
    to_save: list[FaceTemplate] = []
    ids, vecs = load_gallery_rows(student.school_class_id)
    known: list[tuple[int, np.ndarray]] = list(zip(ids, vecs))

    def process(engine):
        engine.set_score_threshold(cfg.det_score_threshold)
        for f in files:
            name = getattr(f, "name", "rasm")
            if existing + len(to_save) >= cfg.enroll_max_samples:
                results.append(SampleResult(name, False, f"Maksimal namunalar soni ({cfg.enroll_max_samples}) toʻldi"))
                continue
            data = f.read()
            img = decode_image(data)
            del data
            if img is None:
                results.append(SampleResult(name, False, "Rasm oʻqilmadi (JPEG/PNG kerak)"))
                continue
            faces = engine.detect(img)
            if len(faces) != 1:
                results.append(SampleResult(
                    name, False, "Rasmda yuz topilmadi" if len(faces) == 0 else f"Rasmda {len(faces)} ta yuz bor — bitta boʻlishi kerak"
                ))
                continue
            df = engine.analyze(img, faces[0])
            q = df.quality
            reasons = q.reasons(cfg.enroll_min_face_px, cfg.enroll_min_blur_var, cfg.enroll_max_yaw_deg)
            if reasons:
                results.append(SampleResult(name, False, "Sifat yetarli emas: " + ", ".join(reasons)))
                continue
            clash = _duplicate_reason(student, df.feature, known)
            if clash:
                results.append(SampleResult(name, False, clash))
                continue
            known.append((student.pk, df.feature))
            score = quality_score(q, cfg)
            thumb = face_thumbnail(img, df.box)
            tpl = FaceTemplate(
                student=student,
                vector_encrypted=crypto.encrypt_embedding(df.feature),
                thumb_encrypted=crypto.encrypt_bytes(thumb) if thumb else None,
                model_version=dj.FACE_MODEL_VERSION,
                quality_score=score,
                face_size_px=int(q.size_px),
                created_by=user,
            )
            to_save.append(tpl)
            results.append(SampleResult(name, True, "Qabul qilindi", score, tpl))
            del img

    with_shared_engine(process)
    if to_save:
        FaceTemplate.objects.bulk_create(to_save)
        # Sessiya ketayotgan bo'lsa, o'quvchi darhol kamera bilan taniladigan bo'ladi
        AttendanceRecord.objects.filter(
            student=student, session__status__in=Session.LIVE
        ).update(camera_eligible=True)
        audit(user, "templates_add", student, new=str(len(to_save)))
    return results


# Bir xil rasm ikki oʻquvchiga biriktirilsa, ularning farqi Δ dan kichik boʻladi va kamera ikkalasini
# ham hech qachon tanimaydi; bitta rasmning nusxalari esa «3 ta rasm — tayyor» degan yolgʻon holat beradi.
SAME_PHOTO_SIMILARITY = 0.99
OTHER_STUDENT_SIMILARITY = 0.90


def _duplicate_reason(student: Student, feature: np.ndarray, known: list[tuple[int, np.ndarray]]) -> str:
    best_other, best_sim = None, 0.0
    for sid, v in known:
        sim = float(np.dot(v, feature) / max(1e-12, float(np.linalg.norm(v) * np.linalg.norm(feature))))
        if sid == student.pk:
            if sim >= SAME_PHOTO_SIMILARITY:
                return "Bu rasm shu oʻquvchiga allaqachon biriktirilgan — boshqa burchakdan olingan rasm kerak"
        elif sim > best_sim:
            best_other, best_sim = sid, sim
    if best_sim >= OTHER_STUDENT_SIMILARITY:
        other = Student.objects.filter(pk=best_other).values_list("full_name", flat=True).first()
        return f"Rasm boshqa oʻquvchiniki boʻlishi mumkin: «{other}» rasmi bilan deyarli bir xil"
    return ""


def template_conflicts(school_class_id: int) -> dict[int, set[int]]:
    """Rasmi shu sinfdagi boshqa oʻquvchiniki bilan deyarli bir xil boʻlganlar: {oʻquvchi: {kimlar bilan}}."""
    ids, vecs = load_gallery_rows(school_class_id)
    if len(ids) < 2:
        return {}
    v = vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12)
    out: dict[int, set[int]] = {}
    for i, j in zip(*np.where(np.triu(v @ v.T, 1) >= OTHER_STUDENT_SIMILARITY)):
        a, b = ids[int(i)], ids[int(j)]
        if a != b:
            out.setdefault(a, set()).add(b)
            out.setdefault(b, set()).add(a)
    return out


def quality_score(q, cfg) -> float:
    """0..1 oralig'idagi soddalashtirilgan sifat balli (hisobot uchun)."""
    size = min(1.0, q.size_px / (cfg.enroll_min_face_px * 2.0))
    blur = min(1.0, q.blur_var / (cfg.enroll_min_blur_var * 3.0))
    yaw = max(0.0, 1.0 - q.yaw_deg / 90.0)
    return round(0.4 * size + 0.3 * blur + 0.3 * yaw, 3)


def enrollment_status(student: Student, cfg: RecognitionSettings | None = None) -> str:
    cfg = cfg or RecognitionSettings.get()
    n = getattr(student, "template_count", None)
    if n is None:
        n = student.templates.count()
    if n == 0:
        return "none"
    return "ready" if n >= cfg.enroll_min_samples else "partial"


# ---------------------------------------------------------------------------
# Hisobotlar (F-12, F-14, pilot metrikalari)
# ---------------------------------------------------------------------------
@dataclass
class Headcount:
    """Sinfdagi odam soni (anonim, yuz rasmisiz ham ishlaydi)."""

    typical: int | None = None  # odatda (mediana)
    peak: int | None = None
    low: int | None = None
    frontal_ratio: float | None = None  # kamera tomonga qaragan ulushi, 0..1
    points: list[dict] = field(default_factory=list)
    samples: int = 0
    estimated: bool = False  # eski sessiya: faqat kadrdagi o'rtacha yuz sonidan taxmin

    def __bool__(self):
        return self.typical is not None


@dataclass
class SessionReport:
    session: Session
    total: int
    camera_detected: int
    teacher_present: int
    camera_rejected: int
    camera_missed_present: int
    final_present: int
    final_absent: int
    needs_review: int
    uncertain: int
    latency_p95: float | None
    latency_count: int
    analysed_seconds: float
    coverage: dict[int, float] = field(default_factory=dict)
    outages: list[dict] = field(default_factory=list)
    ground_truth: dict | None = None
    headcount: Headcount = field(default_factory=Headcount)
    eligible: int = 0  # yuz rasmi bor o'quvchilar (kamera ismini aniqlay oladi)
    duration_seconds: float = 0.0

    @property
    def mismatch(self) -> int | None:
        """Kamera ko'rgan odam soni va davomatdagi «Keldi» farqi (musbat: davomatda kam)."""
        if not self.headcount:
            return None
        return self.headcount.typical - self.final_present


HEADCOUNT_MAX_POINTS = 120
HEADCOUNT_GAP_SECONDS = 20  # shundan uzoq o'lchov bo'lmasa (kamera uzilgan) grafik uziladi


def headcount_summary(session: Session) -> Headcount:
    rows = list(session.headcounts.order_by("at").values_list("at", "people", "frontal"))
    if not rows:
        if session.frames_processed and session.faces_detected:
            avg = round(session.faces_detected / session.frames_processed)
            return Headcount(typical=avg, estimated=True)
        return Headcount()
    people = [r[1] for r in rows]
    total_people = sum(people)
    # Uzun dars: qo'shni o'lchovlar bitta nuqtaga yig'iladi
    step = -(-len(rows) // HEADCOUNT_MAX_POINTS)
    points, prev_at = [], None
    for i in range(0, len(rows), step):
        chunk = rows[i:i + step]
        gap = prev_at is not None and (chunk[0][0] - prev_at).total_seconds() > HEADCOUNT_GAP_SECONDS
        prev_at = chunk[-1][0]
        points.append({
            "t": chunk[0][0].timestamp(),
            "label": timezone.localtime(chunk[0][0]).strftime("%H:%M:%S"),
            "p": int(round(float(np.median([c[1] for c in chunk])))),
            "f": int(round(float(np.median([c[2] for c in chunk])))),
            "gap": gap,
        })
    return Headcount(
        typical=int(round(float(np.median(people)))),
        peak=max(people),
        low=min(people),
        frontal_ratio=(sum(r[2] for r in rows) / total_people) if total_people else None,
        points=points,
        samples=len(rows),
    )


def _percentile(values, p):
    if not values:
        return None
    return float(np.percentile(np.asarray(values, dtype=float), p))


def _analysed_seconds(session: Session) -> float:
    end = session.ended_at or timezone.now()
    start = session.first_frame_at or session.started_at
    return max(0.0, (end - start).total_seconds())


def session_report(session: Session) -> SessionReport:
    recs = list(session.records.select_related("student").all())
    cam = [r for r in recs if r.camera_status == CamStatus.RECOGNIZED]
    teacher_present = [r for r in recs if r.teacher_mark == Mark.PRESENT]
    latencies = [
        (r.displayed_at - r.camera_first_seen_at).total_seconds()
        for r in cam if r.displayed_at and r.camera_first_seen_at
    ]
    end = session.ended_at or timezone.now()
    analysed = _analysed_seconds(session)
    coverage = {}
    if analysed > 0:
        totals: dict[int, float] = {}
        for iv in session.intervals.all():
            totals[iv.student_id] = totals.get(iv.student_id, 0.0) + iv.seconds
        coverage = {sid: min(1.0, sec / analysed) for sid, sec in totals.items()}
    rep = SessionReport(
        session=session,
        total=len(recs),
        camera_detected=len(cam),
        teacher_present=len(teacher_present),
        camera_rejected=sum(1 for r in cam if r.teacher_mark == Mark.ABSENT),
        camera_missed_present=sum(1 for r in teacher_present if r.camera_status != CamStatus.RECOGNIZED),
        final_present=sum(1 for r in recs if r.status == AttendanceRecord.Status.PRESENT),
        final_absent=sum(1 for r in recs if r.status == AttendanceRecord.Status.ABSENT),
        needs_review=sum(1 for r in recs if r.needs_review),
        uncertain=sum(1 for r in recs if r.camera_status == CamStatus.UNCERTAIN),
        latency_p95=_percentile(latencies, 95),
        latency_count=len(latencies),
        analysed_seconds=analysed,
        coverage=coverage,
        outages=_outages(session),
        headcount=headcount_summary(session),
        eligible=sum(1 for r in recs if r.camera_eligible),
        duration_seconds=max(0.0, (end - session.started_at).total_seconds()),
    )
    if any(r.ground_truth for r in recs):
        rep.ground_truth = ground_truth_metrics(recs)
    return rep


def _outages(session: Session) -> list[dict]:
    out, down_at = [], None
    for ev in session.camera_events.all():
        if ev.kind in (CameraEvent.Kind.DISCONNECTED, CameraEvent.Kind.CONNECT_FAILED) and down_at is None:
            down_at = ev.at
        elif ev.kind == CameraEvent.Kind.CONNECTED and down_at is not None:
            out.append({"from": down_at, "to": ev.at, "seconds": (ev.at - down_at).total_seconds()})
            down_at = None
    if down_at is not None:
        out.append({"from": down_at, "to": None, "seconds": None})
    return out


def ground_truth_metrics(recs) -> dict:
    """FP: kamera «keldi», lekin o'quvchi yo'q; FN: bor, lekin kamera topmadi."""
    gt = [r for r in recs if r.ground_truth]
    present = [r for r in gt if r.ground_truth == Mark.PRESENT]
    cam = [r for r in gt if r.camera_status == CamStatus.RECOGNIZED]
    tp = sum(1 for r in present if r.camera_status == CamStatus.RECOGNIZED)
    fn = len(present) - tp
    fp = sum(1 for r in cam if r.ground_truth == Mark.ABSENT)
    return {
        "students": len(gt),
        "present": len(present),
        "camera_detected": len(cam),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tp_rate": tp / len(present) if present else None,
        "fn_rate": fn / len(present) if present else None,
        "fp_rate": fp / len(cam) if cam else None,
    }


def pilot_metrics(sessions) -> dict:
    """Barcha mustaqil yo'qlamali sessiyalar bo'yicha yig'ma pilot metrikalari."""
    agg = {"sessions": 0, "students": 0, "present": 0, "camera_detected": 0, "tp": 0, "fp": 0, "fn": 0,
           "sessions_with_fp": 0}
    latencies, coverages, recoveries = [], [], []
    for s in sessions:
        recs = list(s.records.all())
        if any(r.ground_truth for r in recs):
            m = ground_truth_metrics(recs)
            agg["sessions"] += 1
            for k in ("students", "present", "camera_detected", "tp", "fp", "fn"):
                agg[k] += m[k]
            agg["sessions_with_fp"] += 1 if m["fp"] else 0
        latencies += [
            (r.displayed_at - r.camera_first_seen_at).total_seconds()
            for r in recs if r.displayed_at and r.camera_first_seen_at
        ]
        rep = session_report(s)
        coverages += list(rep.coverage.values())
        recoveries += [o["seconds"] for o in rep.outages if o["seconds"] is not None]
    agg["tp_rate"] = agg["tp"] / agg["present"] if agg["present"] else None
    agg["fn_rate"] = agg["fn"] / agg["present"] if agg["present"] else None
    agg["fp_rate"] = agg["fp"] / agg["camera_detected"] if agg["camera_detected"] else None
    agg["latency_p95"] = _percentile(latencies, 95)
    agg["latency_count"] = len(latencies)
    agg["coverage_avg"] = float(np.mean(coverages)) if coverages else None
    agg["recovery_max"] = max(recoveries) if recoveries else None
    agg["recovery_count"] = len(recoveries)
    return agg


def class_enrollment_summary(school_class_id: int):
    return (
        Student.objects.filter(school_class_id=school_class_id)
        .annotate(
            template_count=Count("templates", distinct=True),
            # Ro'yxatda avatar sifatida eng sifatli rasm miniatyurasi
            thumb_id=Subquery(
                FaceTemplate.objects.filter(student=OuterRef("pk"), thumb_encrypted__isnull=False)
                .order_by("-quality_score").values("pk")[:1]
            ),
        )
        .order_by("full_name")
    )


# ---------------------------------------------------------------------------
# Oʻquvchi profili (F-18), rozilik (F-16) va qarash yozuvi (F-20)
# ---------------------------------------------------------------------------
def profile_classes(user: User):
    """Foydalanuvchi oʻquvchi profilini koʻra oladigan sinflar."""
    if user.is_admin or user.is_psychologist:
        return SchoolClass.objects.all()
    if user.is_teacher:
        return SchoolClass.objects.filter(homeroom_teacher=user)
    return SchoolClass.objects.none()


def can_view_profile(user: User, student: Student) -> bool:
    """Psixolog, shu sinf rahbari va administrator. Fan oʻqituvchisi koʻrmaydi."""
    if user.is_admin or user.is_psychologist:
        return True
    return user.is_teacher and student.school_class.homeroom_teacher_id == user.pk


def can_view_trends(user: User, student: Student) -> bool:
    """Shaxsiy trend (TZ 2 va 5-boʻlim): administrator davomatni koʻradi, shaxsiy trendni koʻrmaydi."""
    return not user.is_admin and can_view_profile(user, student)


def active_consent(student: Student, purpose: str) -> Consent | None:
    return student.consents.filter(purpose=purpose, status=Consent.Status.ACTIVE).first()


CONSENT_PURPOSES = (Consent.Purpose.BEHAVIOR, Consent.Purpose.WELLBEING)


def give_consent(student: Student, user: User, purpose: str, **data) -> Consent:
    if not user.is_admin:
        raise PermissionDenied
    if purpose not in CONSENT_PURPOSES:
        raise SessionError("Notoʻgʻri rozilik maqsadi")
    try:
        with transaction.atomic():
            c = Consent.objects.create(student=student, purpose=purpose, recorded_by=user, **data)
    except IntegrityError:
        raise SessionError("Bu maqsad uchun amaldagi rozilik allaqachon bor")
    audit(user, "consent_give", student, field=c.purpose, new=c.status)
    return c


def withdraw_consent(student: Student, user: User, purpose: str) -> int:
    """Rozilikni qaytaradi va shu rozilik asosida yigʻilgan yozuvlarni oʻchiradi.

    Xatti-harakat — darsdagi qarash yozuvlari; ruhiy holat — soʻrovnoma javoblari va ishlatilmagan kodlar.
    Psixolog xulosalari oʻchirilmaydi: bu mutaxassisning oʻz ish hujjati.
    """
    if not user.is_admin:
        raise PermissionDenied
    if purpose not in CONSENT_PURPOSES:
        raise SessionError("Notoʻgʻri rozilik maqsadi")
    with transaction.atomic():
        active = list(Consent.objects.select_for_update().filter(
            student=student, purpose=purpose, status=Consent.Status.ACTIVE
        ))
        if not active:
            raise SessionError("Amaldagi rozilik yoʻq")
        Consent.objects.filter(pk__in=[c.pk for c in active]).update(
            status=Consent.Status.WITHDRAWN, withdrawn_on=timezone.now()
        )
        if purpose == Consent.Purpose.BEHAVIOR:
            n, _ = StudentLessonStat.objects.filter(student=student).delete()
        else:
            n, _ = WellbeingResponse.objects.filter(student=student).delete()
            SurveyInvite.objects.filter(student=student, used_at__isnull=True).delete()
        audit(user, "consent_withdraw", student, field=purpose,
              old=Consent.Status.ACTIVE, new=Consent.Status.WITHDRAWN, note=f"oʻchirilgan yozuvlar={n}")
    return n


def give_behavior_consent(student: Student, user: User, **data) -> Consent:
    return give_consent(student, user, Consent.Purpose.BEHAVIOR, **data)


def withdraw_behavior_consent(student: Student, user: User) -> int:
    return withdraw_consent(student, user, Consent.Purpose.BEHAVIOR)


def behavior_consented_ids(school_class_id: int) -> set[int]:
    return set(Consent.objects.filter(
        purpose=Consent.Purpose.BEHAVIOR, status=Consent.Status.ACTIVE,
        student__school_class_id=school_class_id, student__is_active=True,
    ).values_list("student_id", flat=True))


def behavior_watch_ids(session_id: int, consented: set[int], camera_confirmed: set[int]) -> set[int]:
    """Kimning xatti-harakati yigʻiladi: roziligi bor va (kamera tanigan yoki oʻqituvchi «Keldi» degan).
    Oʻqituvchi «Kelmadi» desa — kamera xato moslik qilgan, bu odam oʻquvchi nomidan kuzatilmaydi."""
    marks = dict(AttendanceRecord.objects.filter(session_id=session_id).exclude(teacher_mark="")
                 .values_list("student_id", "teacher_mark"))
    present = {sid for sid, m in marks.items() if m == Mark.PRESENT}
    absent = {sid for sid, m in marks.items() if m == Mark.ABSENT}
    return consented & ((camera_confirmed | present) - absent)


def record_attention(session_id: int, deltas: dict) -> int:
    """Worker: {oʻquvchi: AttentionDelta} ni qoʻshadi. Rozilik yozish paytida qayta tekshiriladi —
    rozilik qaytarilgandan keyin xotirada qolgan oʻlchov bazaga tushmaydi."""
    from vision.attention import AWAY, DOWN, FRONTAL, HIDDEN, merge_timeline

    if not deltas:
        return 0
    with transaction.atomic():
        allowed = list(Consent.objects.select_for_update().filter(
            student_id__in=list(deltas), purpose=Consent.Purpose.BEHAVIOR, status=Consent.Status.ACTIVE,
        ).values_list("student_id", flat=True))
        for sid in allowed:
            d = deltas[sid]
            StudentLessonStat.objects.get_or_create(session_id=session_id, student_id=sid)
            stat = StudentLessonStat.objects.select_for_update().get(session_id=session_id, student_id=sid)
            StudentLessonStat.objects.filter(pk=stat.pk).update(
                observed_seconds=F("observed_seconds") + d.observed,
                frontal_seconds=F("frontal_seconds") + d.seconds[FRONTAL],
                away_seconds=F("away_seconds") + d.seconds[AWAY],
                down_seconds=F("down_seconds") + d.seconds[DOWN],
                hidden_seconds=F("hidden_seconds") + d.seconds[HIDDEN],
                longest_off_seconds=max(stat.longest_off_seconds, d.longest_off),
                timeline=merge_timeline(stat.timeline, d.slots),
            )
    return len(allowed)


# ---------------------------------------------------------------------------
# Darsdagi diqqat (F-20): oʻquvchilar boʻyicha, faqat psixolog va sinf rahbari uchun
# ---------------------------------------------------------------------------
STATE_LABELS = {"F": "Doskaga qaragan", "A": "Yon tomonga", "D": "Pastga", "H": "Yuzi koʻrinmadi", ".": "Kuzatilmagan"}
# Kuzatuvchi belgisi va kamera holati qachon «mos» hisoblanadi
OBSERVER_EXPECT = {
    ObserverAnnotation.Event.LOOK_BOARD: {"F"},
    ObserverAnnotation.Event.HEAD_DOWN: {"D", "H"},
    ObserverAnnotation.Event.DISTRACTED: {"A", "D", "H"},
}
OBSERVER_TOLERANCE_SECONDS = 5  # kuzatuvchi vaqtni qoʻlda yozadi: belgi atrofidagi ±5 s qaraladi


def can_view_attention(user: User, session: Session) -> bool:
    """Shaxsiy xatti-harakat maʼlumoti: psixolog va shu sinf rahbari. Administrator va fan oʻqituvchisi koʻrmaydi
    (profil trendi bilan bir xil qoida, TZ 2 va 5-boʻlim)."""
    if not user.is_active:
        return False
    if user.is_psychologist:
        return True
    return user.is_teacher and session.school_class.homeroom_teacher_id == user.pk


@dataclass
class MinuteCell:
    start: datetime
    state: str  # eng koʻp uchragan holat yoki «.»
    frontal: int  # doskaga qaragan kataklar
    observed: int  # kuzatilgan kataklar

    @property
    def label(self) -> str:
        return STATE_LABELS[self.state]


@dataclass
class AttentionRow:
    student: Student
    stat: StudentLessonStat
    minutes: list[MinuteCell]


@dataclass
class ClassMinute:
    start: datetime
    share: float | None  # kuzatilgan oʻquvchilar boʻyicha doskaga qaragan ulush
    students: int


@dataclass
class SessionAttention:
    rows: list[AttentionRow]
    curve: list[ClassMinute]
    frontal_share: float | None  # sinf boʻyicha (kuzatilgan vaqtga tortilgan)
    no_consent: int  # darsda boʻlgan, lekin roziligi yoʻq
    no_data: int  # roziligi bor, darsda boʻlgan, lekin kamera yuzini bogʻlay olmagan
    agreement: dict | None = None


def _timeline_minutes(timeline: str, origin: datetime, minutes: int) -> list[MinuteCell]:
    per = max(1, 60 // StudentLessonStat.SLOT_SECONDS)
    cells = []
    for m in range(minutes):
        chunk = [c for c in timeline[m * per:(m + 1) * per] if c != "."]
        state = max(set(chunk), key=chunk.count) if chunk else "."
        cells.append(MinuteCell(origin + timedelta(minutes=m), state, chunk.count("F"), len(chunk)))
    return cells


def observer_agreement(session: Session, stats: dict[int, StudentLessonStat]) -> dict | None:
    """F-17 kuzatuvchi belgilarini kamera holati bilan solishtiradi (2-bosqich koʻrsatkichini tekshirish)."""
    anns = [a for a in session.annotations.all() if a.event in OBSERVER_EXPECT]
    if not anns:
        return None
    slot = StudentLessonStat.SLOT_SECONDS
    by_event: dict[str, list[int]] = {}
    agree = measured = 0
    for a in anns:
        stat = stats.get(a.student_id)
        if stat is None:
            continue
        lo = (a.at - session.started_at).total_seconds() - OBSERVER_TOLERANCE_SECONDS
        i0, i1 = int(lo // slot), int((lo + 2 * OBSERVER_TOLERANCE_SECONDS) // slot)
        chars = [stat.timeline[i] for i in range(max(0, i0), i1 + 1) if i < len(stat.timeline) and stat.timeline[i] != "."]
        if not chars:
            continue
        ok = any(c in OBSERVER_EXPECT[a.event] for c in chars)
        measured += 1
        agree += ok
        e = by_event.setdefault(a.event, [0, 0])
        e[0] += ok
        e[1] += 1
    labels = dict(ObserverAnnotation.Event.choices)
    return {
        "total": len(anns),
        "measured": measured,
        "agree": agree,
        "ratio": agree / measured if measured else None,
        "events": [{"label": labels[k], "agree": v[0], "measured": v[1], "ratio": v[0] / v[1]}
                   for k, v in by_event.items()],
    }


def session_attention(session: Session) -> SessionAttention:
    stats = {s.student_id: s for s in session.lesson_stats.select_related("student")}
    end = session.ended_at or timezone.now()
    minutes = min(24 * 60, max(1, -(-int((end - session.started_at).total_seconds()) // 60)))
    rows = [
        AttentionRow(st.student, st, _timeline_minutes(st.timeline, session.started_at, minutes))
        for st in sorted(stats.values(), key=lambda x: x.student.full_name)
    ]
    curve = []
    for m in range(minutes):
        cells = [r.minutes[m] for r in rows if r.minutes[m].observed]
        share = sum(c.frontal / c.observed for c in cells) / len(cells) if cells else None
        curve.append(ClassMinute(session.started_at + timedelta(minutes=m), share, len(cells)))
    tracked = sum(s.tracked_seconds for s in stats.values())
    present = set(session.records.filter(status=AttendanceRecord.Status.PRESENT).values_list("student_id", flat=True))
    consented = behavior_consented_ids(session.school_class_id)
    return SessionAttention(
        rows=rows,
        curve=curve,
        frontal_share=sum(s.frontal_seconds for s in stats.values()) / tracked if tracked else None,
        no_consent=len(present - consented),
        no_data=len((present & consented) - set(stats)),
        agreement=observer_agreement(session, stats),
    )


@dataclass
class ProfileLesson:
    record: AttendanceRecord
    coverage: float | None  # kamera tanigan vaqt ulushi
    arrival_minutes: int | None  # dars boshidan necha daqiqa keyin birinchi marta tanildi
    last_seen_at: datetime | None
    attention: StudentLessonStat | None = None  # F-20: faqat rozilik bilan va kuzatilgan boʻlsa

    @property
    def confirmed(self) -> bool:
        return self.record.session.status == Session.Status.CONFIRMED


@dataclass
class ProfileWeek:
    start: date
    lessons: int = 0
    present: int = 0
    coverages: list[float] = field(default_factory=list)
    frontal_seconds: float = 0.0
    tracked_seconds: float = 0.0

    @property
    def present_ratio(self):
        return self.present / self.lessons if self.lessons else None

    @property
    def coverage(self):
        return sum(self.coverages) / len(self.coverages) if self.coverages else None

    @property
    def frontal_share(self):
        return self.frontal_seconds / self.tracked_seconds if self.tracked_seconds else None


@dataclass
class StudentProfile:
    lessons: list[ProfileLesson]  # yangisi birinchi
    weeks: list[ProfileWeek]  # yangisi birinchi
    confirmed: int
    present: int
    unconfirmed: int
    coverage: float | None
    gaze_lessons: int
    gaze_seconds: float  # kuzatilgan jami vaqt (yuzi koʻringan + koʻrinmagan)
    frontal_share: float | None = None  # shu vaqtning doskaga qaragan ulushi

    @property
    def present_ratio(self):
        return self.present / self.confirmed if self.confirmed else None


def student_profile(student: Student) -> StudentProfile:
    """Davomat soniga faqat tasdiqlangan darslar kiradi. Mustaqil yoʻqlamasi tugamagan (pilot) darslar chiqarilmaydi."""
    records = list(
        AttendanceRecord.objects.filter(
            student=student, session__status__in=[Session.Status.ENDED, Session.Status.CONFIRMED]
        )
        .exclude(session__pilot_blind=True, session__ground_truth_at__isnull=True)
        .select_related("session", "session__teacher").order_by("-session__started_at")
    )
    session_ids = [r.session_id for r in records]
    seen: dict[int, float] = {}
    last: dict[int, datetime] = {}
    for iv in VisibilityInterval.objects.filter(student=student, session_id__in=session_ids):
        seen[iv.session_id] = seen.get(iv.session_id, 0.0) + iv.seconds
        last[iv.session_id] = max(iv.ended_at, last.get(iv.session_id, iv.ended_at))
    stats = {x.session_id: x for x in StudentLessonStat.objects.filter(student=student, session_id__in=session_ids)}
    lessons: list[ProfileLesson] = []
    weeks: dict[date, ProfileWeek] = {}
    for r in records:
        s = r.session
        total = _analysed_seconds(s)
        came = r.status == AttendanceRecord.Status.PRESENT
        # Oʻqituvchi «Kelmadi» degan boʻlsa, kamera koʻrgani xato moslik — profilga kirmaydi
        cov = min(1.0, seen[s.pk] / total) if came and s.pk in seen and total > 0 else None
        arrival = None
        if came and r.camera_first_seen_at:
            arrival = max(0, int((r.camera_first_seen_at - s.started_at).total_seconds() // 60))
        stat = stats.get(s.pk) if came and s.pk in stats and stats[s.pk].tracked_seconds > 0 else None
        item = ProfileLesson(r, cov, arrival, last.get(s.pk) if came else None, stat)
        lessons.append(item)
        if item.confirmed:
            day = timezone.localtime(s.started_at).date()
            w = weeks.setdefault(day - timedelta(days=day.weekday()), ProfileWeek(day - timedelta(days=day.weekday())))
            w.lessons += 1
            w.present += came
            if cov is not None:
                w.coverages.append(cov)
            if stat is not None:
                w.frontal_seconds += stat.frontal_seconds
                w.tracked_seconds += stat.tracked_seconds
    confirmed = [x for x in lessons if x.confirmed]
    covs = [x.coverage for x in confirmed if x.coverage is not None]
    watched = [x.attention for x in confirmed if x.attention is not None]
    tracked = sum(a.tracked_seconds for a in watched)
    return StudentProfile(
        lessons=lessons,
        weeks=sorted(weeks.values(), key=lambda w: w.start, reverse=True),
        confirmed=len(confirmed),
        present=sum(1 for x in confirmed if x.record.status == AttendanceRecord.Status.PRESENT),
        unconfirmed=len(lessons) - len(confirmed),
        coverage=sum(covs) / len(covs) if covs else None,
        gaze_lessons=len(watched),
        gaze_seconds=tracked,
        frontal_share=sum(a.frontal_seconds for a in watched) / tracked if tracked else None,
    )


# ---------------------------------------------------------------------------
# Ruhiy holat (3-bosqich): signallar, soʻrovnoma, psixolog xulosasi
# Yuz ifodasidan hech narsa aniqlanmaydi. Signal — tashxis emas; xulosani faqat psixolog chiqaradi.
# Koʻrish huquqi: ogʻish signallari (qatnashish, bosh yoʻnalishi) — psixolog va sinf rahbari;
# soʻrovnoma javoblari, ulardan chiqqan signallar va xulosalar — faqat psixolog.
# ---------------------------------------------------------------------------
SURVEY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 0/O, 1/I adashmasin
SURVEY_CODE_LENGTH = 8
SURVEY_MAX_DAYS = 14


def can_manage_wellbeing(user: User) -> bool:
    return user.is_psychologist


def wellbeing_students(user: User):
    return Student.objects.filter(school_class__in=profile_classes(user), is_active=True)


def _deviation_inputs(student_ids: list[int], today: date) -> dict[int, tuple[list[wb.WeekStat], list[bool]]]:
    """Har bir oʻquvchi uchun haftalik koʻrsatkichlar va oxirgi darslar (faqat tasdiqlangan), bir necha soʻrovda."""
    weeks_back = wb.RECENT_WEEKS + wb.BASELINE_WEEKS + 1
    start = timezone.make_aware(datetime.combine(today - timedelta(weeks=weeks_back), datetime.min.time()))
    recs = list(
        AttendanceRecord.objects.filter(
            student_id__in=student_ids, session__status=Session.Status.CONFIRMED, session__started_at__gte=start
        )
        .exclude(session__pilot_blind=True, session__ground_truth_at__isnull=True)
        .values_list("student_id", "session_id", "session__started_at", "status")
        .order_by("-session__started_at")
    )
    stats = {
        (x.student_id, x.session_id): x
        for x in StudentLessonStat.objects.filter(student_id__in=student_ids, session_id__in={r[1] for r in recs})
    }
    weeks: dict[int, dict[date, wb.WeekStat]] = {}
    statuses: dict[int, list[bool]] = {}
    for sid, sess_id, started, status in recs:
        came = status == AttendanceRecord.Status.PRESENT
        statuses.setdefault(sid, []).append(came)
        day = timezone.localtime(started).date()
        monday = day - timedelta(days=day.weekday())
        w = weeks.setdefault(sid, {}).setdefault(monday, wb.WeekStat(monday, 0, 0))
        w.lessons += 1
        w.present += came
        st = stats.get((sid, sess_id))
        if came and st is not None and st.tracked_seconds > 0:
            w.frontal_seconds += st.frontal_seconds
            w.tracked_seconds += st.tracked_seconds
    return {
        sid: (sorted(weeks.get(sid, {}).values(), key=lambda w: w.start, reverse=True), statuses.get(sid, []))
        for sid in student_ids
    }


def _survey_answers(student_ids: list[int]) -> dict[int, list[wb.SurveyAnswer]]:
    out: dict[int, list[wb.SurveyAnswer]] = {}
    for r in WellbeingResponse.objects.filter(student_id__in=student_ids).order_by("-submitted_at"):
        out.setdefault(r.student_id, []).append(_as_answer(r))
    return out


def _as_answer(r: WellbeingResponse) -> wb.SurveyAnswer:
    return wb.SurveyAnswer(timezone.localtime(r.submitted_at).date(),
                           {f: getattr(r, f) for f in wb.ANSWER_FIELDS}, r.wants_talk)


def _latest_notes(student_ids: list[int]) -> dict[int, PsychologistNote]:
    out: dict[int, PsychologistNote] = {}
    for n in PsychologistNote.objects.filter(student_id__in=student_ids).select_related("author").order_by("-created_at"):
        out.setdefault(n.student_id, n)
    return out


def _review_due(note: PsychologistNote | None, today: date) -> list[wb.Signal]:
    if note and note.next_review and note.next_review <= today:
        return [wb.Signal("review_due", wb.Level.MEDIUM,
                          f"Rejalashtirilgan koʻrik vaqti keldi: {note.next_review:%d.%m.%Y}", note.next_review, True)]
    return []


@dataclass
class SignalRow:
    student: Student
    signals: list[wb.Signal]
    last_note: PsychologistNote | None = None

    @property
    def level(self) -> int:
        return max(s.level for s in self.signals)

    @property
    def reviewed(self) -> bool:
        """Psixolog eng soʻnggi signaldan keyin xulosa yozgan."""
        if not self.last_note:
            return False
        return timezone.localtime(self.last_note.created_at).date() >= max(s.since for s in self.signals)


def signal_rows(user: User, students, today: date | None = None) -> list[SignalRow]:
    """Signali bor oʻquvchilar: koʻrib chiqilmaganlari va yuqori darajalilari birinchi."""
    today = today or timezone.localdate()
    students = list(students)
    ids = [s.pk for s in students]
    if not ids or not (user.is_psychologist or user.is_teacher):
        return []
    private = can_manage_wellbeing(user)
    dev = _deviation_inputs(ids, today)
    answers = _survey_answers(ids) if private else {}
    notes = _latest_notes(ids) if private else {}
    rows = []
    for st in students:
        weeks, statuses = dev[st.pk]
        sig = wb.deviation_signals(weeks, statuses, today)
        if private:
            sig += wb.survey_signals(answers.get(st.pk, [])) + _review_due(notes.get(st.pk), today)
        if sig:
            rows.append(SignalRow(st, wb.sort_signals(sig), notes.get(st.pk)))
    rows.sort(key=lambda r: (r.reviewed, -r.level, r.student.full_name))
    return rows


@dataclass
class ResponseView:
    response: WellbeingResponse
    score: float
    answers: list[tuple[str, int]]  # (savol, ball)


@dataclass
class WellbeingView:
    private: bool  # psixolog: javoblar va xulosalar koʻrinadi
    signals: list[wb.Signal]
    responses: list[ResponseView]
    notes: list[PsychologistNote]


def student_wellbeing(user: User, student: Student) -> WellbeingView | None:
    if not can_view_trends(user, student):
        return None
    rows = signal_rows(user, [student])
    private = can_manage_wellbeing(user)
    responses, notes = [], []
    if private:
        for r in student.wellbeing_responses.order_by("-submitted_at")[:20]:
            responses.append(ResponseView(r, _as_answer(r).score,
                                          [(q, getattr(r, f)) for f, q, _, _ in wb.QUESTIONS]))
        notes = list(student.psych_notes.select_related("author")[:50])
    return WellbeingView(private, rows[0].signals if rows else [], responses, notes)


def add_psych_note(student: Student, user: User, level: str, text: str, next_review=None) -> PsychologistNote:
    if not can_manage_wellbeing(user):
        raise PermissionDenied
    n = PsychologistNote(student=student, author=user, level=level, next_review=next_review)
    n.text = text.strip()
    n.save()
    audit(user, "psych_note_create", student, field="level", new=level)  # matn auditga yozilmaydi
    return n


def _new_code() -> str:
    while True:
        code = "".join(secrets.choice(SURVEY_CODE_ALPHABET) for _ in range(SURVEY_CODE_LENGTH))
        if not SurveyInvite.objects.filter(code=code).exists():
            return code


def normalize_code(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())[:SURVEY_CODE_LENGTH * 2]


def format_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def wellbeing_consented_ids(school_class_id: int) -> set[int]:
    return set(Consent.objects.filter(
        purpose=Consent.Purpose.WELLBEING, status=Consent.Status.ACTIVE,
        student__school_class_id=school_class_id, student__is_active=True,
    ).values_list("student_id", flat=True))


def create_survey(user: User, school_class: SchoolClass, days: int) -> WellbeingSurvey:
    if not can_manage_wellbeing(user):
        raise PermissionDenied
    if not 1 <= days <= SURVEY_MAX_DAYS:
        raise SessionError(f"Muddat 1–{SURVEY_MAX_DAYS} kun boʻlishi kerak")
    ids = wellbeing_consented_ids(school_class.pk)
    if not ids:
        raise SessionError("Bu sinfda soʻrovnomaga roziligi bor oʻquvchi yoʻq. Rozilikni administrator qayd etadi")
    with transaction.atomic():
        sv = WellbeingSurvey.objects.create(school_class=school_class, created_by=user,
                                            closes_at=timezone.now() + timedelta(days=days))
        SurveyInvite.objects.bulk_create([SurveyInvite(survey=sv, student_id=i, code=_new_code()) for i in sorted(ids)])
    audit(user, "survey_create", sv, note=f"sinf={school_class.pk} kodlar={len(ids)}")
    return sv


def close_survey(survey: WellbeingSurvey, user: User) -> None:
    if not can_manage_wellbeing(user):
        raise PermissionDenied
    if survey.closed_at is None:
        survey.closed_at = timezone.now()
        survey.save(update_fields=["closed_at"])
        audit(user, "survey_close", survey)


def _invite_usable(inv: SurveyInvite) -> bool:
    return (inv.used_at is None and inv.survey.is_open and inv.student.is_active
            and active_consent(inv.student, Consent.Purpose.WELLBEING) is not None)


def survey_invite(code: str) -> SurveyInvite | None:
    """Kod yaroqli boʻlsa — taklifnoma. Yaroqsizlik sababi oʻquvchiga aytilmaydi."""
    code = normalize_code(code)
    if len(code) != SURVEY_CODE_LENGTH:
        return None
    inv = SurveyInvite.objects.select_related("survey", "student").filter(code=code).first()
    return inv if inv and _invite_usable(inv) else None


def submit_survey(code: str, answers: dict[str, int], wants_talk: bool, comment: str) -> WellbeingResponse:
    code = normalize_code(code)
    if set(answers) != set(wb.ANSWER_FIELDS) or not all(1 <= int(v) <= 5 for v in answers.values()):
        raise SessionError("Hamma savolga javob bering")
    with transaction.atomic():
        inv = SurveyInvite.objects.select_for_update().select_related("survey", "student").filter(code=code).first()
        if not inv or not _invite_usable(inv):
            raise SessionError("Kod yaroqsiz yoki allaqachon ishlatilgan")
        r = WellbeingResponse(survey=inv.survey, student=inv.student, wants_talk=bool(wants_talk),
                              **{f: int(answers[f]) for f in wb.ANSWER_FIELDS})
        r.comment = (comment or "").strip()[:2000]
        r.save()
        inv.used_at = r.submitted_at
        inv.save(update_fields=["used_at"])
    audit(None, "survey_submit", r, note=f"soʻrovnoma={inv.survey_id}")  # javob mazmuni auditga yozilmaydi
    return r
