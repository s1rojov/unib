"""O'quvchilar ro'yxatini fayldan o'qish: Excel (.xlsx) yoki CSV. Fayl faqat xotirada ishlanadi."""
from __future__ import annotations

import csv
import io
import zipfile

from .models import Student

MAX_ROWS = 2000
HEADER_PREFIXES = ("familiya", "f.i.sh", "fish", "№", "#")


class ImportFileError(Exception):
    """Foydalanuvchiga ko'rsatiladigan xabar."""


def read_student_names(f) -> list[tuple[str, str, str]]:
    """Fayldan (familiya, ism, otasining ismi) ro'yxatini qaytaradi; bazaga yozmaydi."""
    data = f.read()
    if not data.strip():
        raise ImportFileError("Fayl boʻsh")
    if data[:4] == b"PK\x03\x04":  # .xlsx — aslida zip arxiv; kengaytmaga emas, tarkibga qaraladi
        rows = _xlsx_rows(data)
    elif data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ImportFileError("Eski Excel formati (.xls). Faylni .xlsx qilib saqlab, qayta yuklang")
    else:
        rows = _csv_rows(data)
    names = []
    for i, row in enumerate(rows):
        if i >= MAX_ROWS:
            raise ImportFileError(f"Faylda {MAX_ROWS} tadan koʻp qator bor")
        n = _parse_row(row)
        if n:
            names.append(n)
    if not names:
        raise ImportFileError("Faylda oʻquvchi topilmadi. Har qatorda: Familiya, Ism, Otasining ismi")
    return names


def _parse_row(row) -> tuple[str, str, str] | None:
    cells = [c for c in (" ".join(str(v).split()) for v in row if v is not None) if c]
    if not cells or cells[0].lower().startswith(HEADER_PREFIXES):
        return None
    if len(cells) > 1 and cells[0].rstrip(".").isdigit():
        cells = cells[1:]  # tartib raqami ustuni
    if len(cells) == 1:
        last, first, middle = Student.split_name(cells[0])
    else:
        last, first, middle = cells[0], cells[1], " ".join(cells[2:3])
    if not (last and first):
        return None
    return last[:80], first[:80], middle[:80]


def _xlsx_rows(data: bytes):
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            # Faqat birinchi varaq; ortiqcha ustunlar o'qilmaydi
            return list(wb.worksheets[0].iter_rows(max_col=6, max_row=MAX_ROWS + 1, values_only=True))
        finally:
            wb.close()
    except (zipfile.BadZipFile, KeyError, ValueError, IndexError, OSError, TypeError, SyntaxError) as e:
        raise ImportFileError("Excel fayl oʻqilmadi (buzilgan yoki .xlsx emas)") from e


def _csv_rows(data: bytes):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise ImportFileError(
            "Fayl kodirovkasi UTF-8 emas. Excel'da «CSV UTF-8» qilib saqlang yoki .xlsx faylni yuklang"
        ) from e
    if "\x00" in text:
        raise ImportFileError("Fayl turi notoʻgʻri. Excel (.xlsx) yoki CSV yuklang")
    sample = text[:2000]
    delim = max(";,\t", key=sample.count) if any(d in sample for d in ";,\t") else ";"
    try:
        # newline=None: \r, \n va \r\n — hammasi bitta qator oxiri deb qaraladi
        return list(csv.reader(io.StringIO(text, newline=None), delimiter=delim))
    except csv.Error as e:
        raise ImportFileError("CSV fayl oʻqilmadi. Excel (.xlsx) qilib yuklab koʻring") from e
