"""Ruhiy holat (3-bosqich): signallar roʻyxati, soʻrovnomalar, oʻquvchi soʻrovnomani toʻldirishi.

Psixolog — hammasini; sinf rahbari — oʻz sinfining ogʻish signallarini (qatnashish, bosh yoʻnalishi) koʻradi.
Oʻquvchi login qilmaydi: bir martalik kod bilan bitta javob yuboradi. Kod URL ga yozilmaydi (sessiyada turadi).
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .. import services
from .. import wellbeing as wb
from ..forms import SurveyAnswerForm, SurveyCreateForm
from ..models import WellbeingSurvey

SESSION_KEY = "survey_code"


def _psych_required(request):
    if not services.can_manage_wellbeing(request.user):
        raise PermissionDenied


@login_required
def wellbeing_index(request):
    user = request.user
    if user.is_admin or not user.has_profiles:
        raise PermissionDenied  # administrator shaxsiy trend va signallarni koʻrmaydi
    classes = services.profile_classes(user).order_by("-academic_year", "name")
    students = services.wellbeing_students(user).select_related("school_class")
    class_id = request.GET.get("sinf", "")
    if class_id.isdigit():
        students = students.filter(school_class_id=int(class_id))
    rows = services.signal_rows(user, students.order_by("full_name"))
    services.audit(user, "wellbeing_view", user, note=f"sinf={class_id or 'hammasi'} signallar={len(rows)}")
    ctx = {"rows": rows, "classes": classes, "class_id": class_id, "levels": wb.LEVEL_LABELS,
           "private": services.can_manage_wellbeing(user)}
    if ctx["private"]:
        ctx["surveys"] = (WellbeingSurvey.objects.select_related("school_class")
                          .annotate(n_inv=Count("invites", distinct=True), n_resp=Count("responses", distinct=True))
                          [:30])
        ctx["survey_form"] = SurveyCreateForm()
    return render(request, "wellbeing/index.html", ctx)


@login_required
@require_POST
def survey_create(request):
    _psych_required(request)
    form = SurveyCreateForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Sinf va muddatni tekshiring (1–14 kun).")
        return redirect("wellbeing_index")
    try:
        sv = services.create_survey(request.user, form.cleaned_data["school_class"], form.cleaned_data["days"])
    except services.SessionError as e:
        messages.error(request, str(e))
        return redirect("wellbeing_index")
    messages.success(request, "Soʻrovnoma ochildi. Kodlarni chop etib, har bir oʻquvchiga alohida bering.")
    return redirect("survey_detail", pk=sv.pk)


@login_required
def survey_detail(request, pk):
    _psych_required(request)
    sv = get_object_or_404(WellbeingSurvey.objects.select_related("school_class", "created_by"), pk=pk)
    invites = sv.invites.select_related("student").order_by("student__full_name")
    consented = services.wellbeing_consented_ids(sv.school_class_id)
    no_consent = (sv.school_class.students.filter(is_active=True).exclude(pk__in=consented)
                  .order_by("full_name"))
    services.audit(request.user, "survey_view", sv)
    return render(request, "wellbeing/survey.html", {
        "sv": sv,
        "invites": [(i, services.format_code(i.code)) for i in invites],
        "used": sum(1 for i in invites if i.used_at),
        "no_consent": no_consent,
        "entry_url": request.build_absolute_uri("/sorovnoma/"),
    })


@login_required
@require_POST
def survey_close(request, pk):
    _psych_required(request)
    sv = get_object_or_404(WellbeingSurvey, pk=pk)
    services.close_survey(sv, request.user)
    messages.success(request, "Soʻrovnoma yopildi. Ishlatilmagan kodlar endi yaroqsiz.")
    return redirect("survey_detail", pk=pk)


# ---------------------------------------------------------------------------
# Oʻquvchi tomoni (login talab qilinmaydi)
# ---------------------------------------------------------------------------
def survey_entry(request):
    error = ""
    if request.method == "POST":
        code = services.normalize_code(request.POST.get("code", ""))
        if services.survey_invite(code):
            request.session[SESSION_KEY] = code
            return redirect("survey_fill")
        error = "Kod notoʻgʻri yoki allaqachon ishlatilgan. Kodni psixologdan yoki sinf rahbaridan soʻrang."
    return render(request, "wellbeing/entry.html", {"error": error})


def survey_fill(request):
    code = request.session.get(SESSION_KEY, "")
    if not services.survey_invite(code):
        request.session.pop(SESSION_KEY, None)
        return redirect("survey_entry")
    form = SurveyAnswerForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            services.submit_survey(code, {f: d[f] for f in wb.ANSWER_FIELDS}, d["wants_talk"], d["comment"])
        except services.SessionError:
            request.session.pop(SESSION_KEY, None)
            return redirect("survey_entry")
        request.session.pop(SESSION_KEY, None)
        request.session["survey_talk"] = bool(d["wants_talk"])
        return redirect("survey_thanks")
    return render(request, "wellbeing/fill.html", {"form": form})


def survey_thanks(request):
    return render(request, "wellbeing/thanks.html", {"talk": request.session.pop("survey_talk", False)})
