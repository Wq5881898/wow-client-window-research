import unittest

from client_ambush_response import AmbushResponse, acquire_attacker, actionable_attacker
from client_attacker_guard import ZERO


def frame(seq=1, **overrides):
    s = dict(sequence=seq, game_ms=seq*100, player_guid='player', combat=True, dead=False,
             speed=0., casting=False, chat_open=False, game_menu=False, health=101,
             max_health=217, power=277, spell_learned=True, target_guid='wolf',
             target_exists=True, target_attackable=True, target_dead=False, target_class=1,
             target_level=7, target_health=137, target_max_health=137, spell_range=1,
             attacker_at=seq*100, attacker_guid='wolf', attacker_serial=1,
             target_attacking_player=False)
    s.update(overrides)
    return s


def solo(*_):
    return False


class AmbushTests(unittest.TestCase):
    def bind(self, state, frames=(), multiple=solo):
        now = 0.
        steps = iter(frames)
        inputs = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        result = acquire_attacker(state, read=lambda:next(steps, state), running=lambda:True,
                                  multiple=multiple, tab=lambda:inputs.append('Tab'),
                                  clock=lambda:now, sleep=sleep)
        return result, inputs

    def test_motion_and_duplicate_selection_are_not_permission_to_cast(self):
        moving = frame(speed=7.)
        turkey = frame(2, target_guid='turkey', target_level=1)
        apparent = frame(2)  # Changed target but not an advancing telemetry frame.
        bound = frame(3)
        result, inputs = self.bind(moving, [turkey, apparent, bound])
        self.assertEqual(result, (bound, 'wolf', 'attacker_bound'))
        self.assertEqual(inputs, ['Tab'])

    def test_tab_attackable_target_without_attacker_evidence_cannot_bind(self):
        unknown = frame(attacker_guid=ZERO, attacker_serial=0)
        result, inputs = self.bind(unknown, [dict(unknown, sequence=i, game_ms=i*100) for i in range(2, 41)])
        self.assertEqual(result[1:], (None, 'binding_timeout'))
        self.assertEqual(inputs, ['Tab', 'Tab'])

    def test_low_health_or_add_blocks_selection_and_counterattack(self):
        for state, multiple, reason in ((frame(health=64), solo, 'health_or_mana'),
                                        (frame(), lambda *_:True, 'multiple_attackers'),
                                        (frame(spell_range=0), solo, 'attacker_not_eligible')):
            with self.subTest(reason=reason):
                result, inputs = self.bind(state, multiple=multiple)
                self.assertEqual(result, (state, None, reason))
                self.assertIsNone(actionable_attacker(state, multiple))
                self.assertFalse(inputs)

    def test_one_retreat_then_fresh_rebind_without_second_retreat(self):
        now = 0.
        response = AmbushResponse(clock=lambda:now)
        actions = []
        unknown = frame(target_guid=ZERO, target_exists=False, spell_range=2)

        def run(s):
            return response.respond(s, acquire=lambda st:(st, None, 'binding_timeout'),
                                    fight=lambda st, g:actions.append(g) or st,
                                    retreat=lambda st:actions.append('retreat') or st,
                                    running=lambda:True, recheck=lambda st:actionable_attacker(st, solo))

        run(unknown)
        self.assertFalse(run(frame())['actions'])  # Even a good target needs an advancing frame.
        run(frame(2, player_guid='other'))
        run(frame(3, health=64))
        now = 4.4
        self.assertEqual(run(frame(4))['decision'], 'attacker_bound_after_retreat')
        run(frame(5, attacker_serial=9))
        self.assertEqual(actions, ['retreat', 'wolf'])

    def test_retreat_budget_and_quiet_reset(self):
        now = 0.
        response = AmbushResponse(clock=lambda:now)
        kwargs = dict(acquire=lambda st:(st, None, 'binding_timeout'), fight=lambda st, g:st,
                      retreat=lambda st:st, running=lambda:True, recheck=lambda st:'wolf')
        self.assertEqual(response.respond(frame(), **kwargs)['actions'], ['retreat'])
        now = 6.1
        self.assertFalse(response.respond(frame(2), **kwargs)['actions'])
        response.observe_clear(frame(3, combat=False))
        response.interrupt_observation()
        response.observe_clear(frame(30, combat=False))
        self.assertTrue(response.retreat_used)
        for seq in range(31, 53):
            response.observe_clear(frame(seq, combat=False))
        self.assertEqual(response.respond(frame(53), **kwargs)['actions'], ['retreat'])

    def test_failed_fight_hands_off_exactly_one_retreat(self):
        response = AmbushResponse()
        kwargs = dict(acquire=lambda st:(st, 'wolf', 'attacker_bound'), fight=lambda st, g:st,
                      retreat=lambda st:st, running=lambda:True, recheck=lambda st:'wolf')
        self.assertEqual(response.respond(frame(), **kwargs)['actions'], ['fight', 'retreat'])
        self.assertFalse(response.respond(frame(2), **kwargs)['actions'])

    def test_capture_interruption_never_falls_through_to_movement(self):
        response = AmbushResponse()
        def lost_frame():
            raise RuntimeError('capture interrupted')

        def acquire(s):
            return acquire_attacker(s, read=lost_frame, running=lambda:True,
                                    multiple=solo, tab=lambda:self.fail('still moving'), sleep=lambda _:None)

        with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
            response.respond(frame(speed=7.), acquire=acquire, running=lambda:True,
                             fight=lambda *_:self.fail('no attack on observation loss'),
                             retreat=lambda *_:self.fail('no retreat on observation loss'),
                             recheck=lambda _:None)


if __name__ == '__main__':
    unittest.main()
