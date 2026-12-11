import numpy as np
from django.test import SimpleTestCase

from vision.attention import (
    AWAY,
    DOWN,
    FRONTAL,
    HIDDEN,
    AttentionAccumulator,
    PitchBaseline,
    classify,
    merge_timeline,
)
from vision.matcher import estimate_pitch_ratio


def face(nose_y=50.0, roll=0.0):
    """5 ta nuqta: oʻng koʻz, chap koʻz, burun, ogʻiz oʻng, ogʻiz chap (roll — burilish burchagi, °)."""
    pts = np.array([[20, 30], [60, 30], [40, nose_y], [25, 70], [55, 70]], np.float64)
    a = np.radians(roll)
    rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    return ((pts - 40) @ rot.T + 40).reshape(-1)


class PitchRatioTests(SimpleTestCase):
    def test_straight_down_up(self):
        self.assertAlmostEqual(estimate_pitch_ratio(face(50)), 0.5)
        self.assertGreater(estimate_pitch_ratio(face(62)), 0.75)  # burun ogʻizga yaqinlashdi — pastga
        self.assertLess(estimate_pitch_ratio(face(40)), 0.3)  # yuqoriga

    def test_roll_does_not_change_ratio(self):
        self.assertAlmostEqual(estimate_pitch_ratio(face(58, roll=25)), estimate_pitch_ratio(face(58)), places=6)

    def test_degenerate(self):
        self.assertEqual(estimate_pitch_ratio(np.zeros(10)), 0.5)


class ClassifyTests(SimpleTestCase):
    def test_states(self):
        self.assertEqual(classify(5, 0.5, 0.5, 30, 0.12), FRONTAL)
        self.assertEqual(classify(5, 0.7, 0.5, 30, 0.12), DOWN)
        self.assertEqual(classify(45, 0.7, 0.5, 30, 0.12), AWAY)  # burilish egilishdan ustun
        self.assertEqual(classify(5, 0.6, 0.5, 30, 0.12), FRONTAL)  # chegaradan kichik


