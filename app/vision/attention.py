"""Dars davomida har bir oʻquvchining xatti-harakati: qayoqqa qaragani (F-20). Sof mantiq — testlanadi.

Har bir kadrda kuzatilayotgan oʻquvchiga bitta holat beriladi:

    F — doska (kamera) tomonga qaragan;
    A — yon tomonga qaragan (bosh burilgan);
    D — pastga qaragan (daftarga yozayotgan yoki telefonga qarayotgan boʻlishi mumkin);
    H — joyida, lekin yuzi koʻrinmadi (boshini partaga qoʻygan, orqaga oʻgirilgan yoki kimdir toʻsgan).

Kadrlar soni emas, vaqt yigʻiladi: tezlik oʻzgarsa ham natija buzilmaydi. Ikki kuzatuv orasi
`max_gap` dan uzun boʻlsa (oʻquvchi kuzatilmagan yoki kamera uzilgan), bu vaqt hisoblanmaydi.

Bu fakt, baho emas: holatlar boshning taxminiy yoʻnalishidan olinadi va diqqatning oʻzini oʻlchamaydi.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import numpy as np

FRONTAL, AWAY, DOWN, HIDDEN = "F", "A", "D", "H"
STATES = (FRONTAL, AWAY, DOWN, HIDDEN)
EMPTY = "."  # vaqt chizigʻida: shu oraliqda kuzatilmagan
SLOT_SECONDS = 10  # vaqt chizigʻining bitta katagi
MIN_SLOT_SECONDS = 1.0  # katakda bundan kam kuzatilgan boʻlsa, katak boʻsh qoladi
MAX_SLOTS = 24 * 3600 // SLOT_SECONDS


@dataclass
class AttentionDelta:
    """Oxirgi yozuvdan beri yigʻilgan oʻlchov (bitta oʻquvchi)."""

    seconds: dict[str, float] = field(default_factory=lambda: dict.fromkeys(STATES, 0.0))
    longest_off: float = 0.0  # darsdagi eng uzun uzluksiz «doskaga qaramagan» vaqt (shu paytgacha)
    slots: dict[int, str] = field(default_factory=dict)  # katak raqami -> holat belgisi

    @property
    def observed(self) -> float:
        """Yuzi koʻringan vaqt (F + A + D)."""
        return self.seconds[FRONTAL] + self.seconds[AWAY] + self.seconds[DOWN]


class AttentionAccumulator:
    def __init__(self, origin: float, max_gap_seconds: float = 1.0, slot_seconds: int = SLOT_SECONDS):
        self.origin = origin  # sessiya boshlangan vaqt (timestamp): vaqt chizigʻi shundan sanaladi
        self.max_gap = max_gap_seconds
        self.slot_seconds = slot_seconds
        self._last: dict[int, float] = {}
        self._pending: dict[int, AttentionDelta] = {}
        self._run: dict[int, float] = {}  # joriy uzluksiz «qaramagan» davr
        self._longest: dict[int, float] = {}
        self._slots: dict[int, dict[int, dict[str, float]]] = {}  # oʻquvchi -> katak -> holat -> s

    def observe(self, student_id: int, state: str, t: float):
        prev = self._last.get(student_id)
        self._last[student_id] = t
        if prev is None or not 0.0 < t - prev <= self.max_gap:
            self._run[student_id] = 0.0  # uzilish: uzluksiz davr yangidan boshlanadi
            return
        dt = t - prev
        d = self._pending.setdefault(student_id, AttentionDelta())
        d.seconds[state] += dt
        if state == FRONTAL:
            self._run[student_id] = 0.0
        else:
            run = self._run.get(student_id, 0.0) + dt
            self._run[student_id] = run
            if run > self._longest.get(student_id, 0.0):
                self._longest[student_id] = run
        slot = int((t - self.origin) // self.slot_seconds)
        if 0 <= slot < MAX_SLOTS:
            cell = self._slots.setdefault(student_id, {}).setdefault(slot, dict.fromkeys(STATES, 0.0))
            cell[state] += dt

    def retain(self, allowed: set[int]):
        """Roziligi yoʻq (yoki endi kuzatilmaydigan) oʻquvchilarning xotiradagi oʻlchovini darhol tashlaydi."""
        for store in (self._last, self._pending, self._run, self._longest, self._slots):
            for k in [k for k in store if k not in allowed]:
                del store[k]

    def flush(self, now: float | None = None) -> dict[int, AttentionDelta]:
        """Yangi oʻlchovni qaytaradi. Tugagan kataklar xotiradan chiqadi; joriy katak keyingi safar
        yangilangan holda qayta beriladi (bazada ustiga yoziladi)."""
        out: dict[int, AttentionDelta] = {}
        for sid in set(self._pending) | set(self._slots):
            d = self._pending.get(sid) or AttentionDelta()
            d.longest_off = self._longest.get(sid, 0.0)
            cells = self._slots.get(sid, {})
            d.slots = {i: slot_char(c) for i, c in cells.items()}
            if any(d.seconds.values()) or d.slots:
                out[sid] = d
            if now is not None:
                current = int((now - self.origin) // self.slot_seconds)
                for i in [i for i in cells if i < current]:
                    del cells[i]
        self._pending = {}
        return out


def slot_char(cell: dict[str, float]) -> str:
    """Katakdagi eng koʻp vaqt olgan holat."""
    total = sum(cell.values())
    if total < MIN_SLOT_SECONDS:
        return EMPTY
    return max(STATES, key=lambda s: cell.get(s, 0.0))


def merge_timeline(old: str, slots: dict[int, str]) -> str:
    """Bazadagi vaqt chizigʻiga yangi kataklarni qoʻyadi (boʻsh belgi eskisini oʻchirmaydi)."""
    if not slots:
        return old
    size = max(len(old), max(slots) + 1)
    chars = list(old.ljust(size, EMPTY))
    for i, c in slots.items():
        if 0 <= i < MAX_SLOTS and c != EMPTY:
            chars[i] = c
    return "".join(chars).rstrip(EMPTY)


class PitchBaseline:
    """Har bir oʻquvchining «toʻgʻri qaragan»dagi odatiy egilish nisbati.

    Kamera doska tepasida baland tursa, hamma biroz «pastga qaragan» koʻrinadi, oldingi va orqa
    qatorlarda esa bu turlicha. Shuning uchun mutlaq chegara emas, oʻquvchining oʻz odatiy qiymati
    olinadi. Pastki persentil ishlatiladi: dars koʻp qismida yozayotgan oʻquvchida ham asos
    «pastga» siljimaydi (u vaqtning kamida ~35% ida boshini koʻtarsa). Namuna kam boʻlsa — sinfniki.
    """

    def __init__(self, default: float = 0.5, student_window: int = 600, class_window: int = 3000,
                 min_samples: int = 30, percentile: float = 35.0, max_shift: float = 0.12, refresh_every: int = 25):
        self.default = default
        self.min_samples = min_samples
        self.percentile = percentile
        self.max_shift = max_shift
        self.refresh_every = refresh_every
        self._student_window = student_window
        self._student: dict[int, deque] = {}
        self._class: deque = deque(maxlen=class_window)
        self._cache: dict[int, tuple[int, float]] = {}
        self._class_cache: tuple[int, float] = (-1, default)
        self._added = 0

    def add(self, student_id: int, ratio: float):
        self._student.setdefault(student_id, deque(maxlen=self._student_window)).append(ratio)
        self._class.append(ratio)
        self._added += 1

    def _class_value(self) -> float:
        if len(self._class) < self.min_samples:
            return self.default
        at, value = self._class_cache
        if at < 0 or self._added - at >= self.refresh_every:
            value = float(np.percentile(self._class, self.percentile))
            self._class_cache = (self._added, value)
        return value

    def baseline(self, student_id: int) -> float:
        cls = self._class_value()
        own = self._student.get(student_id)
        if not own or len(own) < self.min_samples:
            return cls
        n = len(own)
        cached = self._cache.get(student_id)
        if cached is None or n - cached[0] >= self.refresh_every or n < cached[0]:
            cached = (n, float(np.percentile(own, self.percentile)))
            self._cache[student_id] = cached
        return min(max(cached[1], cls - self.max_shift), cls + self.max_shift)

    def retain(self, allowed: set[int]):
        self._student = {k: v for k, v in self._student.items() if k in allowed}
        self._cache = {k: v for k, v in self._cache.items() if k in allowed}


def classify(yaw_deg: float, pitch_ratio: float, baseline: float, max_yaw_deg: float, down_delta: float) -> str:
    """Yuzi koʻringan oʻquvchining holati. Bosh burilgan boʻlsa — «yon tomonga» (egilishdan ustun)."""
    if yaw_deg > max_yaw_deg:
        return AWAY
    if pitch_ratio - baseline > down_delta:
        return DOWN
    return FRONTAL
