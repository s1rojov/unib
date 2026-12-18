"""Ruhiy holat (3-bosqich): signal qoidalari, soʻrovnoma, psixolog xulosasi va koʻrish huquqlari."""
from datetime import date, timedelta

from cryptography.fernet import Fernet
from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core import crypto, services
from core import wellbeing as wb
from core.models import (
    AttendanceRecord,
    AuditLog,
    Camera,
    Consent,
    PsychologistNote,
    Room,
    SchoolClass,
    Session,
    Student,
    SurveyInvite,
    TeacherAssignment,
    User,
    WellbeingResponse,
)

KEY = Fernet.generate_key().decode()
CONSENT = {"given_by": "Ona", "relation": "ona", "document_type": "paper", "document_ref": "7",
           "given_on": "2026-11-01"}
GOOD = {f: 4 for f in wb.ANSWER_FIELDS}
TODAY = date(2026, 12, 16)  # chorshanba


def weeks(*rows, frontal=None):
    """rows: (darslar, keldi) — yangisi birinchi; frontal: [(doska_s, kuzatilgan_s)] — xuddi shu tartibda."""
    monday = TODAY - timedelta(days=TODAY.weekday())
    out = []
    for i, (n, p) in enumerate(rows):
        w = wb.WeekStat(monday - timedelta(weeks=i), n, p)
        if frontal:
            w.frontal_seconds, w.tracked_seconds = frontal[i]
        out.append(w)
    return out


class DeviationRuleTests(SimpleTestCase):
    def kinds(self, sig):
        return [s.kind for s in sig]

    def test_attendance_drop_against_own_baseline(self):
        sig = wb.deviation_signals(weeks((3, 1), (3, 1), *[(3, 3)] * 6), [True, False], TODAY)
        self.assertEqual(self.kinds(sig), ["attendance"])
        self.assertEqual(sig[0].level, wb.Level.HIGH)  # 100% → 33%
        self.assertIn("33%", sig[0].text)

    def test_usual_low_attendance_is_not_a_signal(self):
        """Doim 50% qatnashgan oʻquvchi uchun 50% — odatiy holat."""
        self.assertEqual(wb.deviation_signals(weeks(*[(2, 1)] * 8), [True], TODAY), [])

    def test_no_baseline_no_signal(self):
        self.assertEqual(wb.deviation_signals(weeks((3, 0), (3, 0), (3, 3)), [True], TODAY), [])

    def test_stale_data_not_compared(self):
        """Taʼtildan keyin eski haftalar «hozirgi» deb hisoblanmaydi."""
        sig = wb.deviation_signals(weeks((3, 1), (3, 1), *[(3, 3)] * 6), [True], TODAY + timedelta(days=30))
        self.assertEqual(sig, [])

    def test_frontal_drop_needs_enough_observation(self):
        rows = [(3, 3)] * 8
        drop = [(1200, 3600), (1200, 3600)] + [(3000, 3600)] * 6
        self.assertEqual(self.kinds(wb.deviation_signals(weeks(*rows, frontal=drop), [True], TODAY)), ["frontal"])
        short = [(10, 60), (10, 60)] + [(3000, 3600)] * 6
        self.assertEqual(wb.deviation_signals(weeks(*rows, frontal=short), [True], TODAY), [])

    def test_absent_streak(self):
        sig = wb.deviation_signals(weeks((3, 0)), [False, False, False, True], TODAY)
        self.assertEqual(self.kinds(sig), ["absent_streak"])


class SurveyRuleTests(SimpleTestCase):
    def ans(self, days_ago=0, talk=False, **kw):
        return wb.SurveyAnswer(TODAY - timedelta(days=days_ago), {**GOOD, **kw}, talk)

    def test_good_answers_no_signal(self):
        self.assertEqual(wb.survey_signals([self.ans()]), [])

    def test_wants_talk_is_urgent_and_private(self):
        sig = wb.survey_signals([self.ans(talk=True)])
        self.assertEqual((sig[0].kind, sig[0].level, sig[0].private), ("wants_talk", wb.Level.URGENT, True))

    def test_low_score_and_lowest_item(self):
        kinds = {s.kind for s in wb.survey_signals([self.ans(mood=1, sleep=2, safety=2, friends=2, workload=2)])}
        self.assertEqual(kinds, {"survey_low", "survey_item"})

    def test_single_unsafe_answer_flagged(self):
        sig = wb.survey_signals([self.ans(safety=1)])
        self.assertEqual([s.kind for s in sig], ["survey_item"])
        self.assertIn("xavfsiz", sig[0].text)

    def test_drop_against_own_history(self):
        cur = self.ans(mood=3, sleep=3, safety=3, friends=3, workload=3)
        prev = [self.ans(14, mood=5, sleep=5, safety=4, friends=4, workload=4)]
        self.assertEqual([s.kind for s in wb.survey_signals([cur, *prev])], ["survey_drop"])
        self.assertEqual(wb.survey_signals([cur]), [])

    def test_sorting_urgent_first(self):
        sig = wb.sort_signals(wb.survey_signals([self.ans(talk=True, safety=1)]))
        self.assertEqual(sig[0].kind, "wants_talk")


