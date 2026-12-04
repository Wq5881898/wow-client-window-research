"""Keep recovery ownership until a fresh observation confirms combat ended.

This is a supervised Northshire fallback, not a general escape planner.
The finish action is restricted to the already selected, low-health GUID.
"""
import math
import time


def finish_candidate(state, guid):
    return (not state['dead'] and state['combat']
            and state['health'] >= state['max_health'] * .45
            and state.get('target_guid') == guid
            and state.get('target_attackable')
            and not state.get('target_dead')
            and 0 < state.get('target_health', 0) <= 25
            and state.get('spell_range') == 1
            and state.get('spell_learned'))


def resolve_combat(reader, fire, hold, *, clock=time.monotonic,
                   sleep=time.sleep, timeout=90):
    """Finish a nearly dead bound target, else follow a local escape corridor.

    Callbacks use external input only. Every input requires advancing telemetry;
    exceptions propagate as unresolved, never as a recovered/kill verdict.
    """
    initial = reader()
    guid = initial.get('target_guid')
    previous = None
    deadline = clock() + timeout
    quiet_since = None
    trace = []
    while clock() < deadline:
        s = reader()
        trace.append(s)
        if s['dead']:
            return {'resolved': False, 'reason': 'player_dead', 'samples': trace}
        token = (s['sequence'], s['game_ms'])
        if token == previous:
            raise ValueError('recovery telemetry stopped advancing')
        previous = token
        if not s['combat']:
            if quiet_since is None:
                quiet_since = clock()
            if clock() - quiet_since >= 5:
                return {'resolved': True, 'reason': 'alive_out_of_combat',
                        'samples': trace}
            sleep(.4)
            continue
        quiet_since = None
        if finish_candidate(s, guid) and clock() < deadline - timeout + 25:
            if not s['casting']:
                fire()
            sleep(.5)
            continue
        # Only this recorded outdoor corridor has an escape destination.
        x, y = s['pos_x'], s['pos_y']
        if not (.46 <= x <= .51 and .34 <= y <= .42):
            raise ValueError('no validated recovery corridor for this position')
        tx, ty = (.478, .400) if y < .398 else (.478, .419)
        angle = (math.atan2(-(tx-x), -(ty-y)) - s['facing'] + math.pi) % (2*math.pi) - math.pi
        if abs(angle) > .15:
            hold(0x25 if angle > 0 else 0x27, min(.45, abs(angle)/2.66))
        else:
            hold(0x57, .6)
        sleep(.4)
    return {'resolved': False, 'reason': 'recovery_budget', 'samples': trace}
