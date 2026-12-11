"""Oʻquvchi profili (F-18): qatnashish tarixi va haftalik trend. Har bir koʻrish auditga yoziladi."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .. import services
from ..forms import ConsentForm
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


def _render(request, st, form=None, status=200):
    p = services.student_profile(st)
    trends = services.can_view_trends(request.user, st)
    return render(request, "profiles/detail.html", {
        "st": st,
        "p": p,
        "trends": trends,
        "lessons": p.lessons[:MAX_LESSONS],
        "weeks": p.weeks[:MAX_WEEKS] if trends else [],
        "consent": services.active_consent(st, Consent.Purpose.BEHAVIOR),
        "consent_form": (form or ConsentForm()) if request.user.is_admin else None,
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
    form = ConsentForm(request.POST)
    if not form.is_valid():
        return _render(request, st, form, status=400)
    try:
        services.give_behavior_consent(st, request.user, **form.cleaned_data)
    except services.SessionError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "Rozilik qayd etildi. Davom etayotgan darsda qarash yozuvi 10 soniya ichida boshlanadi.")
    return redirect("student_profile", pk=pk)


@admin_required
@require_POST
def consent_withdraw(request, pk):
    st = get_object_or_404(Student, pk=pk)
    try:
        n = services.withdraw_behavior_consent(st, request.user)
    except services.SessionError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"Rozilik qaytarildi, {n} ta dars yozuvi oʻchirildi.")
    return redirect("student_profile", pk=pk)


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
