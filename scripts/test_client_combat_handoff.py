import unittest
from client_combat_handoff import finish_candidate, resolve_combat


def frame(**changes):
    s = dict(sequence=1, game_ms=100, dead=False, combat=True,
             health=79, max_health=112, target_guid='same',
             target_attackable=True, target_dead=False, target_health=7,
             spell_range=1, spell_learned=True, casting=False,
             pos_x=.488, pos_y=.353, facing=0)
    s.update(changes)
    return s


class HandoffTests(unittest.TestCase):
    def test_low_target_is_not_permission_to_switch_or_cast_on_low_health(self):
        self.assertTrue(finish_candidate(frame(), 'same'))
        for change in ({'target_guid':'other'}, {'health':20},
                       {'target_health':71}, {'spell_range':0}, {'dead':True}):
            self.assertFalse(finish_candidate(frame(**change), 'same'))

    def test_entry_in_combat_finishes_then_observes_continuous_quiet(self):
        now = [0.0]; calls = []; tick = [0]
        def read():
            tick[0] += 1
            return frame(sequence=tick[0], game_ms=tick[0]*100,
                         combat=not calls)
        result = resolve_combat(read, lambda: calls.append('fire'),
                                lambda *a: self.fail('unexpected movement'),
                                clock=lambda:now[0],
                                sleep=lambda t:now.__setitem__(0,now[0]+t))
        self.assertTrue(result['resolved'])
        self.assertEqual(calls, ['fire'])
        self.assertGreaterEqual(now[0], 5)

    def test_frozen_telemetry_does_not_repeat_inputs(self):
        calls=[]
        with self.assertRaisesRegex(ValueError, 'stopped advancing'):
            resolve_combat(lambda:frame(), lambda:calls.append(1),
                           lambda *a:None, sleep=lambda t:None)
        self.assertEqual(calls,[1])

    def test_death_is_unresolved(self):
        result=resolve_combat(lambda:frame(dead=True), lambda:None,lambda *a:None)
        self.assertFalse(result['resolved'])


if __name__ == '__main__':
    unittest.main()
