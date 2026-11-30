from django.test import SimpleTestCase

from vision.gaze import GazeAccumulator


class GazeTests(SimpleTestCase):
    def feed(self, g, sid, rows):
        for t, frontal in rows:
            g.observe(sid, frontal, t)

    def test_time_not_frames(self):
        slow, fast = GazeAccumulator(), GazeAccumulator()
        self.feed(slow, 1, [(i * 0.5, True) for i in range(9)])  # 4 s, 2 kadr/s
        self.feed(fast, 1, [(i * 0.125, True) for i in range(33)])  # 4 s, 8 kadr/s
        self.assertAlmostEqual(slow.flush()[1][0], 4.0)
        self.assertAlmostEqual(fast.flush()[1][0], 4.0)

    def test_frontal_share(self):
        g = GazeAccumulator()
        self.feed(g, 1, [(0, True), (1, True), (2, False), (3, False), (4, True)])
        self.assertEqual(g.flush()[1], (4.0, 2.0))

    def test_gap_not_counted(self):
        g = GazeAccumulator(max_gap_seconds=1.0)
        self.feed(g, 1, [(0, True), (0.5, True), (60, True), (60.5, True)])
        self.assertEqual(g.flush()[1], (1.0, 1.0))

    def test_same_or_older_time_ignored(self):
        g = GazeAccumulator()
        self.feed(g, 1, [(5, True), (5, True), (4.8, True)])
        self.assertEqual(g.flush(), {})

    def test_flush_keeps_continuity_and_returns_only_new(self):
        g = GazeAccumulator()
        self.feed(g, 1, [(0, True), (1, True)])
        self.assertEqual(g.flush()[1], (1.0, 1.0))
        self.assertEqual(g.flush(), {})
        g.observe(1, False, 2)
        self.assertEqual(g.flush()[1], (1.0, 0.0))

    def test_retain_drops_pending_of_withdrawn(self):
        g = GazeAccumulator()
        for sid in (1, 2):
            self.feed(g, sid, [(0, True), (1, True)])
        g.retain({2})
        self.assertEqual(set(g.flush()), {2})