@override_settings(FIELD_ENCRYPTION_KEYS=[KEY])
class WellbeingFlowTests(TestCase):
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
        cls.a = Student.objects.create(full_name="Aliyev Ali", school_class=cls.cls_)
        cls.b = Student.objects.create(full_name="Boboyev Bek", school_class=cls.cls_)
        cls.assignment = TeacherAssignment.objects.create(teacher=cls.teacher, school_class=cls.cls_, room=room)

    def setUp(self):
        crypto.reset_cache()

    def consent(self, st):
        return services.give_consent(st, self.admin, Consent.Purpose.WELLBEING, **CONSENT)

    def survey(self):
        return services.create_survey(self.psych, self.cls_, 3)

    def code(self, sv, st):
        return SurveyInvite.objects.get(survey=sv, student=st).code

    # --- soʻrovnoma ---
    def test_survey_only_for_consented_and_only_by_psychologist(self):
        with self.assertRaises(services.SessionError):
            self.survey()  # roziligi bor oʻquvchi yoʻq
        self.consent(self.a)
        for user in (self.admin, self.homeroom, self.teacher):
            with self.assertRaises(PermissionDenied):
                services.create_survey(user, self.cls_, 3)
        sv = self.survey()
        self.assertEqual(list(sv.invites.values_list("student_id", flat=True)), [self.a.pk])
        code = self.code(sv, self.a)
        self.assertEqual(len(code), services.SURVEY_CODE_LENGTH)
        self.assertTrue(set(code) <= set(services.SURVEY_CODE_ALPHABET))

    def test_student_web_flow_one_time_code(self):
        self.consent(self.a)
        sv = self.survey()
        code = services.format_code(self.code(sv, self.a)).lower()  # kichik harf va chiziqcha bilan ham qabul qilinadi
        c = self.client
        self.assertRedirects(c.get(reverse("survey_fill")), reverse("survey_entry"))
        r = c.post(reverse("survey_entry"), {"code": "XXXX-XXXX"})
        self.assertContains(r, "Kod notoʻgʻri")
        self.assertRedirects(c.post(reverse("survey_entry"), {"code": code}), reverse("survey_fill"))
        self.assertContains(c.get(reverse("survey_fill")), "Oʻzingizni qanday his qilyapsiz")
        self.assertEqual(c.post(reverse("survey_fill"), {"mood": "3"}).status_code, 200)  # toʻliq emas
        data = {**{k: str(v) for k, v in GOOD.items()}, "wants_talk": "on", "comment": "Uyda janjal boʻlyapti"}
        self.assertRedirects(c.post(reverse("survey_fill"), data), reverse("survey_thanks"),
                             fetch_redirect_response=False)
        self.assertContains(c.get(reverse("survey_thanks")), "psixologi siz bilan bogʻlanadi")
        resp = WellbeingResponse.objects.get()
        self.assertEqual((resp.student, resp.mood, resp.wants_talk), (self.a, 4, True))
        self.assertNotIn("janjal", resp.comment_encrypted)  # izoh shifrlangan
        self.assertEqual(resp.comment, "Uyda janjal boʻlyapti")
        self.assertFalse(AuditLog.objects.filter(action="survey_submit", note__contains="janjal").exists())
        # ikkinchi marta ishlamaydi
        self.assertContains(c.post(reverse("survey_entry"), {"code": code}), "Kod notoʻgʻri")
        with self.assertRaises(services.SessionError):
            services.submit_survey(code, GOOD, False, "")

    def test_closed_survey_and_withdrawn_consent_invalidate_codes(self):
        self.consent(self.a)
        self.consent(self.b)
        sv = self.survey()
        services.submit_survey(self.code(sv, self.b), GOOD, False, "")
        services.withdraw_consent(self.a, self.admin, Consent.Purpose.WELLBEING)
        self.assertIsNone(services.survey_invite(self.code(sv, self.b)))  # ishlatilgan
        self.assertFalse(SurveyInvite.objects.filter(student=self.a).exists())  # ishlatilmagan kod oʻchdi
        n = services.withdraw_consent(self.b, self.admin, Consent.Purpose.WELLBEING)
        self.assertEqual((n, WellbeingResponse.objects.count()), (1, 0))
        self.consent(self.a)
        sv2 = self.survey()
        services.close_survey(sv2, self.psych)
        self.assertIsNone(services.survey_invite(self.code(sv2, self.a)))

    def test_behavior_consent_withdraw_keeps_survey(self):
        services.give_behavior_consent(self.a, self.admin, **CONSENT)
        self.consent(self.a)
        services.submit_survey(self.code(self.survey(), self.a), GOOD, False, "")
        services.withdraw_behavior_consent(self.a, self.admin)
        self.assertEqual(WellbeingResponse.objects.count(), 1)

    def test_consent_web_purpose(self):
        self.client.force_login(self.admin)
        url = reverse("consent_give", args=[self.a.pk])
        self.client.post(url, {**CONSENT, "purpose": "wellbeing"})
        self.assertTrue(services.active_consent(self.a, Consent.Purpose.WELLBEING))
        self.assertIsNone(services.active_consent(self.a, Consent.Purpose.BEHAVIOR))
        self.assertEqual(self.client.post(url, {**CONSENT, "purpose": "attendance"}).status_code, 403)

    # --- signallar va koʻrish huquqi ---
    def lesson(self, start, present):
        s = services.start_session(self.teacher, self.assignment)
        Session.objects.filter(pk=s.pk).update(started_at=start, first_frame_at=start)
        r = AttendanceRecord.objects.get(session=s, student=self.a)
        services.set_mark(r, self.teacher, "present" if present else "absent")
        services.set_mark(AttendanceRecord.objects.get(session=s, student=self.b), self.teacher, "present")
        s.refresh_from_db()
        services.end_session(s, self.teacher)
        s.refresh_from_db()
        services.confirm_session(s, self.teacher)

    def test_signal_rows_visibility(self):
        monday = timezone.make_aware(timezone.datetime(2026, 12, 14, 9, 0))
        for i in range(8):
            self.lesson(monday - timedelta(weeks=i), present=i >= 2)  # oxirgi 2 hafta kelmadi
        self.consent(self.b)
        services.submit_survey(self.code(self.survey(), self.b), {**GOOD, "safety": 1}, True, "")
        students = Student.objects.filter(school_class=self.cls_).order_by("full_name")

        psych = {r.student: [s.kind for s in r.signals] for r in services.signal_rows(self.psych, students, TODAY)}
        self.assertEqual(psych[self.a], ["attendance"])
        self.assertEqual(psych[self.b], ["wants_talk", "survey_item"])
        rows = services.signal_rows(self.psych, students, TODAY)
        self.assertEqual(rows[0].student, self.b)  # shoshilinch birinchi

        home = {r.student: [s.kind for s in r.signals] for r in services.signal_rows(self.homeroom, students, TODAY)}
        self.assertEqual(home, {self.a: ["attendance"]})  # soʻrovnoma signali sinf rahbariga koʻrinmaydi
        self.assertEqual(services.signal_rows(self.admin, students, TODAY), [])

        profile = reverse("student_profile", args=[self.b.pk])
        self.client.force_login(self.psych)
        r = self.client.get(profile)
        self.assertContains(r, "Soʻrovnoma javoblari")
        self.assertContains(r, "bad-text")  # «xavfsiz» savoliga 1
        self.client.force_login(self.homeroom)
        self.assertNotContains(self.client.get(profile), "oʻquvchining oʻzi aytgani, 5")
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(profile), "Soʻrovnomaga rozilik")

    def test_note_marks_signal_reviewed_and_review_due(self):
        self.consent(self.a)
        services.submit_survey(self.code(self.survey(), self.a), GOOD, True, "")
        st = Student.objects.filter(pk=self.a.pk)
        self.assertFalse(services.signal_rows(self.psych, st)[0].reviewed)
        services.add_psych_note(self.a, self.psych, "watch", "Suhbat oʻtkazildi", timezone.localdate())
        row = services.signal_rows(self.psych, st)[0]
        self.assertTrue(row.reviewed)
        self.assertIn("review_due", [s.kind for s in row.signals])

    def test_pages_permissions(self):
        self.consent(self.a)
        sv = self.survey()
        index, detail = reverse("wellbeing_index"), reverse("survey_detail", args=[sv.pk])
        for user, code in ((self.admin, 403), (self.teacher, 403), (self.homeroom, 200), (self.psych, 200)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(index).status_code, code, user)
        self.client.force_login(self.homeroom)
        self.assertNotContains(self.client.get(index), "Yangi soʻrovnoma")
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.post(reverse("survey_create"), {"school_class": self.cls_.pk, "days": 3}).status_code, 403)
        self.client.force_login(self.psych)
        r = self.client.get(detail)
        self.assertContains(r, services.format_code(self.code(sv, self.a)))
        self.assertContains(r, "Boboyev Bek")  # roziligi yoʻqlar roʻyxatida
        self.assertTrue(AuditLog.objects.filter(action="survey_view").exists())

    def test_psych_note_only_psychologist_sees(self):
        url = reverse("psych_note_add", args=[self.a.pk])
        for user in (self.admin, self.homeroom):
            self.client.force_login(user)
            self.assertEqual(self.client.post(url, {"level": "watch", "text": "x"}).status_code, 403)
        self.client.force_login(self.psych)
        self.client.post(url, {"level": "support", "text": "Maxfiy kuzatuv matni"})
        n = PsychologistNote.objects.get()
        self.assertNotIn("Maxfiy", n.text_encrypted)
        profile = reverse("student_profile", args=[self.a.pk])
        self.assertContains(self.client.get(profile), "Maxfiy kuzatuv matni")
        for user in (self.homeroom, self.admin):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(profile), "Maxfiy kuzatuv matni")
        self.assertFalse(AuditLog.objects.filter(action="psych_note_create", new_value__contains="Maxfiy").exists())
