from django.test import SimpleTestCase

from vision.tracker import FaceTracker, HeadcountSampler


def box(i, dx=0.0):
    return (100.0 + i * 200 + dx, 100.0, 60.0, 60.0)


class TrackerTests(SimpleTestCase):
    def feed(self, tr, t, boxes_fn, seconds, fps=8):
        for k in range(int(seconds * fps)):
            t += 1 / fps
            tr.update(boxes_fn(k), t)
        return t

    def test_seated_people_counted_once(self):
        tr = FaceTracker()
        t = self.feed(tr, 0.0, lambda k: [box(i, dx=(k % 3) * 4) for i in range(5)], 5)
        self.assertEqual(len(tr.present(t)), 5)

    def test_single_false_detection_is_not_a_person(self):
        tr = FaceTracker()
        tr.update([box(0)], 1.0)
        self.assertEqual(tr.present(1.0), [])

    def test_head_down_is_still_present_then_expires(self):
        tr = FaceTracker(hold_seconds=20)
        t = self.feed(tr, 0.0, lambda k: [box(0), box(1)], 3)
        t = self.feed(tr, t, lambda k: [box(0)], 10)  # 2-o'quvchi boshini egdi
        self.assertEqual(len(tr.present(t)), 2)
        t = self.feed(tr, t, lambda k: [box(0)], 15)  # chiqib ketgan
        self.assertEqual(len(tr.present(t)), 1)

    def test_returning_face_is_not_new_person(self):
        tr = FaceTracker()
        t = self.feed(tr, 0.0, lambda k: [box(0)], 3)
        first = tr.present(t)[0].id
        t = self.feed(tr, t, lambda k: [], 5)
        t = self.feed(tr, t, lambda k: [box(0, dx=40)], 3)
        self.assertEqual([x.id for x in tr.present(t)], [first])

    def test_walking_person_leaves_no_ghosts(self):
        tr = FaceTracker()
        t = self.feed(tr, 0.0, lambda k: [(50.0 + k * 20, 100.0, 60.0, 60.0)], 5)
        self.assertEqual(len(tr.present(t)), 1)
        t = self.feed(tr, t, lambda k: [], 3)  # xonadan chiqdi
        self.assertEqual(len(tr.present(t)), 0)

    def test_student_who_changed_seat_is_one_person(self):
        tr = FaceTracker()
        t = self.feed(tr, 0.0, lambda k: [box(0)], 3)
        tr.identify(tr.present(t)[0], 7, t)
        t = self.feed(tr, t, lambda k: [box(5)], 3)
        self.assertEqual(len(tr.present(t)), 2)  # hali kimligi noma'lum
        new = [x for x in tr.present(t) if x.student_id is None][0]
        tr.identify(new, 7, t)
        self.assertEqual([x.student_id for x in tr.present(t)], [7])

    def test_sampler_median_and_no_frames(self):
        tr, sm = FaceTracker(), HeadcountSampler()
        self.assertIsNone(sm.flush())  # kadr yo'q — «0 odam» yozilmaydi
        t = self.feed(tr, 0.0, lambda k: [box(0), box(1), box(2)], 3)
        for k in range(9):
            t += 0.125
            tracks = tr.update([box(0), box(1)] if k == 4 else [box(0), box(1), box(2)], t)
            for i, x in enumerate(tracks):
                x.frontal = i < 2
            sm.add(tr, t)
        w = sm.flush()
        self.assertEqual((w.people, w.visible, w.frontal, w.identified), (3, 3, 2, 0))
        self.assertIsNone(sm.flush())

    def test_vote_share_separates_real_student_from_lucky_stranger(self):
        tr = FaceTracker()
        real, stranger = tr.update([box(0), box(3)], 0.0)
        shares = [real.vote(7) for _ in range(5)]
        self.assertEqual(shares[-1], 1.0)
        for sid in (None, 7, None, 7, None, None):
            last = stranger.vote(sid)
        self.assertLess(max(last, stranger.votes[7] / stranger.checks), 0.6)
