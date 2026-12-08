"""Bounded, frame-driven PvE response; the input owner supplies fight and retreat."""

import time

from client_attacker_guard import ZERO, attacker_binding, below_retreat_health
from client_frame_guard import FrameGuard


def ordinary_counterattack_target(s):
    return (s['target_exists'] and s['target_attackable'] and not s['target_dead']
            and s['target_class'] == 1 and 7 <= s['target_level'] <= 10
            and 0 < s['target_health'] <= s['target_max_health'] <= 180
            and s['spell_range'] == 1)


def actionable_attacker(s, multiple):
    """Check a validated frame without selecting or issuing input."""
    if (s['speed'] or s['casting'] or s['chat_open'] or s['game_menu']
            or below_retreat_health(s) or s['power'] < 35
            or not s.get('spell_learned') or not ordinary_counterattack_target(s)):
        return None
    guid = attacker_binding(s)
    return guid if guid and not multiple(s, guid) else None


def acquire_attacker(state, *, read, running, multiple, tab, hover_guid=None,
                     select_hovered=None, observe=lambda _: None,
                     clock=time.monotonic, sleep=time.sleep, budget=.85):
    """Return (last frame, bound GUID, reason). Tab alone never binds an attacker.

    The caller must release its movement lease first. Each selection action
    requires another advancing frame before we can use the new selection.
    """
    deadline = clock() + budget
    previous = None
    next_select = 0.
    tabs = 0
    clicked = False
    player = state['player_guid']
    while running() and clock() < deadline:
        if state['player_guid'] != player:
            return state, None, 'identity_changed'
        token = state['sequence'], state['game_ms']
        if previous is None or FrameGuard.advances(previous, token):
            previous = token
            observe(state)
            if state['dead'] or not state['combat']:
                return state, None, 'player_dead' if state['dead'] else 'out_of_combat'
            if state['chat_open'] or state['game_menu']:
                return state, None, 'ui_busy'
            if not state.get('spell_learned'):
                return state, None, 'spell_unavailable'
            if below_retreat_health(state) or state['power'] < 35:
                return state, None, 'health_or_mana'
            bound = attacker_binding(state)
            # Damage can identify an add even before Tab has selected a unit.
            incoming = state.get('attacker_guid', ZERO)
            recent = (incoming != ZERO and state.get('attacker_serial') and
                      (state['game_ms'] - state.get('attacker_at', 0)) % (1 << 32) <= 2500)
            known = bound or (incoming if recent else None)
            if known and multiple(state, known):
                return state, None, 'multiple_attackers'
            if bound and not ordinary_counterattack_target(state):
                return state, None, 'attacker_not_eligible'
            if not state['speed'] and not state['casting']:
                if bound:
                    return state, bound, 'attacker_bound'
                if clock() >= next_select:
                    hover = hover_guid(state) if hover_guid and not clicked else None
                    if hover and select_hovered and select_hovered(state):
                        clicked = True
                        next_select = clock() + .20
                    elif tabs < 2:
                        tab()
                        tabs += 1
                        next_select = clock() + .20
        sleep(.025)
        if not running() or clock() >= deadline:
            break
        state = read()
    return state, None, 'binding_timeout' if running() else 'owner_interrupted'


class AmbushResponse:
    """Per-owner budget: one retreat, at most one fight per encounter.

    For six seconds after a retreat attempt, a fresh bound target may still
    trigger the unused fight. This recheck sends no selection input. Reset
    requires sustained advancing quiet frames.
    """
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.fight_used = False
        self.retreat_used = False
        self.recheck_until = None
        self.recheck_token = None
        self.recheck_player = None
        self._quiet = None

    def interrupt_observation(self):
        self._quiet = None

    def observe_clear(self, state):
        if state['combat'] or state['dead'] or state['speed']:
            self._quiet = None
            return
        token = state['sequence'], state['game_ms']
        if self._quiet is None or self._quiet[0] != state['player_guid']:
            self._quiet = state['player_guid'], token, token, 1
        else:
            player, first, previous, frames = self._quiet
            if FrameGuard.advances(previous, token):
                if (token[1] - previous[1]) % (1 << 32) > 700:
                    first, frames = token, 0
                self._quiet = player, first, token, frames + 1
                if frames >= 2 and (token[1] - first[1]) % (1 << 32) >= 2000:
                    self.fight_used = self.retreat_used = False
                    self.recheck_until = self.recheck_token = self.recheck_player = None

    def respond(self, state, *, acquire, fight, retreat, running, recheck, defer_retreat=None):
        self._quiet = None
        result = {'state': state, 'actions': []}
        if not running() or not state['combat'] or state['dead'] or state['chat_open'] or state['game_menu']:
            return result

        if self.retreat_used:
            if self.fight_used or self.recheck_until is None or self.clock() >= self.recheck_until:
                return result
            token = state['sequence'], state['game_ms']
            if state['player_guid'] != self.recheck_player or not FrameGuard.advances(self.recheck_token, token):
                return result
            guid = recheck(state)
            if guid and running():
                self.fight_used = True
                result.update(actions=['fight'], decision='attacker_bound_after_retreat', state=fight(state, guid))
            return result

        if not self.fight_used:
            player = state['player_guid']
            state, guid, reason = acquire(state)
            result.update(state=state, decision=reason)
            if state['player_guid'] != player:
                result['decision'] = 'identity_changed'
                return result
            if guid and running() and state['combat'] and not state['dead']:
                self.fight_used = True
                result['actions'].append('fight')
                state = fight(state, guid)
                result['state'] = state
                if state['player_guid'] != player:
                    result['decision'] = 'identity_changed'
                    return result
            if reason in ('identity_changed', 'ui_busy', 'owner_interrupted'):
                return result
        if (not self.retreat_used and running() and state['combat'] and not state['dead']
                and not state['chat_open'] and not state['game_menu']):
            if defer_retreat is not None and defer_retreat(state):
                return result
            self.retreat_used = True
            result['actions'].append('retreat')
            after = result['state'] = retreat(state)
            if not self.fight_used and after['player_guid'] == state['player_guid']:
                self.recheck_token = after['sequence'], after['game_ms']
                self.recheck_player = after['player_guid']
                self.recheck_until = self.clock() + 6
        return result
