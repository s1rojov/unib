"""Yuzlarni kadrlar orasida kuzatish va sinfdagi odam sonini hisoblash.

Sof mantiq: OpenCV va bazaga bog'liq emas — testlanadi. Yuz rasmi (andoza) talab qilmaydi:
faqat ramkalar joylashuvi ishlatiladi, shuning uchun o'quvchilar bazasi bo'sh bo'lsa ham ishlaydi.

Nega bitta kadrdagi yuzlar soni yetmaydi: o'quvchi boshini egsa yoki o'girilsa, yuz bir necha
soniya topilmaydi. Sinfda odamlar asosan joyida o'tiradi, shuning uchun yo'qolgan yuz shu joyda
`hold_seconds` davomida «bor» deb hisoblanadi. Yurib ketayotgan odam esa tez unutiladi
(`moving_hold_seconds`), aks holda u har qadamda qayta sanalar edi.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from statistics import median

Box = tuple[float, float, float, float]

MOTION_WINDOW_SECONDS = 2.0
MOVING_SIZES = 1.5  # shu oynada o'z yuzi kengligidan shuncha marta siljigan — «yurmoqda»


@dataclass
class Track:
    id: int
    box: Box
    first_seen: float
    last_seen: float
    hits: int = 1
    frontal: bool = False
    confirmed: bool = False
    moving: bool = False
    # Tanish natijasi (faqat andozalar bo'lsa to'ldiriladi)
    student_id: int | None = None
    verified_at: float = -1e18  # oxirgi ishonchli moslik
    analyzed_at: float = -1e18  # oxirgi marta andoza hisoblangan vaqt
    checks: int = 0  # sifatli kadrlarda necha marta solishtirildi
    votes: dict[int, int] = field(default_factory=dict)  # o'quvchi -> ishonchli mosliklar soni
    mark: tuple[str, str, bool] | None = None  # jonli ko'rish belgisi: (tur, yozuv, sifat)
    _path: deque = field(default_factory=deque, repr=False)

    @property
    def size(self) -> float:
        return max(1.0, (self.box[2] + self.box[3]) / 2.0)

    @property
    def center(self) -> tuple[float, float]:
        x, y, w, h = self.box
        return x + w / 2.0, y + h / 2.0

    def vote(self, student_id: int | None) -> float:
        """Sifatli kadr natijasini qo'shadi; shu o'quvchiga berilgan ovozlar ulushini qaytaradi.

        Haqiqiy o'quvchi kadrlarning ko'pchiligida o'ziga mos keladi; begona odam esa tasodifan
        ba'zi kadrlardagina chegaradan o'tadi — ulush past bo'lgani uchun davomatga qo'shilmaydi.
        """
        self.checks += 1
        if student_id is None:
            return 0.0
        self.votes[student_id] = self.votes.get(student_id, 0) + 1
        return self.votes[student_id] / self.checks

    def _move(self, box: Box, t: float):
        self.box = box
        self.last_seen = t
        self._path.append((t, *self.center))
        while self._path and t - self._path[0][0] > MOTION_WINDOW_SECONDS:
            self._path.popleft()
        _, x0, y0 = self._path[0]
        cx, cy = self.center
        self.moving = ((cx - x0) ** 2 + (cy - y0) ** 2) ** 0.5 > MOVING_SIZES * self.size


class FaceTracker:
    def __init__(self, hold_seconds: float = 20.0, moving_hold_seconds: float = 1.5,
                 confirm_hits: int = 4, confirm_seconds: float = 1.0, tentative_seconds: float = 1.5):
        self.hold = hold_seconds
        self.moving_hold = moving_hold_seconds
        self.confirm_hits = confirm_hits
        self.confirm_seconds = confirm_seconds
        self.tentative = tentative_seconds
        self.tracks: list[Track] = []
        self._next_id = 1

    def _ttl(self, tr: Track) -> float:
        if not tr.confirmed:
            return self.tentative
        return min(self.moving_hold, self.hold) if tr.moving else self.hold

    def update(self, boxes: list[Box], t: float) -> list[Track]:
        """Kadrdagi ramkalarni kuzatuvlarga bog'laydi. Natija `boxes` tartibida."""
        self.tracks = [tr for tr in self.tracks if t - tr.last_seen <= self._ttl(tr)]
        pairs = []
        for i, b in enumerate(boxes):
            bx, by, bs = b[0] + b[2] / 2.0, b[1] + b[3] / 2.0, max(1.0, (b[2] + b[3]) / 2.0)
            for j, tr in enumerate(self.tracks):
                if not 0.5 <= bs / tr.size <= 2.0:
                    continue
                cx, cy = tr.center
                d = ((bx - cx) ** 2 + (by - cy) ** 2) ** 0.5 / max(bs, tr.size)
                # Uzoqroq yo'qolgan (boshini eggan) o'quvchi biroz siljigan joyda qaytishi mumkin
                if d <= (1.0 if t - tr.last_seen < 1.0 else 1.4):
                    pairs.append((d, i, j))
        out: list[Track | None] = [None] * len(boxes)
        used: set[int] = set()
        for _, i, j in sorted(pairs):
            if out[i] is not None or j in used:
                continue
            used.add(j)
            tr = out[i] = self.tracks[j]
            tr.hits += 1
            tr._move(boxes[i], t)
        for i, b in enumerate(boxes):
            if out[i] is None:
                tr = Track(self._next_id, b, t, t)
                tr._move(b, t)
                self._next_id += 1
                self.tracks.append(tr)
                out[i] = tr
        for tr in out:
            if not tr.confirmed and tr.hits >= self.confirm_hits and t - tr.first_seen >= self.confirm_seconds:
                tr.confirmed = True
        return out

    def identify(self, tr: Track, student_id: int, t: float):
        """Kuzatuvni o'quvchiga bog'laydi. O'sha o'quvchining eski (ko'rinmayotgan) izi olib tashlanadi —
        joyini almashtirgan o'quvchi ikki marta sanalmaydi."""
        tr.student_id = student_id
        tr.verified_at = t
        for o in list(self.tracks):
            if o is tr or o.student_id != student_id:
                continue
            if o.last_seen < t:
                self.tracks.remove(o)
            else:  # ikkalasi ham shu kadrda: faqat hozir tasdiqlangani qoladi
                o.student_id = None

    def present(self, t: float) -> list[Track]:
        return [tr for tr in self.tracks if tr.confirmed and t - tr.last_seen <= self._ttl(tr)]


