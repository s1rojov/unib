from django import forms
from django.contrib.auth.password_validation import validate_password
from django.utils import timezone

from .models import (
    Camera,
    Consent,
    PsychologistNote,
    RecognitionSettings,
    Room,
    SchoolClass,
    Student,
    TeacherAssignment,
    User,
)


class StartSessionForm(forms.Form):
    assignment = forms.ModelChoiceField(queryset=TeacherAssignment.objects.none(), label="Sinf va xona")
    pilot_blind = forms.BooleanField(
        required=False,
        label="Pilot: avval mustaqil yoʻqlama",
        help_text="Kamera natijasi siz qoʻlda yoʻqlama qilib boʻlguncha koʻrsatilmaydi",
    )

    def __init__(self, *args, teacher=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignment"].queryset = TeacherAssignment.objects.filter(teacher=teacher).select_related(
            "school_class", "room"
        )
        self.fields["assignment"].label_from_instance = lambda a: f"{a.school_class} — {a.room}"
        self.fields["assignment"].empty_label = "Sinf va xonani tanlang"
        qs = self.fields["assignment"].queryset
        if len(qs) == 1:  # yagona biriktiruv — darhol tanlangan
            self.fields["assignment"].initial = qs[0].pk


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleImageField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput(attrs={"accept": "image/jpeg,image/png"}))
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single = super().clean
        if isinstance(data, (list, tuple)):
            return [single(d, initial) for d in data]
        return [single(data, initial)]


class SampleUploadForm(forms.Form):
    images = MultipleImageField(label="Yuz rasmlari (3–5 ta, turli burchakdan)")


class ObservationUploadForm(forms.Form):
    file = forms.FileField(label="Toʻldirilgan shablon (CSV)")


# ---------------------------------------------------------------------------
# Boshqaruv (administrator) formalari
# ---------------------------------------------------------------------------

class RoomForm(forms.ModelForm):
    class Meta:
        model = Room
        fields = ("name",)


CAMERA_BRANDS = (
    ("hikvision", "Hikvision / HiWatch"),
    ("dahua", "Dahua / Imou"),
    ("custom", "Boshqa (yoʻlni qoʻlda yozish)"),
)


def build_rtsp_url(*, brand, ip, port=None, login="", password="", channel=1, substream=False, path="") -> str:
    """Kamera rekvizitlaridan RTSP ulanish manzilini yig'adi (static/js/camera-url.js bilan bir xil qoida)."""
    from urllib.parse import quote

    auth = ""
    if login:
        auth = quote(login, safe="") + (":" + quote(password, safe="") if password else "") + "@"
    host = ip.strip() + (f":{port}" if port else "")
    channel = channel or 1
    if brand == "hikvision":
        tail = f"/Streaming/Channels/{channel}0{2 if substream else 1}"
    elif brand == "dahua":
        tail = f"/cam/realmonitor?channel={channel}&subtype={1 if substream else 0}"
    else:
        tail = path.strip()
        if tail and not tail.startswith("/"):
            tail = "/" + tail
    return f"rtsp://{auth}{host}{tail}"


