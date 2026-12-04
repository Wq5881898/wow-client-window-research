import math
import unittest
from client_four_directions import outcome, may_turn, clockwise_delta


class FourDirectionsTest(unittest.TestCase):
    def setUp(self):
        self.s = dict(target_guid='a', event_serial=9, cast_started=0,
                      cast_succeeded=1, cast_failed=7, ui_errors=1,
                      last_error_reason=5, casting=False, events=[])

    def test_old_facing_new_unrelated_failure(self):
        n = dict(self.s, cast_failed=8, event_serial=10,
                 events=[dict(serial=10, kind=3, spell=133, reason=0)])
        self.assertEqual(outcome(self.s, n, 'a'), 'other_failure')
        self.assertFalse(may_turn(outcome(self.s, n, 'a'), 0))

    def test_new_facing_quarter_turn_and_limit(self):
        n = dict(self.s, ui_errors=2)
        self.assertEqual(outcome(self.s, n, 'a'), 'facing')
        self.assertEqual([may_turn('facing', i) for i in range(4)],
                         [True, True, True, False])
        self.assertAlmostEqual(clockwise_delta(.2, (.2-math.pi/2)%(2*math.pi)), math.pi/2)

    def test_start_stops_turn_even_old_error(self):
        n = dict(self.s, cast_started=1, event_spell=133, casting=True,
                 events=[dict(serial=10, kind=1, spell=133, reason=0)])
        self.assertEqual(outcome(self.s, n, 'a'), 'started')
        self.assertFalse(may_turn('started', 0))

    def test_changed_target_preempts_start(self):
        self.assertEqual(outcome(self.s, dict(self.s, target_guid='b',
                                             cast_started=1, event_spell=133), 'a'), 'target_changed')

    def test_casting_never_turns(self):
        self.assertEqual(outcome(self.s, dict(self.s, casting=True, ui_errors=2), 'a'), 'casting')


if __name__ == '__main__':
    unittest.main()