class AccumulatorTests(SimpleTestCase):
    def feed(self, acc, sid, rows):
        for t, state in rows:
            acc.observe(sid, state, t)

    def test_time_not_frames(self):
        slow, fast = AttentionAccumulator(0), AttentionAccumulator(0)
        self.feed(slow, 1, [(i * 0.5, FRONTAL) for i in range(9)])  # 4 s, 2 kadr/s
        self.feed(fast, 1, [(i * 0.125, FRONTAL) for i in range(33)])  # 4 s, 8 kadr/s
        self.assertAlmostEqual(slow.flush()[1].seconds[FRONTAL], 4.0)
        self.assertAlmostEqual(fast.flush()[1].seconds[FRONTAL], 4.0)

    def test_states_and_observed(self):
        acc = AttentionAccumulator(0)
        self.feed(acc, 1, [(0, FRONTAL), (1, FRONTAL), (2, AWAY), (3, DOWN), (4, HIDDEN), (5, FRONTAL)])
        d = acc.flush()[1]
        self.assertEqual(d.seconds, {FRONTAL: 2.0, AWAY: 1.0, DOWN: 1.0, HIDDEN: 1.0})
        self.assertEqual(d.observed, 4.0)  # yuzi koʻrinmagan vaqt kirmaydi

    def test_gap_not_counted_and_breaks_run(self):
        acc = AttentionAccumulator(0, max_gap_seconds=1.0)
        self.feed(acc, 1, [(0, AWAY), (0.5, AWAY), (60, AWAY), (60.5, AWAY), (61, AWAY)])
        d = acc.flush()[1]
        self.assertEqual(d.seconds[AWAY], 1.5)
        self.assertEqual(d.longest_off, 1.0)  # 0,5 s va 1 s — uzilish ularni qoʻshmaydi

    def test_longest_off_kept_across_flushes(self):
        acc = AttentionAccumulator(0)
        self.feed(acc, 1, [(t, DOWN) for t in range(6)] + [(6, FRONTAL)])
        self.assertEqual(acc.flush()[1].longest_off, 5.0)
        self.feed(acc, 1, [(7, AWAY), (8, AWAY), (9, FRONTAL)])
        self.assertEqual(acc.flush()[1].longest_off, 5.0)

    def test_same_or_older_time_ignored(self):
        acc = AttentionAccumulator(0)
        self.feed(acc, 1, [(5, FRONTAL), (5, FRONTAL), (4.8, FRONTAL)])
        self.assertEqual(acc.flush(), {})

    def test_slots_dominant_state_and_finalized(self):
        acc = AttentionAccumulator(origin=100)
        # 0-katak (100–110): 7 s doska, 2 s yon; 1-katak: 5 s past
        self.feed(acc, 1, [(100 + i, FRONTAL) for i in range(8)] + [(108, AWAY), (109, AWAY)])
        self.feed(acc, 1, [(110 + i, DOWN) for i in range(6)])
        d = acc.flush(now=115)
        self.assertEqual(d[1].slots, {0: FRONTAL, 1: DOWN})
        self.assertEqual(acc.flush(now=115)[1].slots, {1: DOWN})  # joriy katak qayta beriladi, tugagani yoʻq
        self.assertEqual(acc.flush(now=125)[1].slots, {1: DOWN})  # oxirgi marta beriladi va xotiradan chiqadi
        self.assertEqual(acc.flush(now=125), {})

    def test_short_slot_is_empty(self):
        acc = AttentionAccumulator(0)
        self.feed(acc, 1, [(0, FRONTAL), (0.5, FRONTAL)])
        self.assertEqual(acc.flush()[1].slots, {0: "."})

    def test_retain_drops_everything_of_withdrawn(self):
        acc = AttentionAccumulator(0)
        for sid in (1, 2):
            self.feed(acc, sid, [(0, FRONTAL), (1, FRONTAL)])
        acc.retain({2})
        self.assertEqual(set(acc.flush()), {2})
        acc.observe(1, FRONTAL, 2)  # qaytib kelsa — noldan boshlanadi
        self.assertEqual(set(acc.flush()), {2})


class TimelineTests(SimpleTestCase):
    def test_merge(self):
        self.assertEqual(merge_timeline("", {2: "F"}), "..F")
        self.assertEqual(merge_timeline("FFA", {1: "D", 4: "H"}), "FDA.H")
        self.assertEqual(merge_timeline("FFA", {1: "."}), "FFA")  # boʻsh belgi eskisini oʻchirmaydi
        self.assertEqual(merge_timeline("F", {}), "F")


class PitchBaselineTests(SimpleTestCase):
    def test_default_then_class_then_own(self):
        b = PitchBaseline(min_samples=10, refresh_every=1)
        self.assertEqual(b.baseline(1), 0.5)
        for _ in range(20):
            b.add(2, 0.6)
        self.assertAlmostEqual(b.baseline(1), 0.6)  # oʻzida namuna yoʻq — sinfniki
        for _ in range(20):
            b.add(1, 0.65)
        self.assertAlmostEqual(b.baseline(1), 0.65)

    def test_mostly_writing_student_keeps_upright_baseline(self):
        b = PitchBaseline(min_samples=10, refresh_every=1)
        for i in range(100):
            b.add(1, 0.5 if i % 2 else 0.8)  # yarim vaqt yozadi
        self.assertAlmostEqual(b.baseline(1), 0.5)

    def test_own_baseline_clamped_to_class(self):
        b = PitchBaseline(min_samples=10, refresh_every=1, max_shift=0.1)
        for _ in range(200):
            b.add(2, 0.5)
        for _ in range(20):
            b.add(1, 0.9)  # butun dars pastga qaragan
        self.assertLessEqual(b.baseline(1), 0.6 + 1e-9)
