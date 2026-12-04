import unittest

from client_route_retreat import retreat_route


class RouteRetreatTests(unittest.TestCase):
    def simulate(self, update):
        now = 0
        keys = []
        count = 0

        def sleep(seconds):
            nonlocal now
            now += seconds

        def read():
            nonlocal count
            count += 1
            frame = dict(sequence=count, game_ms=count, dead=False, health=100,
                         combat=True, speed=0, pos_x=.4, pos_y=.6, facing=0)
            frame.update(update(count))
            return frame

        result = retreat_route(read, keys.append, lambda *_: self.fail('unexpected turn'),
                               [(.4, .59)], turn_rate=2, clock=lambda: now, sleep=sleep)
        return result, keys

    def test_running_across_multiple_samples_then_observed_quiet(self):
        result, keys = self.simulate(lambda n: dict(pos_y=.6-min(n, 10)*.0004,
                                                   combat=n<10, speed=7 if n<10 else 0))
        self.assertTrue(result['resolved'])
        self.assertEqual(keys, [True, False])

    def test_blocked_and_frozen_frames_release_forward(self):
        for reason, update in [('no_progress', lambda n: {}),
                               ('stale_telemetry', lambda n: dict(sequence=1, game_ms=1))]:
            with self.subTest(reason=reason):
                result, keys = self.simulate(update)
                self.assertEqual(result['reason'], reason)
                self.assertFalse(result['resolved'])
                self.assertEqual(keys, [True, False])

    def test_reaching_end_in_combat_is_not_recovery(self):
        result, keys = self.simulate(lambda n: dict(pos_y=.6 if n==1 else .59))
        self.assertEqual(result['reason'], 'route_exhausted_in_combat')
        self.assertEqual(keys, [True, False])

    def test_quiet_timer_starts_only_after_movement_stops(self):
        result, keys = self.simulate(lambda n: dict(combat=n == 1, speed=7 if n < 20 else 0))
        self.assertTrue(result['resolved'])
        self.assertGreaterEqual(len(result['samples']), 45)
        self.assertEqual(keys, [True, False])

    def test_read_error_releases_forward(self):
        keys = []
        frames = iter([dict(sequence=1, game_ms=1, dead=False, health=100,
                            combat=True, pos_x=.4, pos_y=.6, facing=0)])
        with self.assertRaises(StopIteration):
            retreat_route(lambda: next(frames), keys.append, lambda *_: None,
                          [(.4, .59)], turn_rate=2, sleep=lambda _: None)
        self.assertEqual(keys, [True, False])
