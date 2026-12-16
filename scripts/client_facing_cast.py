"""Bounded same-target casting; the caller owns input, telemetry and retreat."""
import math
import time

from client_cast_step import REASON_FACING
from client_four_directions import wrap
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

QUARTER_SCAN = (90, 180, 270)
OPPOSITE_RETRY = (180,)
QUICK_SCAN = (90, 180)


def cast_feedback(before, after, guid, spell):
    """Classify only new feedback since this key press (v18 uses u16 serials)."""
    if after['target_guid'] != guid:
        return 'identity'
    events = [e for e in after['events']
              if 0 < (e['serial'] - before['event_serial']) % 65536 < 32768]
    cast_kinds = (1, 3, 4) if before.get('casting') else (1, 2, 3, 4)
    latest_cast = max((e for e in events if e['spell'] == spell and e['kind'] in cast_kinds),
                      key=lambda e: (e['serial']-before['event_serial']) % 65536, default=None)
    if latest_cast and latest_cast['kind'] in (1, 2):
        return 'started'
    if after['ui_errors'] != before['ui_errors']:
        reason = after['last_error_reason']
        # Prefer the newest explicit error in the ring when available.
        error = max((e for e in events if e['kind'] == 5),
                    key=lambda e: (e['serial']-before['event_serial']) % 65536, default=None)
        return f"error_{error['reason'] if error else reason}"
    if latest_cast:
        if latest_cast['kind'] == 3 and latest_cast.get('reason') == REASON_FACING:
            return f'error_{REASON_FACING}'
        return 'spell_failed'
    return None


def turn_and_confirm(goal, state, *, read, send, allowed, deadline,
                     clock=time.monotonic, lease_type=TimedKey, tolerance=.18):
    """Release every pulse, then verify the actual heading on an advancing frame."""
    def token(s):
        return s['sequence'], s['game_ms']

    pulses = []
    for _ in range(3):
        if clock() >= deadline or not allowed(state):
            break
        error = wrap(goal-state['facing'])
        if abs(error) <= tolerance:
            return state, pulses
        key = 0x25 if error > 0 else 0x27
        duration = min(.98, max(.015, abs(error)/3.24), deadline-clock())
        if duration <= 0:
            break
        pulses.append(dict(key=key, duration=duration, game_ms=state['game_ms']))
        with lease_type(lambda down: send(key, down), duration) as lease:
            while not lease.expired.wait(.025):
                state = read()
                if not allowed(state) or clock() >= deadline:
                    return None, pulses
        # Take the baseline after release: a newer frame than the last
        # in-lease read may still have been rendered with the key held.
        state = read()
        if not allowed(state):
            return None, pulses
        old = token(state)
        settle_by = min(deadline, clock()+.28)
        while clock() < settle_by:
            state = read()
            if not allowed(state):
                return None, pulses
            if FrameGuard.advances(old, token(state)):
                break
            time.sleep(.015)
        else:
            return None, pulses
    if clock() < deadline and allowed(state) and abs(wrap(goal-state['facing'])) <= tolerance:
        return state, pulses
    return None, pulses


def cast_with_facing(state, key, spell, *, cast, read, observed, send, can_turn,
                     offsets=QUARTER_SCAN, budget=3.2, clock=time.monotonic,
                     turn=turn_and_confirm):
    """Try the current heading, then only on a fresh facing error try offsets.

    ``cast(key, spell, guid, deadline=...)`` gates its own input and returns
    an outcome. ``observed`` returns that attempt's latest frame without a
    second capture, so the report retains the actual cast evidence.
    """
    guid, anchor = state['target_guid'], state['facing']
    allowed = lambda s: s['target_guid'] == guid and can_turn(s)
    finish_by = clock() + budget
    casts, turns = [], []

    def attempt():
        result = cast(key, spell, guid, deadline=finish_by)
        casts.append(dict(result=result, state=observed()))
        return result

    result = attempt()
    for degrees in offsets:
        if result != f'error_{REASON_FACING}':
            break
        if clock() >= finish_by:
            return 'facing_budget', casts, turns
        before = casts[-1]['state']
        if not allowed(before):
            return 'facing_recheck_gate', casts, turns
        goal = (anchor - math.radians(degrees)) % math.tau
        confirmed, pulses = turn(goal, before, read=read, send=send, allowed=allowed,
                                 deadline=min(finish_by, clock()+1.75), clock=clock)
        turns.append(dict(degrees=degrees, before=before, goal=goal, pulses=pulses,
                          after=confirmed, confirmed=confirmed is not None))
        if confirmed is None or not allowed(confirmed) or clock() >= finish_by:
            return 'facing_turn_unconfirmed', casts, turns
        result = attempt()
    return result, casts, turns
