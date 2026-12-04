"""Bounded, sampled retreat along explicitly supplied return waypoints."""
import math
import time
from client_timed_key import TimedKey


def retreat_route(read, forward, turn, waypoints, *, turn_rate,
                  clock=time.monotonic, sleep=time.sleep, timeout=25):
    """Keep forward held across samples; release before sharp turns or exit.

    Arrival while pursued is an unresolved result, not a recovery verdict.
    The caller owns any subsequent recovery or handoff.
    """
    points = iter(waypoints)
    point = next(points, None)
    start = clock()
    anchor = None
    progress_at = start
    quiet_since = None
    moving = False
    samples = []
    token = None
    fresh_at = start
    reason = 'timeout'
    lease = TimedKey(forward, timeout, press=False)
    lease.__enter__()
    # The safety lease releases at timeout even if read() blocks. Route
    # decisions below still own early releases and re-presses.
    forward = lease.set
    try:
        while clock() - start < timeout:
            s = read()
            if lease.expired.is_set():
                reason = 'key_deadline'
                break
            now = clock()
            samples.append(s)
            current_token = (s['sequence'], s['game_ms'])
            if current_token == token:
                if now - fresh_at >= 1:
                    reason = 'stale_telemetry'
                    break
                sleep(.05)
                continue
            token, fresh_at = current_token, now
            if s['dead'] or s['health'] <= 0:
                reason = 'dead'
                break
            if not s['combat']:
                if moving:
                    forward(False)
                    moving = False
                if s['speed'] != 0:
                    quiet_since = None
                elif quiet_since is None:
                    quiet_since = now
                if quiet_since is not None and now - quiet_since >= 5:
                    reason = 'quiet'
                    break
                sleep(.2)
                continue
            quiet_since = None
            pos = s['pos_x'], s['pos_y']
            if anchor is None or math.dist(pos, anchor) >= .0003:
                anchor, progress_at = pos, now
            elif now - progress_at >= 4:
                reason = 'no_progress'
                break
            while point is not None and math.dist(pos, point) < .001:
                point = next(points, None)
            if point is None:
                reason = 'route_exhausted_in_combat'
                break
            dx, dy = point[0] - pos[0], point[1] - pos[1]
            error = (math.atan2(-dx, -dy) - s['facing'] + math.pi) % (2 * math.pi) - math.pi
            if abs(error) > .3:
                if moving:
                    forward(False)
                    moving = False
                turn(error > 0, min(.5, abs(error) / turn_rate))
            elif not moving:
                moving = True
                forward(True)
            sleep(.05)
    finally:
        if moving:
            forward(False)
        lease.__exit__(None, None, None)
    return {'resolved': reason == 'quiet', 'reason': reason, 'samples': samples}


def retreat_with_handoff(read, forward, turn, waypoints, *, handoff, **options):
    """Unresolved retreat synchronously transfers ownership to its caller.

    A missing/failed handoff is never converted into a recovered verdict.
    The callback must retain control or arrange an explicit supervised owner.
    """
    try:
        result = retreat_route(read, forward, turn, waypoints, **options)
    except Exception as exc:
        result = {'resolved': False, 'reason': 'retreat_exception',
                  'error': repr(exc), 'samples': []}
    if not result['resolved']:
        result['handoff'] = handoff(result)
    return result
