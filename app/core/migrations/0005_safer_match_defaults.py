"""Tanish chegaralari: 0,363 / 0,30 / 3 begona odamlarni sinf o'quvchisiga adashtirdi (30.11.2026 sinovi).

Faqat hali o'zgartirilmagan (eski standart) qiymatlar almashtiriladi.
"""
from django.db import migrations

OLD = {"sim_threshold": 0.363, "uncertain_threshold": 0.30, "confirm_frames": 3}
NEW = {"sim_threshold": 0.50, "uncertain_threshold": 0.40, "confirm_frames": 5}


def forward(apps, schema_editor):
    M = apps.get_model("core", "RecognitionSettings")
    for f, old in OLD.items():
        M.objects.filter(**{f: old}).update(**{f: NEW[f]})


class Migration(migrations.Migration):
    dependencies = [("core", "0004_headcount")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
