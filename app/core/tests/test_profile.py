"""Oʻquvchi profili (F-18), qarash yozuvi (F-20), rozilik va bir xil rasmlardan himoya."""
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
from cryptography.fernet import Fernet
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core import crypto, services
from core.models import (
    AttendanceRecord,
    AuditLog,
    Camera,
    Consent,
    FaceTemplate,
    RecognitionSettings,
    Room,
    SchoolClass,
    Session,
    Student,
    StudentLessonStat,
    TeacherAssignment,
    User,
    VisibilityInterval,
)
from vision.attention import AttentionDelta
from vision.matcher import FaceQuality

KEY = Fernet.generate_key().decode()
CONSENT = {"given_by": "Ota", "relation": "ota", "document_type": "paper", "document_ref": "1",
           "given_on": "2026-11-01"}


def delta(observed, frontal, longest=0.0, slots=None):
    """Worker oʻlchovi: koʻringan vaqtning qolgani «yon tomonga»."""
    d = AttentionDelta(longest_off=longest, slots=slots or {})
    d.seconds.update({"F": frontal, "A": observed - frontal})
    return d


def unit(i):
    v = np.zeros(128, np.float32)
    v[i] = 1.0
    return v


class FakeEngine:
    """Har kadrda 2 ta yuz: chapdagi — 1-yoʻnalish vektori, oʻngdagi — 2-vektor. Oʻngdagi boshini burgan.

    left_down — chapdagi boshini pastga egdi; left_hidden — chapdagi yuzi koʻrinmaydi (joyida)."""

    def __init__(self, left_down=False, left_hidden=False):
        self.left_down, self.left_hidden = left_down, left_hidden

    def detect(self, frame, max_width=None):
        def row(x, nose_shift, nose_y=50):
            pts = [x + 20, 30, x + 60, 30, x + 40 + nose_shift, nose_y, x + 25, 70, x + 55, 70]
            return [x, 10, 80, 80, *pts, 0.95]
        rows = [] if self.left_hidden else [row(100, 0, 64 if self.left_down else 50)]
        return np.array(rows + [row(500, 18)], np.float32)

    def analyze(self, frame, row, with_feature=True):
        return SimpleNamespace(feature=unit(0) if row[0] < 300 else unit(1), quality=FaceQuality(80, 500, 5, 0.95))