class CameraForm(forms.ModelForm):
    # --- Manzil yig'uvchi: rekvizitlar alohida kiritiladi, URL avtomatik tuziladi ---
    cam_brand = forms.ChoiceField(label="Kamera turi", choices=CAMERA_BRANDS, required=False, initial="hikvision")
    cam_ip = forms.CharField(label="IP manzil", required=False, max_length=255,
                             widget=forms.TextInput(attrs={"placeholder": "masalan: 87.192.248.228"}))
    cam_port = forms.IntegerField(label="Port", required=False, min_value=1, max_value=65535, initial=554,
                                  widget=forms.NumberInput(attrs={"placeholder": "554"}))
    cam_login = forms.CharField(label="Login", required=False, max_length=100,
                                widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "admin"}))
    cam_password = forms.CharField(label="Parol", required=False, max_length=200, strip=False,
                                   widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    cam_channel = forms.IntegerField(label="Kanal raqami", required=False, min_value=1, max_value=256, initial=1)
    cam_stream = forms.ChoiceField(label="Oqim", required=False, initial="main", choices=(
        ("main", "Asosiy (yuqori sifat)"), ("sub", "Qoʻshimcha (yengil)")))
    cam_path = forms.CharField(label="Yoʻl", required=False, max_length=255,
                               widget=forms.TextInput(attrs={"placeholder": "/stream1"}))

    rtsp_url = forms.CharField(
        label="Tayyor ulanish URL",
        required=False,
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "rtsp://login:parol@192.168.1.10:554/stream  yoki  0"}),
        help_text="Yuqoridagi maydonlardan avtomatik tuziladi; xohlasangiz qoʻlda ham yozish mumkin. Kompyuter kamerasi "
        "uchun 0 (ikkinchi kamera — 1). Manzil shifrlangan holda saqlanadi va qayta koʻrsatilmaydi; "
        "oʻzgartirmaslik uchun boʻsh qoldiring.",
    )

    BUILDER_FIELDS = ("cam_brand", "cam_ip", "cam_port", "cam_login", "cam_password", "cam_channel", "cam_stream",
                      "cam_path")

    class Meta:
        model = Camera
        fields = ("room", "name", "rtsp_url", "is_active")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["room"].empty_label = "Xonani tanlang"

    def builder_fields(self):
        return [self[f] for f in self.BUILDER_FIELDS]

    def head_fields(self):
        return [self["room"], self["name"]]

    def tail_fields(self):
        return [self["is_active"]]

    def clean(self):
        data = super().clean()
        ip = (data.get("cam_ip") or "").strip()
        if not data.get("rtsp_url") and ip:
            # JS ishlamagan holat: URL'ni serverda yig'amiz
            data["rtsp_url"] = build_rtsp_url(
                brand=data.get("cam_brand") or "custom", ip=ip, port=data.get("cam_port"),
                login=data.get("cam_login") or "", password=data.get("cam_password") or "",
                channel=data.get("cam_channel") or 1, substream=data.get("cam_stream") == "sub",
                path=data.get("cam_path") or "",
            )
        if not data.get("rtsp_url") and not (self.instance and self.instance.rtsp_url_encrypted):
            self.add_error("rtsp_url", "IP manzilni kiriting yoki tayyor URL yozing")
        return data

    def clean_rtsp_url(self):
        v = self.cleaned_data.get("rtsp_url", "").strip()
        if v and not (v.lower().startswith(("rtsp://", "rtsps://")) or v.isdigit()):
            raise forms.ValidationError("Manzil rtsp:// bilan boshlanishi yoki kamera raqami (0, 1…) boʻlishi kerak")
        return v

    def save(self, commit=True):
        obj = super().save(commit=False)
        if self.cleaned_data.get("rtsp_url"):
            obj.rtsp_url = self.cleaned_data["rtsp_url"]
        if commit:
            obj.save()
        return obj


class SchoolClassForm(forms.ModelForm):
    class Meta:
        model = SchoolClass
        fields = ("name", "academic_year", "homeroom_teacher")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        fld = self.fields["homeroom_teacher"]
        fld.queryset = User.objects.filter(role=User.Role.TEACHER, is_active=True)
        fld.label_from_instance = lambda u: u.display_name
        fld.empty_label = "Biriktirilmagan"


