"""Faults exercise the same boundary used by the live owner, including movement."""
import unittest
from client_local_owner import LocalOwner, Refused


class BoundaryTests(unittest.TestCase):
    def make(self, fail_walk=False, fail_io=False):
        sample = dict(pos_x=.45, pos_y=.62, dead=False, combat=False,
                      health=172, max_health=172, power=378)
        actions = []
        def walk(path, escape):
            actions.append(('walk', path, escape))
            if fail_walk and len([a for a in actions if a[0] == 'walk']) == 1:
                raise TimeoutError('retreat timeout')
            sample.update(pos_x=path[-1][0], pos_y=path[-1][1], combat=False)
        def log(event):
            if fail_io:
                raise PermissionError('evidence denied')
        owner = LocalOwner(lambda: dict(sample), walk,
                           lambda: actions.append(('release',)), log,
                           lambda: actions.append(('reconnect',)))
        primary = [(.45, .62), (.448, .62)]
        alternate = [(.45, .62), (.452, .62)]
        return owner, sample, actions, primary, alternate

    def test_missing_routes_refuse_before_fight(self):
        for reason in ('node_missing', 'no_safe_route'):
            o, s, actions, p, a = self.make()
            if reason == 'node_missing':
                p = [(.46, .62)]
            else:
                p = []
            with self.assertRaisesRegex(Refused, reason):
                o.arm(s, p, a)
            with self.assertRaises(Refused):
                o.execute(lambda: actions.append(('fight',)), s)
            self.assertFalse(actions)

    def test_faults_dispatch_real_exit_and_progress(self):
        for reason in ('low_health', 'low_mana', 'facing_budget', 'screenshot_lost',
                       'node_missing', 'no_safe_route', 'retreat_timeout', 'io_failure'):
            with self.subTest(reason=reason):
                o, s, actions, p, a = self.make(reason == 'retreat_timeout', reason == 'io_failure')
                o.arm(s, p, a)
                def fight():
                    actions.append(('fight',))
                    s['combat'] = True
                    raise RuntimeError(reason)
                o.execute(fight, s)
                self.assertEqual(o.phase, 'SAFE')
                self.assertLess(s['pos_x'], .45) if reason != 'retreat_timeout' else self.assertGreater(s['pos_x'], .45)
                self.assertTrue(any(x[0] == 'walk' and x[2] for x in actions))
                self.assertTrue(o.failed)
                with self.assertRaises(Refused):
                    o.execute(fight, s)
                self.assertEqual(sum(x[0] == 'fight' for x in actions), 1)
                if reason == 'retreat_timeout':
                    self.assertEqual(sum(x[0] == 'walk' for x in actions), 2)

    def test_unknown_start_and_unwalked_jump(self):
        o, s, actions, p, a = self.make()
        with self.assertRaisesRegex(Refused, 'unwalked_jump'):
            o.arm(s, [p[0], (.44, .62)], a)
        o.arm(s, p, a)
        s['pos_x'] += .01
        with self.assertRaisesRegex(Refused, 'unknown_start'):
            o.execute(lambda: actions.append(('fight',)), s)

    def test_both_exits_failed_retains_takeover(self):
        o, s, actions, p, a = self.make()
        o.arm(s, p, a)
        def fail(path, escape):
            actions.append(('dispatched', path))
            raise TimeoutError()
        o.walk = fail
        with self.assertRaisesRegex(Refused, 'continuous_takeover'):
            o.recover('passive combat')
        self.assertEqual(o.phase, 'TAKEOVER')
        self.assertEqual(sum(x[0] == 'dispatched' for x in actions), 2)


if __name__ == '__main__':
    unittest.main()
