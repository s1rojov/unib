"""Har bir oʻquvchi boʻyicha bosh yoʻnalishi vaqtini yigʻish (F-20). Sof mantiq — testlanadi.

Kadrlar soni emas, vaqt yigʻiladi: tezlik oʻzgarsa ham natija buzilmaydi. Ikki kuzatuv orasi
`max_gap_seconds` dan uzun boʻlsa (oʻquvchi koʻrinmagan yoki kamera uzilgan), bu vaqt hisoblanmaydi.
"""
from __future__ import annotations


class GazeAccumulator:
    def __init__(self, max_gap_seconds: float = 1.0):
        self.max_gap = max_gap_seconds
        self._last: dict[int, float] = {}
        self._sum: dict[int, list[float]] = {}

    def observe(self, student_id: int, frontal: bool, t: float):
        prev = self._last.get(student_id)
        self._last[student_id] = t
        if prev is None or not 0.0 < t - prev <= self.max_gap:
            return
        acc = self._sum.setdefault(student_id, [0.0, 0.0])
        acc[0] += t - prev
        if frontal:
            acc[1] += t - prev

    def retain(self, allowed: set[int]):
        """Roziligi yoʻq oʻquvchilarning xotiradagi oʻlchovini darhol tashlaydi."""
        self._last = {k: v for k, v in self._last.items() if k in allowed}
        self._sum = {k: v for k, v in self._sum.items() if k in allowed}

    def flush(self) -> dict[int, tuple[float, float]]:
        out = {k: (v[0], v[1]) for k, v in self._sum.items()}
        self._sum = {}
        return out
