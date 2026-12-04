import unittest

from client_live_layout import V18_LAYOUT, V19_LAYOUT, offsets
from client_live_state import decode
from client_resurrection import accept_once
from test_client_live_state import build_payload, build_strip


def ghost(sequence=1, **changes):
    s = dict(sequence=sequence, game_ms=sequence*100, player_guid='player',
             dead=True, health=1, corpse_exists=True, corpse_x=.72, corpse_y=.69,
             combat=False, speed=0, chat_open=False, game_menu=False,
             corpse_popup_state=2, corpse_popup_x=960, corpse_popup_y=848,
             corpse_popup_focused=False)
    s.update(changes)
    return s


class ResurrectionTests(unittest.TestCase):
    def attempt(self, states, **kwargs):
        actions = []
        frames = iter(states)
        state = states[0]
        now = 0.

        def read():
            nonlocal state
            state = next(frames, state)
            return state

        def sleep(seconds):
            nonlocal now
            now += seconds

        result = accept_once(read=read, active=lambda:True,
            locate=lambda s:(s['corpse_popup_x'], s['corpse_popup_y']),
            aim=lambda point:actions.append(('aim', point)) or True,
            click=lambda:actions.append('click'), clock=lambda:now, sleep=sleep, **kwargs)
        return result, actions

    def test_one_click_only_after_advancing_button_focus_then_alive(self):
        stale = ghost(corpse_popup_focused=True)
        unrelated_focus = ghost(2, mouse_focus_hash=45663)
        focused = ghost(3, corpse_popup_focused=True)
        dead_transient = ghost(4, dead=False, health=1)
        alive = ghost(5, dead=False, health=108, corpse_exists=False, combat=True)
        result, actions = self.attempt([ghost(), stale, unrelated_focus, focused, dead_transient, alive])
        self.assertEqual(actions, [('aim', (960, 848)), 'click'])
        self.assertEqual(result['result'], 'resurrected')
        self.assertEqual(result['alive'], alive)

    def test_countdown_other_popup_and_old_probe_do_not_send_input(self):
        old = ghost()
        del old['corpse_popup_state']
        for state, expected in [(ghost(corpse_popup_state=1), 'corpse_popup_not_ready'),
                                (ghost(corpse_popup_state=0), 'popup_not_confirmed'),
                                (old, 'corpse_popup_telemetry_unavailable')]:
            with self.subTest(expected=expected):
                result, actions = self.attempt([state])
                self.assertEqual(result['result'], expected)
                self.assertFalse(actions)

    def test_popup_closes_or_moves_during_aim(self):
        for changed in (ghost(2, corpse_popup_state=0),
                        ghost(2, corpse_popup_x=920, corpse_popup_focused=True)):
            result, actions = self.attempt([ghost(), changed])
            self.assertEqual(result['result'], 'popup_changed_before_click')
            self.assertEqual(actions, [('aim', (960, 848))])

    def test_inspection_and_unconfirmed_click(self):
        focused = ghost(2, corpse_popup_focused=True)
        ready, actions = self.attempt([ghost(), focused], inspect=True)
        self.assertEqual(ready['result'], 'accept_ready')
        self.assertNotIn('click', actions)
        result, actions = self.attempt([ghost(), focused])
        self.assertEqual(result['result'], 'alive_not_confirmed')
        self.assertEqual(actions.count('click'), 1)

    def test_new_popup_wire_state_does_not_change_v18_readback(self):
        popup = dict(corpse_popup_state=2, corpse_popup_x=960, corpse_popup_y=848,
                     corpse_popup_focused=1)
        for layout, version, fields in ((V18_LAYOUT, 18, {}), (V19_LAYOUT, 19, popup)):
            with self.subTest(version=version):
                data = build_payload(layout, dict(protocol=version, length=offsets(layout)[1],
                                                  attacker_serial=123, **fields))
                state = decode(build_strip(data, pitch=9, trailer=True), rows=range(150, 166))
                self.assertEqual(state['protocol'], version)
                self.assertEqual(state['attacker_serial'], 123)
                if fields:
                    self.assertEqual({k:state[k] for k in fields}, fields)
                else:
                    self.assertNotIn('corpse_popup_state', state)
