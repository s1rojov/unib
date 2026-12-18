"""Ruhiy holat (3-bosqich): signal qoidalari — sof mantiq, bazaga bogʻliq emas.

Tamoyillar:
- Ruhiy holat yuz ifodasidan aniqlanmaydi. Kamera faqat qatnashish va bosh yoʻnalishini beradi.
- Signal — tashxis emas, psixologga «eʼtibor bering» degan belgi. Xulosani faqat psixolog chiqaradi.
- Oʻquvchi boshqalar bilan emas, oʻzining odatiy darajasi bilan solishtiriladi.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

# Soʻrovnoma savollari: (maydon, savol, 1 — yomon tomoni, 5 — yaxshi tomoni). Hammasida 5 — yaxshi.
QUESTIONS = [
    ("mood", "Oxirgi bir haftada kayfiyatingiz qanday boʻldi?", "Juda yomon", "Juda yaxshi"),
    ("sleep", "Kechasi yaxshi uxlayapsizmi?", "Umuman yoʻq", "Ha, doim"),
    ("safety", "Maktabda oʻzingizni xavfsiz his qilasizmi?", "Umuman yoʻq", "Ha, doim"),
    ("friends", "Sinfdoshlaringiz bilan munosabatingiz qanday?", "Juda yomon", "Juda yaxshi"),
    ("workload", "Darslar va uy vazifalari sizga qanchalik ogʻir?", "Juda ogʻir", "Bemalol"),
]
ANSWER_FIELDS = [q[0] for q in QUESTIONS]

# Chegaralar (pilotda psixolog bilan kalibrlanadi)
SURVEY_LOW_SCORE = 2.5  # 5 ballik shkalada oʻrtacha shundan past — signal
SURVEY_LOW_ITEM = 1  # biror savolga eng past javob («xavfsiz emas», «umuman uxlamayman») — signal
SURVEY_DROP = 1.0  # oʻzining oldingi oʻrtachasidan shuncha pasaysa — signal
ATTENDANCE_DROP = 0.25  # qatnashish ulushi odatdagidan shuncha past
FRONTAL_DROP = 0.20  # «doskaga qaragan» ulushi odatdagidan shuncha past
FRONTAL_MIN_SECONDS = 20 * 60  # har bir davrda kamida shuncha kuzatilgan boʻlsa solishtiriladi
ABSENT_STREAK = 3  # ketma-ket shuncha tasdiqlangan darsda yoʻq
RECENT_WEEKS = 2  # «hozirgi» davr
BASELINE_WEEKS = 6  # «odatiy» davr (hozirgidan oldingi)
MIN_BASELINE_WEEKS = 2
MIN_BASELINE_LESSONS = 6
STALE_DAYS = 21  # oxirgi darsli hafta bundan eski boʻlsa (taʼtil) solishtirilmaydi


class Level:
    """Signal darajasi: yuqorisi birinchi koʻrsatiladi."""

    URGENT = 3  # oʻquvchi psixolog bilan gaplashmoqchi
    HIGH = 2
    MEDIUM = 1


LEVEL_LABELS = {Level.URGENT: "Shoshilinch", Level.HIGH: "Muhim", Level.MEDIUM: "Eʼtibor bering"}


@dataclass(frozen=True)
class Signal:
    kind: str  # attendance, frontal, absent_streak, survey_low, survey_item, survey_drop, wants_talk
    level: int
    text: str
    since: date  # signalga asos boʻlgan eng soʻnggi maʼlumot sanasi
    private: bool = False  # True — faqat psixolog koʻradi (soʻrovnoma javoblaridan)

    @property
    def level_label(self) -> str:
        return LEVEL_LABELS[self.level]


@dataclass
class WeekStat:
    """Bitta hafta (yangisi birinchi keladi): faqat tasdiqlangan darslar."""

    start: date
    lessons: int
    present: int
    frontal_seconds: float = 0.0
    tracked_seconds: float = 0.0


@dataclass
class SurveyAnswer:
    submitted: date
    answers: dict[str, int]
    wants_talk: bool = False

    @property
    def score(self) -> float:
        vals = [self.answers[f] for f in ANSWER_FIELDS if self.answers.get(f)]
        return sum(vals) / len(vals) if vals else 0.0


def _pct(x: float) -> str:
    return f"{round(x * 100)}%"


def deviation_signals(weeks: list[WeekStat], recent_statuses: list[bool], today: date) -> list[Signal]:
    """Qatnashish va bosh yoʻnalishi oʻquvchining oʻz odatiy darajasidan ogʻganmi.

    weeks — yangisi birinchi; recent_statuses — oxirgi tasdiqlangan darslar, yangisi birinchi (True — keldi).
    """
    out: list[Signal] = []
    streak = 0
    for came in recent_statuses:
        if came:
            break
        streak += 1
    if streak >= ABSENT_STREAK and weeks:
        out.append(Signal("absent_streak", Level.HIGH,
                          f"Ketma-ket {streak} ta darsda yoʻq", weeks[0].start + timedelta(days=6)))

    weeks = [w for w in weeks if w.lessons > 0]
    if not weeks or (today - weeks[0].start).days > STALE_DAYS:
        return out
    recent, base = weeks[:RECENT_WEEKS], weeks[RECENT_WEEKS:RECENT_WEEKS + BASELINE_WEEKS]
    base_lessons = sum(w.lessons for w in base)
    if len(base) < MIN_BASELINE_WEEKS or base_lessons < MIN_BASELINE_LESSONS:
        return out  # odatiy daraja hali maʼlum emas
    since = weeks[0].start + timedelta(days=6)
    r_ratio = sum(w.present for w in recent) / sum(w.lessons for w in recent)
    b_ratio = sum(w.present for w in base) / base_lessons
    if b_ratio - r_ratio >= ATTENDANCE_DROP:
        out.append(Signal("attendance", Level.HIGH if b_ratio - r_ratio >= 2 * ATTENDANCE_DROP else Level.MEDIUM,
                          f"Qatnashish odatdagidan past: oxirgi {len(recent)} haftada {_pct(r_ratio)}, "
                          f"odatda {_pct(b_ratio)}", since))
    r_tr, b_tr = sum(w.tracked_seconds for w in recent), sum(w.tracked_seconds for w in base)
    if r_tr >= FRONTAL_MIN_SECONDS and b_tr >= FRONTAL_MIN_SECONDS:
        r_f = sum(w.frontal_seconds for w in recent) / r_tr
        b_f = sum(w.frontal_seconds for w in base) / b_tr
        if b_f - r_f >= FRONTAL_DROP:
            out.append(Signal("frontal", Level.MEDIUM,
                              f"Darsda doskaga qaragan vaqt odatdagidan kam: {_pct(r_f)}, odatda {_pct(b_f)}. "
                              f"Bu bosh yoʻnalishi, diqqatning oʻzi emas", since))
    return out


def survey_signals(responses: list[SurveyAnswer]) -> list[Signal]:
    """Soʻrovnoma javoblari (yangisi birinchi). Bu signallarni faqat psixolog koʻradi."""
    if not responses:
        return []
    last, prev = responses[0], responses[1:]
    out: list[Signal] = []
    if last.wants_talk:
        out.append(Signal("wants_talk", Level.URGENT, "Oʻquvchi psixolog bilan gaplashmoqchi", last.submitted, True))
    score = last.score
    if score < SURVEY_LOW_SCORE:
        out.append(Signal("survey_low", Level.HIGH,
                          f"Soʻrovnomada oʻrtacha ball past: {score:.1f} / 5", last.submitted, True))
    lows = [q for f, q, _, _ in QUESTIONS if last.answers.get(f) == SURVEY_LOW_ITEM]
    if lows:
        out.append(Signal("survey_item", Level.HIGH,
                          "Eng past javob: " + "; ".join(lows), last.submitted, True))
    if prev:
        before = sum(r.score for r in prev) / len(prev)
        if before - score >= SURVEY_DROP:
            out.append(Signal("survey_drop", Level.MEDIUM,
                              f"Soʻrovnoma balli oʻzining odatiy darajasidan pasaydi: {score:.1f}, odatda {before:.1f}",
                              last.submitted, True))
    return out


def sort_signals(signals: list[Signal]) -> list[Signal]:
    return sorted(signals, key=lambda s: (-s.level, -s.since.toordinal()))
