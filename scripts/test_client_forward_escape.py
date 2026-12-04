import math
import unittest
from client_forward_escape import ForwardEscape, angle_error, retreat_trigger


class Decisions(unittest.TestCase):
    def test_wrap_and_no_repeated_about_turn(self):
        for start in (0, .01, math.pi, 2*math.pi-.01):
            e = ForwardEscape(start, 0)
            self.assertAlmostEqual(abs(angle_error(e.target, start)), math.pi)
            self.assertIsNone(e.turn(e.target))
            self.assertIsNone(e.turn(start))

    def test_clear_requires_advancing_frames_and_time(self):
        e = ForwardEscape(0, 0); e.turn(math.pi)
        s = dict(dead=False, combat=False, sequence=1, game_ms=1)
        self.assertEqual(e.observe(s, 0), 'forward')
        self.assertEqual(e.observe(s, 3), 'forward')
        s.update(sequence=2, game_ms=2); e.observe(s, 3)
        s.update(sequence=3, game_ms=3)
        self.assertEqual(e.observe(s, 3.1), 'complete')
        self.assertEqual(e.observe(s, 4, fresh=False), 'release_stale')
        s['dead'] = True
        self.assertEqual(e.observe(s, 4), 'release_dead')

    def test_no_backward_and_strict_threshold(self):
        e = ForwardEscape(1, 0)
        for f in (0, 1, 2, 3, 4, 5, 6):
            action = e.turn(f)
            if action: self.assertIn(action[0], (0x25, 0x27))
        self.assertFalse(retreat_trigger(dict(health=60,max_health=200)))
        self.assertTrue(retreat_trigger(dict(health=59,max_health=200)))
        self.assertTrue(retreat_trigger(dict(health=200,max_health=200), add=True))


if __name__ == '__main__': unittest.main()