class ConsentForm(forms.ModelForm):
    class Meta:
        model = Consent
        fields = ("given_by", "relation", "document_type", "document_ref", "given_on")
        widgets = {"given_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def clean_given_on(self):
        v = self.cleaned_data["given_on"]
        if v > timezone.localdate():
            raise forms.ValidationError("Rozilik sanasi kelajakda boʻlishi mumkin emas")
        return v


class StudentForm(forms.ModelForm):
    class Meta:
        model = Student
        fields = ("last_name", "first_name", "middle_name", "school_class", "student_code", "is_active")
        widgets = {
            "last_name": forms.TextInput(attrs={"autofocus": True, "placeholder": "masalan: Aliyev"}),
            "first_name": forms.TextInput(attrs={"placeholder": "masalan: Vali"}),
            "middle_name": forms.TextInput(attrs={"placeholder": "ixtiyoriy"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["school_class"].empty_label = "Sinfni tanlang"
        self.fields["student_code"].required = False


class StudentImportForm(forms.Form):
    school_class = forms.ModelChoiceField(queryset=SchoolClass.objects.all(), label="Sinf")
    file = forms.FileField(
        label="Excel yoki CSV fayl",
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx,.csv"}),
        help_text="Har qatorda: Familiya;Ism;Otasining ismi (oxirgisi ixtiyoriy) yoki bitta katakda «Familiya Ism»",
    )


class UserCreateForm(forms.ModelForm):
    password1 = forms.CharField(label="Parol", widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))
    password2 = forms.CharField(label="Parolni takrorlang", widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}))

    class Meta:
        model = User
        fields = ("username", "first_name", "last_name", "role")

    def clean(self):
        data = super().clean()
        p1, p2 = data.get("password1"), data.get("password2")
        if p1 and p1 != p2:
            self.add_error("password2", "Parollar mos emas")
        elif p1:
            try:
                validate_password(p1, self.instance)
            except forms.ValidationError as e:
                self.add_error("password1", e)
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password1"])
        if commit:
            user.save()
        return user


class UserEditForm(forms.ModelForm):
    new_password = forms.CharField(
        label="Yangi parol", required=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text="Oʻzgartirmaslik uchun boʻsh qoldiring",
    )

    class Meta:
        model = User
        fields = ("username", "first_name", "last_name", "role", "is_active")

    def __init__(self, *args, current_user=None, **kwargs):
        self.current_user = current_user
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        if self.current_user and self.instance.pk == self.current_user.pk:
            if data.get("role") != User.Role.ADMIN or not data.get("is_active"):
                raise forms.ValidationError("Oʻzingizni administrator rolidan chiqara yoki bloklay olmaysiz")
        pw = data.get("new_password")
        if pw:
            try:
                validate_password(pw, self.instance)
            except forms.ValidationError as e:
                self.add_error("new_password", e)
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        if self.cleaned_data.get("new_password"):
            user.set_password(self.cleaned_data["new_password"])
        if commit:
            user.save()
        return user


class AssignmentForm(forms.ModelForm):
    class Meta:
        model = TeacherAssignment
        fields = ("teacher", "school_class", "room")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["teacher"].queryset = User.objects.filter(role=User.Role.TEACHER, is_active=True)
        self.fields["teacher"].label_from_instance = lambda u: u.display_name
        self.fields["teacher"].empty_label = "Oʻqituvchini tanlang"
        self.fields["school_class"].empty_label = "Sinfni tanlang"
        self.fields["room"].empty_label = "Xonani tanlang"


class RecognitionSettingsForm(forms.ModelForm):
    class Meta:
        model = RecognitionSettings
        exclude = ()

    GROUPS = (
        ("Moslikni tasdiqlash qoidasi",
         ("sim_threshold", "margin_delta", "confirm_frames", "confirm_window_seconds", "uncertain_threshold")),
        ("Kadrdagi yuz sifati", ("det_score_threshold", "min_face_px", "min_blur_var", "max_yaw_deg")),
        ("Sinfdagi odam soni", ("headcount_score_threshold", "headcount_hold_seconds")),
        ("Qarash yoʻnalishi (xatti-harakat)", ("frontal_max_yaw_deg", "head_down_delta")),
        ("Andoza yaratish", ("enroll_min_samples", "enroll_max_samples", "enroll_min_face_px",
                             "enroll_min_blur_var", "enroll_max_yaw_deg")),
        ("Ishlash", ("max_fps", "detect_max_width", "visibility_gap_seconds", "session_max_minutes",
                     "reconnect_max_seconds")),
    )

    def groups(self):
        return [(title, [self[f] for f in fields]) for title, fields in self.GROUPS]


# ---------------------------------------------------------------------------
# Ruhiy holat (3-bosqich)
# ---------------------------------------------------------------------------
class PsychNoteForm(forms.Form):
    level = forms.ChoiceField(label="Holat", choices=PsychologistNote.Level.choices)
    text = forms.CharField(label="Xulosa", widget=forms.Textarea(attrs={"rows": 4}), max_length=5000,
                           help_text="Faqat psixologlar koʻradi, shifrlangan holda saqlanadi")
    next_review = forms.DateField(label="Keyingi koʻrik", required=False,
                                  widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))

    def clean_next_review(self):
        v = self.cleaned_data["next_review"]
        if v and v < timezone.localdate():
            raise forms.ValidationError("Koʻrik sanasi oʻtmishda boʻlishi mumkin emas")
        return v


class SurveyCreateForm(forms.Form):
    school_class = forms.ModelChoiceField(label="Sinf", queryset=SchoolClass.objects.all(), empty_label="Sinfni tanlang")
    days = forms.IntegerField(label="Ochiq turadi (kun)", min_value=1, max_value=14, initial=3)


SCALE = [(str(i), str(i)) for i in range(1, 6)]


class SurveyAnswerForm(forms.Form):
    """Oʻquvchi toʻldiradi. Savollar core.wellbeing.QUESTIONS dan."""

    wants_talk = forms.BooleanField(label="Maktab psixologi bilan gaplashmoqchiman", required=False)
    comment = forms.CharField(label="Yana nima demoqchisiz? (ixtiyoriy)", required=False, max_length=2000,
                              widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, **kwargs):
        from .wellbeing import QUESTIONS

        super().__init__(*args, **kwargs)
        self.questions = []
        for name, text, low, high in QUESTIONS:
            self.fields[name] = forms.TypedChoiceField(label=text, choices=SCALE, coerce=int,
                                                       widget=forms.RadioSelect, error_messages={"required": "Javob bering"})
            self.questions.append((self[name], low, high))
        self.order_fields([q[0] for q in QUESTIONS] + ["wants_talk", "comment"])
