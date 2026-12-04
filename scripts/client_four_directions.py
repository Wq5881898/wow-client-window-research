"""Four headings only; decisions consume evidence belonging to one cast."""
import math


def wrap(angle):
    return (angle + math.pi) % (2 * math.pi) - math.pi


def outcome(before, now, guid):
    if now['target_guid'] != guid:
        return 'target_changed'
    events = [e for e in now.get('events', [])
              if e['serial'] > before['event_serial']]
    fire = [e for e in events if e['spell'] == 133]
    if any(e['kind'] in (1, 2) for e in fire) or (
            now['cast_started'] > before['cast_started'] and
            now.get('event_spell') == 133):
        return 'started'
    if now['casting']:
        return 'casting'
    reasons = [e['reason'] for e in fire if e['kind'] == 3]
    if now['ui_errors'] > before['ui_errors']:
        reasons.append(now.get('last_error_reason', 0))
    if 5 in reasons:
        return 'facing'
    if 1 in reasons:
        return 'range'
    if 6 in reasons:
        return 'los'
    if reasons or now['cast_failed'] > before['cast_failed']:
        return 'other_failure'
    return 'waiting'


def may_turn(result, turns):
    return result == 'facing' and turns < 3


def clockwise_delta(before, now):
    return wrap(before - now)
