import unittest
from client_rest_chain import retreat_to_rest


class RestChainTests(unittest.TestCase):
    def run_chain(self, combats, usable=True, blocked=False):
        state = dict(dead=False, combat=True)
        actions = []
        points = [dict(id=str(i), path=[i]) for i in range(3)]
        def move(path, escape):
            actions.append(('move', path[0]))
            if blocked:
                raise TimeoutError('collision')
            state['combat'] = combats[path[0]]
        def backup(sample, reason):
            actions.append(('active_backup', reason['reason']))
            return dict(resolved=False)
        result = retreat_to_rest(points, lambda: dict(state), move,
                                 lambda *_: usable, backup)
        return result, actions

    def test_stop_at_nearest_rest_not_initial_anchor(self):
        result, actions = self.run_chain([False, False, False])
        self.assertTrue(result['resolved'])
        self.assertEqual(result['point'], '0')
        self.assertEqual(actions, [('move', 0)])

    def test_still_chased_continues_to_next_point(self):
        result, actions = self.run_chain([True, False, False])
        self.assertEqual(result['point'], '1')
        self.assertEqual(actions, [('move', 0), ('move', 1)])

    def test_all_points_unresolved_dispatches_backup_not_idle(self):
        result, actions = self.run_chain([True, True, True])
        self.assertFalse(result['resolved'])
        self.assertEqual(actions[-1], ('active_backup', 'corridor_exhausted'))

    def test_blocked_partial_leg_does_not_jump_to_disconnected_next(self):
        result, actions = self.run_chain([True]*3, blocked=True)
        self.assertEqual(actions, [('move', 0), ('active_backup', 'blocked_segment')])
        self.assertFalse(result['resolved'])

    def test_out_of_combat_but_unsuitable_point_is_not_rest(self):
        result, actions = self.run_chain([False]*3, usable=False)
        self.assertFalse(result['resolved'])
        self.assertEqual(len(actions), 4)