@dataclass(frozen=True)
class HeadcountWindow:
    people: int  # sinfdagi odamlar (kuzatuvlar)
    visible: int  # shu oynada yuzi ko'ringanlar
    frontal: int  # kamera tomonga qaraganlar
    identified: int  # ismi aniqlanganlar


class HeadcountSampler:
    """Kadrlar natijasini oynalarga yig'adi; har oyna uchun mediana (bir kadrlik xatolar ta'sir qilmaydi)."""

    def __init__(self):
        self._rows: list[tuple[int, int, int, int]] = []

    def add(self, tracker: FaceTracker, t: float, confirmed: set[int] | frozenset[int] = frozenset()):
        present = tracker.present(t)
        seen = [tr for tr in present if tr.last_seen == t]
        self._rows.append((
            len(present),
            len(seen),
            sum(1 for tr in seen if tr.frontal),
            len({tr.student_id for tr in present if tr.student_id in confirmed}),
        ))

    def flush(self) -> HeadcountWindow | None:
        """Oynada kadr bo'lmasa None: kamera uzilgan vaqt «0 odam» deb yozilmaydi."""
        if not self._rows:
            return None
        cols = list(zip(*self._rows))
        self._rows = []
        return HeadcountWindow(*(int(round(median(c))) for c in cols))
