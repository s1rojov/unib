"""Oʻquvchi profili (F-18): qatnashish tarixi va haftalik trend. Har bir koʻrish auditga yoziladi."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .. import services
from ..forms import ConsentForm, PsychNoteForm
from ..models import Consent, Session, Student
from .common import admin_required

MAX_LESSONS = 60
MAX_WEEKS = 12


@login_required
def profile_list(request):
    user = request.user
    if user.is_admin:
        return redirect("students")
    if not user.has_profiles:
        raise PermissionDenied
    students = Student.objects.filter(
        school_class__in=services.profile_classes(user), is_active=True
    ).select_related("school_class").order_by("school_class__name", "full_name")
    return render(request, "profiles/list.html", {"students": students})


CONSENT_TEXT = {
    Consent.Purpose.BEHAVIOR: ("Rozilik qayd etildi. Davom etayotgan darsda qarash yozuvi 10 soniya ichida boshlanadi.",
                               "ta dars yozuvi"),
    Consent.Purpose.WELLBEING: ("Rozilik qayd etildi. Endi oʻquvchi soʻrovnomada qatnasha oladi.",
                                "ta soʻrovnoma javobi"),
}


def _purpose(request) -> str:
    p = request.POST.get("purpose") or Consent.Purpose.BEHAVIOR
    if p not in CONSENT_TEXT:
        raise PermissionDenied
    return p


def _consent_form(purpose, data=None):
    return ConsentForm(data, auto_id=f"id_{purpose}_%s")


def _render(request, st, forms=None, status=200):
    forms = forms or {}
    user = request.user
    p = services.student_profile(st)
    trends = services.can_view_trends(user, st)
    consent_forms = {pp: forms.get(pp) or _consent_form(pp) for pp in CONSENT_TEXT} if user.is_admin else {}
    return render(request, "profiles/detail.html", {
        "st": st,
        "p": p,
        "trends": trends,
        "lessons": p.lessons[:MAX_LESSONS],
        "weeks": p.weeks[:MAX_WEEKS] if trends else [],
        "consent": services.active_consent(st, Consent.Purpose.BEHAVIOR),
        "consent_form": consent_forms.get(Consent.Purpose.BEHAVIOR),
        "wb_consent": services.active_consent(st, Consent.Purpose.WELLBEING),
        "wb_consent_form": consent_forms.get(Consent.Purpose.WELLBEING),
        "wb": services.student_wellbeing(user, st),
        "note_form": (forms.get("note") or PsychNoteForm()) if services.can_manage_wellbeing(user) else None,
    }, status=status)


@login_required
def student_profile(request, pk):
    st = get_object_or_404(Student.objects.select_related("school_class"), pk=pk)
    if not services.can_view_profile(request.user, st):
        raise PermissionDenied
    services.audit(request.user, "profile_view", st)
    return _render(request, st)


@admin_required
@require_POST
def consent_give(request, pk):
    st = get_object_or_404(Student.objects.select_related("school_class"), pk=pk)
    purpose = _purpose(request)
    form = _consent_form(purpose, request.POST)
    if not form.is_valid():
        return _render(request, st, {purpose: form}, status=400)
    try:
        services.give_consent(st, request.user, purpose, **form.cleaned_data)
    except services.SessionError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, CONSENT_TEXT[purpose][0])
    return redirect("student_profile", pk=pk)


@admin_required
@require_POST
def consent_withdraw(request, pk):
    st = get_object_or_404(Student, pk=pk)
    purpose = _purpose(request)
    try:
        n = services.withdraw_consent(st, request.user, purpose)
    except services.SessionError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"Rozilik qaytarildi, {n} {CONSENT_TEXT[purpose][1]} oʻchirildi.")
    return redirect("student_profile", pk=pk)


@login_required
@require_POST
def psych_note_add(request, pk):
    st = get_object_or_404(Student.objects.select_related("school_class"), pk=pk)
    if not services.can_manage_wellbeing(request.user):
        raise PermissionDenied
    form = PsychNoteForm(request.POST)
    if not form.is_valid():
        return _render(request, st, {"note": form}, status=400)
    services.add_psych_note(st, request.user, **form.cleaned_data)
    messages.success(request, "Xulosa saqlandi.")
    return redirect(reverse("student_profile", args=[pk]) + "#ruhiy-holat")


@login_required
def lesson_attention(request, pk):
    """F-20: darsdagi har bir oʻquvchining qarash yoʻnalishi. Psixolog va shu sinf rahbari; har koʻrish auditda."""
    s = get_object_or_404(Session.objects.select_related("school_class", "room", "teacher"), pk=pk)
    if not services.can_view_attention(request.user, s):
        raise PermissionDenied
    if s.camera_results_hidden:
        raise PermissionDenied  # pilot: mustaqil yoʻqlama tugaguncha kamera natijasi koʻrsatilmaydi
    services.audit(request.user, "attention_view", s, session=s)
    return render(request, "sessions/attention.html", {
        "s": s,
        "att": services.session_attention(s),
        "focus": request.GET.get("oquvchi", ""),
        "states": [(k, v) for k, v in services.STATE_LABELS.items()],
    })