@override_settings(FIELD_ENCRYPTION_KEYS=[KEY])
class ProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        crypto.reset_cache()
        mk = User.objects.create_user
        cls.admin = mk("admin", password="x" * 10, role=User.Role.ADMIN)
        cls.teacher = mk("fan", password="x" * 10)
        cls.homeroom = mk("rahbar", password="x" * 10)
        cls.psych = mk("psix", password="x" * 10, role=User.Role.PSYCHOLOGIST)
        room = Room.objects.create(name="101")
        cam = Camera(room=room, name="cam")
        cam.rtsp_url = "rtsp://10.0.0.5/1"
        cam.save()
        cls.cls_ = SchoolClass.objects.create(name="7-A", academic_year="2026-2027", homeroom_teacher=cls.homeroom)
        cls.other_cls = SchoolClass.objects.create(name="7-B", academic_year="2026-2027")
        cls.a = Student.objects.create(full_name="Aliyev Ali", school_class=cls.cls_)
        cls.b = Student.objects.create(full_name="Boboyev Bek", school_class=cls.cls_)
        cls.c = Student.objects.create(full_name="Chori Choriyev", school_class=cls.other_cls)
        cls.assignment = TeacherAssignment.objects.create(teacher=cls.teacher, school_class=cls.cls_, room=room)

    def setUp(self):
        crypto.reset_cache()

    def template(self, student, vec):
        FaceTemplate.objects.create(student=student, vector_encrypted=crypto.encrypt_embedding(vec),
                                    model_version="t", quality_score=1, face_size_px=100)

    def lesson(self, start, present=True, seen_seconds=0, confirm=True, **kw):
        s = services.start_session(self.teacher, self.assignment, **kw)
        Session.objects.filter(pk=s.pk).update(started_at=start, first_frame_at=start)
        r = AttendanceRecord.objects.get(session=s, student=self.a)
        if seen_seconds:
            services.camera_mark_recognized(s.pk, self.a.pk, start + timedelta(minutes=7), 0.8)
            VisibilityInterval.objects.create(session=s, student=self.a, started_at=start,
                                              ended_at=start + timedelta(seconds=seen_seconds), frames=10)
        r.refresh_from_db()
        services.set_mark(r, self.teacher, "present" if present else "absent")
        s.refresh_from_db()
        services.end_session(s, self.teacher)
        Session.objects.filter(pk=s.pk).update(ended_at=start + timedelta(minutes=40))
        if confirm:
            s.refresh_from_db()
            services.confirm_session(s, self.teacher)
        return s

    # --- F-18: hisob ---
    def test_profile_numbers_weeks_and_coverage(self):
        monday = timezone.make_aware(timezone.datetime(2026, 11, 16, 9, 0))
        self.lesson(monday, seen_seconds=1200)  # 40 daqiqadan 20 daqiqasi
        self.lesson(monday + timedelta(days=1), present=False)
        self.lesson(monday + timedelta(days=7), seen_seconds=2400)
        self.lesson(monday + timedelta(days=8), confirm=False)  # hisobga kirmaydi
        p = services.student_profile(self.a)
        self.assertEqual((p.confirmed, p.present, p.unconfirmed), (3, 2, 1))
        self.assertAlmostEqual(p.coverage, 0.75)
        self.assertEqual([(w.start.isoformat(), w.lessons, w.present) for w in p.weeks],
                         [("2026-11-23", 1, 1), ("2026-11-16", 2, 1)])
        first = p.lessons[-1]
        self.assertEqual((first.arrival_minutes, round(first.coverage, 2)), (7, 0.5))

    def test_camera_false_positive_not_in_profile(self):
        """Kamera tanidi, oʻqituvchi «Kelmadi» dedi: koʻrinish vaqti profilga oʻtmaydi."""
        self.lesson(timezone.make_aware(timezone.datetime(2026, 11, 16, 9, 0)), present=False, seen_seconds=600)
        p = services.student_profile(self.a)
        self.assertEqual((p.present, p.coverage), (0, None))
        self.assertIsNone(p.lessons[0].arrival_minutes)
        self.assertIsNone(p.lessons[0].last_seen_at)

    def test_unfinished_pilot_hidden(self):
        s = services.start_session(self.teacher, self.assignment, pilot_blind=True)
        services.camera_mark_recognized(s.pk, self.a.pk, timezone.now(), 0.8)
        s.refresh_from_db()
        services.end_session(s, self.teacher)
        self.assertEqual(services.student_profile(self.a).lessons, [])
        Session.objects.filter(pk=s.pk).update(ground_truth_at=timezone.now())
        self.assertEqual(len(services.student_profile(self.a).lessons), 1)

    def test_empty_profile_renders(self):
        self.client.force_login(self.psych)
        self.assertContains(self.client.get(reverse("student_profile", args=[self.b.pk])), "Dars yozuvi yoʻq")

    # --- F-21: ruxsatlar ---
    def test_access_matrix_and_audit(self):
        url = reverse("student_profile", args=[self.a.pk])
        for user, code in ((self.admin, 200), (self.psych, 200), (self.homeroom, 200), (self.teacher, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, code, user.username)
        self.assertEqual(AuditLog.objects.filter(action="profile_view", object_id=str(self.a.pk)).count(), 3)
        self.client.force_login(self.homeroom)  # boshqa sinf oʻquvchisi
        self.assertEqual(self.client.get(reverse("student_profile", args=[self.c.pk])).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_admin_sees_attendance_but_not_trend(self):
        url = reverse("student_profile", args=[self.a.pk])
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(url), "Haftalik trend")
        self.client.force_login(self.psych)
        self.assertContains(self.client.get(url), "Haftalik trend")

    def test_list_scope(self):
        self.client.force_login(self.homeroom)
        r = self.client.get(reverse("profile_list"))
        self.assertContains(r, "Aliyev Ali")
        self.assertNotContains(r, "Chori Choriyev")
        self.client.force_login(self.psych)
        self.assertContains(self.client.get(reverse("profile_list")), "Chori Choriyev")
        self.client.force_login(self.teacher)
        self.assertEqual(self.client.get(reverse("profile_list")).status_code, 403)

    def test_psychologist_has_no_session_or_admin_access(self):
        s = services.start_session(self.teacher, self.assignment)
        self.client.force_login(self.psych)
        self.assertRedirects(self.client.get(reverse("dashboard")), reverse("wellbeing_index"))
        for name, args in (("session_detail", [s.pk]), ("session_camera", [s.pk]), ("students", []), ("audit_log", [])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403, name)

    def test_inactive_or_changed_role_loses_access(self):
        self.homeroom.role = User.Role.PSYCHOLOGIST
        self.homeroom.is_active = False
        self.assertFalse(services.can_view_profile(self.homeroom, self.a))

    # --- rozilik ---
    def test_consent_web_flow_admin_only(self):
        give, take = (reverse(n, args=[self.a.pk]) for n in ("consent_give", "consent_withdraw"))
        for user in (self.psych, self.homeroom, self.teacher):
            self.client.force_login(user)
            self.assertEqual(self.client.post(give, CONSENT).status_code, 403)
        self.client.force_login(self.admin)
        future = (timezone.localdate() + timedelta(days=2)).isoformat()
        self.assertEqual(self.client.post(give, {**CONSENT, "given_on": future}).status_code, 400)
        self.client.post(give, CONSENT)
        self.client.post(give, CONSENT)  # takror — ikkinchisi yozilmaydi
        self.assertEqual(Consent.objects.filter(student=self.a, status="active").count(), 1)
        s = services.start_session(self.teacher, self.assignment)
        services.record_attention(s.pk, {self.a.pk: delta(10.0, 4.0)})
        self.client.post(take)
        self.assertFalse(Consent.objects.filter(student=self.a, status="active").exists())
        self.assertFalse(StudentLessonStat.objects.exists())
        self.assertEqual(AuditLog.objects.filter(action__startswith="consent_").count(), 2)

    def test_withdraw_requires_admin(self):
        with self.assertRaises(PermissionDenied):
            services.withdraw_behavior_consent(self.a, self.psych)

    def test_gaze_written_only_with_consent_and_accumulates(self):
        s = services.start_session(self.teacher, self.assignment)
        services.give_behavior_consent(self.a, self.admin, **CONSENT)
        Consent.objects.create(student=self.b, purpose="attendance", recorded_by=self.admin, **CONSENT)
        both = {self.a.pk: delta(2.0, 1.0, slots={0: "F"}), self.b.pk: delta(2.0, 1.0)}
        services.record_attention(s.pk, both)
        both[self.a.pk] = delta(2.0, 1.0, longest=7.0, slots={0: "A", 2: "D"})
        services.record_attention(s.pk, both)
        stat = StudentLessonStat.objects.get()  # faqat «a»: davomat roziligi qarashni qamramaydi
        self.assertEqual((stat.student_id, stat.observed_seconds, stat.frontal_seconds), (self.a.pk, 4.0, 2.0))
        self.assertEqual((stat.away_seconds, stat.longest_off_seconds, stat.timeline), (2.0, 7.0, "A.D"))
        services.withdraw_behavior_consent(self.a, self.admin)
        self.assertEqual(services.record_attention(s.pk, both), 0)  # xotirada qolgani yozilmaydi
        self.assertFalse(StudentLessonStat.objects.exists())

    # --- worker zanjiri ---
    def run_worker(self, session, seconds=8, engine=lambda k: FakeEngine()):
        from vision import worker as w

        session.refresh_from_db()
        r = w.SessionRunner(session.pk, None)
        r.setup(session, RecognitionSettings.get())
        t0 = session.started_at
        for k in range(int(seconds / 0.2)):
            r._process(engine(k), None, t0 + timedelta(seconds=k * 0.2))
        r._flush_attention()
        return r

    def test_worker_links_gaze_to_each_consented_student(self):
        self.template(self.a, unit(0))
        self.template(self.b, unit(1))
        for st in (self.a, self.b):
            services.give_behavior_consent(st, self.admin, **CONSENT)
        s = services.start_session(self.teacher, self.assignment)
        self.run_worker(s)
        self.assertEqual(s.records.filter(camera_status="recognized").count(), 2)
        stat = {x.student_id: x for x in StudentLessonStat.objects.all()}
        # 8 s dan ~4 s tasdiqlashga ketadi (5 mustaqil kadr, sekundiga bitta qayta tekshiruv)
        self.assertAlmostEqual(stat[self.a.pk].observed_seconds, 3.8, delta=0.5)
        self.assertEqual(stat[self.a.pk].frontal_seconds, stat[self.a.pk].observed_seconds)  # toʻgʻri qaragan
        self.assertEqual(stat[self.b.pk].frontal_seconds, 0)  # boshini burgan

    def test_worker_without_consent_recognizes_but_no_gaze(self):
        self.template(self.a, unit(0))
        self.template(self.b, unit(1))
        s = services.start_session(self.teacher, self.assignment)
        self.run_worker(s)
        self.assertEqual(s.records.filter(camera_status="recognized").count(), 2)
        self.assertFalse(StudentLessonStat.objects.exists())

    # --- F-20: darsdagi xatti-harakat ---
    def consent_both(self):
        self.template(self.a, unit(0))
        self.template(self.b, unit(1))
        for st in (self.a, self.b):
            services.give_behavior_consent(st, self.admin, **CONSENT)

    def test_worker_records_head_down_and_hidden(self):
        self.consent_both()
        s = services.start_session(self.teacher, self.assignment)

        def engine(k):  # 0–6 s toʻgʻri, 6–8 s pastga, 8–9 s yuz yoʻq, keyin yana toʻgʻri
            return FakeEngine(left_down=30 <= k < 40, left_hidden=40 <= k < 45)
        self.run_worker(s, seconds=14, engine=engine)
        a = StudentLessonStat.objects.get(student=self.a)
        self.assertAlmostEqual(a.down_seconds, 2.0, delta=0.4)
        self.assertAlmostEqual(a.hidden_seconds, 1.0, delta=0.4)
        self.assertEqual(a.away_seconds, 0)
        self.assertGreater(a.frontal_seconds, 5)
        self.assertAlmostEqual(a.longest_off_seconds, 3.0, delta=0.4)  # pastga + yuz yoʻq, uzluksiz
        self.assertIn("F", a.timeline)
        b = StudentLessonStat.objects.get(student=self.b)
        self.assertEqual((b.frontal_seconds, b.down_seconds), (0, 0))
        self.assertGreater(b.away_seconds, 5)  # butun dars boshini burgan

    def test_teacher_present_is_watched_without_camera_confirmation(self):
        self.consent_both()
        RecognitionSettings.get()
        RecognitionSettings.objects.filter(pk=1).update(confirm_frames=1000)  # kamera hech kimni tasdiqlamaydi
        s = services.start_session(self.teacher, self.assignment)
        services.set_mark(AttendanceRecord.objects.get(session=s, student=self.a), self.teacher, "present")
        self.run_worker(s)
        self.assertFalse(s.records.filter(camera_status="recognized").exists())
        self.assertEqual(list(StudentLessonStat.objects.values_list("student_id", flat=True)), [self.a.pk])

    def test_teacher_absent_is_not_watched(self):
        """Kamera tanidi, oʻqituvchi «Kelmadi» dedi — bu odam oʻquvchi nomidan kuzatilmaydi."""
        self.consent_both()
        s = services.start_session(self.teacher, self.assignment)
        services.set_mark(AttendanceRecord.objects.get(session=s, student=self.b), self.teacher, "absent")
        self.run_worker(s)
        self.assertEqual(s.records.filter(camera_status="recognized").count(), 2)
        self.assertEqual(list(StudentLessonStat.objects.values_list("student_id", flat=True)), [self.a.pk])

    def test_profile_shows_attention_only_for_lessons_attended(self):
        services.give_behavior_consent(self.a, self.admin, **CONSENT)
        monday = timezone.make_aware(timezone.datetime(2026, 11, 16, 9, 0))
        came = self.lesson(monday, seen_seconds=600)
        missed = self.lesson(monday + timedelta(days=1), present=False, seen_seconds=600)
        services.record_attention(came.pk, {self.a.pk: delta(10.0, 6.0)})
        services.record_attention(missed.pk, {self.a.pk: delta(10.0, 1.0)})  # xato moslik — profilga kirmaydi
        p = services.student_profile(self.a)
        self.assertAlmostEqual(p.frontal_share, 0.6)
        self.assertEqual((p.gaze_lessons, p.weeks[0].frontal_share), (1, 0.6))
        self.assertIsNone(p.lessons[0].attention)
        self.client.force_login(self.psych)
        self.assertContains(self.client.get(reverse("student_profile", args=[self.a.pk])),
                            reverse("lesson_attention", args=[came.pk]))

    def test_attention_page_access_and_observer_agreement(self):
        from core.models import ObserverAnnotation

        services.give_behavior_consent(self.a, self.admin, **CONSENT)
        s = services.start_session(self.teacher, self.assignment)
        services.set_mark(AttendanceRecord.objects.get(session=s, student=self.a), self.teacher, "present")
        services.set_mark(AttendanceRecord.objects.get(session=s, student=self.b), self.teacher, "present")
        services.record_attention(s.pk, {self.a.pk: delta(30.0, 20.0, slots={0: "F", 1: "F", 2: "D"})})
        t = s.started_at
        for sec, ev in ((5, "look_board"), (25, "head_down"), (5, "distracted"), (300, "look_board"), (5, "other")):
            ObserverAnnotation.objects.create(session=s, student=self.a, at=t + timedelta(seconds=sec), event=ev)
        att = services.session_attention(s)
        self.assertEqual((len(att.rows), att.no_consent, att.no_data), (1, 1, 0))
        self.assertEqual(att.rows[0].minutes[0].state, "F")
        ag = att.agreement
        self.assertEqual((ag["total"], ag["measured"], ag["agree"]), (4, 3, 2))  # 300 s da kamera kuzatmagan

        url = reverse("lesson_attention", args=[s.pk])
        for user, code in ((self.psych, 200), (self.homeroom, 200), (self.teacher, 403), (self.admin, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, code, user.username)
        self.client.force_login(self.psych)
        self.assertContains(self.client.get(url), "Aliyev Ali")
        self.assertEqual(AuditLog.objects.filter(action="attention_view").count(), 3)

    def test_attention_hidden_during_blind_pilot(self):
        s = services.start_session(self.teacher, self.assignment, pilot_blind=True)
        self.client.force_login(self.psych)
        self.assertEqual(self.client.get(reverse("lesson_attention", args=[s.pk])).status_code, 403)

    # --- bir xil rasmdan himoya ---
    def test_same_photo_on_two_students_is_never_recognized_and_is_reported(self):
        """2026-11-30 dagi holat: bitta rasm bir necha oʻquvchida — kamera hech birini tanimaydi."""
        self.template(self.a, unit(0))
        self.template(self.b, unit(0))
        s = services.start_session(self.teacher, self.assignment)
        self.run_worker(s)
        self.assertFalse(s.records.filter(camera_status="recognized").exists())
        self.assertEqual(services.template_conflicts(self.cls_.pk), {self.a.pk: {self.b.pk}, self.b.pk: {self.a.pk}})
        self.client.force_login(self.admin)
        for url in (reverse("students") + f"?class={self.cls_.pk}", reverse("photos") + f"?student={self.a.pk}"):
            self.assertContains(self.client.get(url), "rasm boshqa oʻquvchida ham bor")

    def test_duplicate_reason(self):
        mixed = unit(0) * 0.7 + unit(1) * 0.714
        known = [(self.a.pk, unit(0)), (self.b.pk, unit(1))]
        self.assertIn("allaqachon", services._duplicate_reason(self.a, unit(0), known))
        self.assertIn("Boboyev", services._duplicate_reason(self.a, unit(1), known))
        self.assertEqual(services._duplicate_reason(self.a, mixed, known), "")  # oʻxshash, lekin bir xil emas
        self.assertEqual(services._duplicate_reason(self.a, unit(5), []), "")

    def test_distinct_templates_have_no_conflict(self):
        self.template(self.a, unit(0))
        self.template(self.a, unit(0))  # bitta oʻquvchining oʻz nusxasi — boshqa oʻquvchi bilan ziddiyat emas
        self.template(self.b, unit(1))
        self.assertEqual(services.template_conflicts(self.cls_.pk), {})

    def test_homeroom_set_from_class_form(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("sinflar_edit", args=[self.other_cls.pk]),
                         {"name": "7-B", "academic_year": "2026-2027", "homeroom_teacher": self.teacher.pk})
        self.other_cls.refresh_from_db()
        self.assertEqual(self.other_cls.homeroom_teacher, self.teacher)
        self.assertContains(self.client.get(reverse("sinflar_list")), "Sinf rahbari")
