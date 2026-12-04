import unittest
from client_frame_guard import FrameGuard


def sample(seq, ms):
    return dict(sequence=seq, game_ms=ms)


class FrameGuardTests(unittest.TestCase):
    def test_interrupt_rejects_replayed_frame(self):
        g = FrameGuard()
        self.assertFalse(g.observe(sample(8, 900), 0))
        self.assertTrue(g.observe(sample(9, 1000), .1))
        g.interrupt()
        self.assertFalse(g.observe(sample(7, 800), .15))
        self.assertFalse(g.observe(sample(8, 900), .17))
        self.assertFalse(g.observe(sample(9, 1000), .2))
        self.assertFalse(g.observe(sample(10, 1100), .3))
        self.assertTrue(g.observe(sample(11, 1200), .4))

    def test_wrap_and_stale(self):
        g = FrameGuard()
        self.assertFalse(g.observe(sample(65535, 4294967295), 0))
        self.assertTrue(g.observe(sample(0, 0), .1))
        self.assertFalse(g.observe(sample(0, 0), .9))

    def test_reset_requires_two_progressing_frames(self):
        g = FrameGuard()
        g.observe(sample(4000, 800000), 0)
        g.observe(sample(4001, 800100), .1)
        self.assertFalse(g.observe(sample(1, 800200), .2))
        self.assertFalse(g.observe(sample(1, 800200), .3))
        self.assertTrue(g.observe(sample(2, 800300), .4))
