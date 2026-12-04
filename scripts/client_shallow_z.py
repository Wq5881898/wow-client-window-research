"""Bounded shallow-Z search for an existing owner; no desktop or network entry point."""
import math
import time
from dataclasses import dataclass

from client_forward_escape import angle_error
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey


@dataclass(frozen=True)
class WalkedStrip:
    start: tuple
    end: tuple
    half_width: float  # independently verified dry/open width, not a centerline tolerance
    map_id: int = 0

    def axes(self, s):
        dx, dy = (b-a for a, b in zip(self.start, self.end))
        length = math.hypot(dx, dy)
        x, y = s['pos_x']-self.start[0], s['pos_y']-self.start[1]
        return length, (x*dx+y*dy)/length, (y*dx-x*dy)/length, math.atan2(-dx, -dy)


def eligible(s):
    return (s['target_exists'] and s['target_attackable'] and not s['target_dead']
            and s['target_guid'] not in ('', '0x0000000000000000')
            and s['target_name_hash'] == 3075 and s['target_class'] == 1
            and 7 <= s['target_level'] <= 9 and 0 < s['target_max_health'] <= 180
            and s['spell_range'] == 1)


def window(strip, *, visible_wolf, read, send, hold, tap,
           running, fight, escape, report, seconds=30, clock=time.monotonic,
           lease_factory=TimedKey):
    """read/send must be the owner's fresh-frame and foreground-gated callbacks.

    One window; the owner must stop after a failed window and certify any next strip.
    Escape is the owner's existing combat recovery (including its moving Nova).
    """
    margin = .00020
    if not (visible_wolf and strip.half_width >= 2*margin
            and math.dist(strip.start, strip.end) >= .002 and 0 < seconds <= 30):
        return 'not_admitted'
    deadline = clock()+seconds
    last_tab = -math.inf
    report.update(tabs=[], path=[], gains=[])

    def check(s):
        if s['dead']:
            return 'dead'
        if s['combat']:
            return 'combat'
        if not running() or clock() >= deadline or s['chat_open'] or s['game_menu']:
            return 'stop'
        length, along, cross, _ = strip.axes(s)
        if (s['map_id'] != strip.map_id or not 0 <= along < length-margin
                or not abs(cross) < strip.half_width-margin):
            return 'boundary'
        return None

    def ready(s):
        return s['health']*100 >= 95*s['max_health'] and s['power'] >= 300

    def token(s):
        return s['sequence'], s['game_ms']

    s = read()
    while True:
        reason = check(s)
        if reason == 'combat':
            escape('shallow_z_incidental_combat')
        if reason or not ready(s):
            return reason or 'not_ready'
        if abs(angle_error(strip.axes(s)[3], s['facing'])) > .48:
            return 'bad_start_heading'
        candidate = None
        pending = None
        motion = (clock(), s['pos_x'], s['pos_y'])
        remaining = deadline-clock()
        if remaining <= 0:
            return 'stop'
        with lease_factory(lambda down: send(0x57, down), remaining) as lease:
            while not lease.expired.wait(.06):
                s = read()
                report['path'].append(s)
                reason = check(s)
                if reason:
                    break
                length, along, cross, heading = strip.axes(s)
                if clock()-motion[0] >= .8:
                    if math.dist(motion[1:], (s['pos_x'], s['pos_y'])) < .00006:
                        reason = 'no_displacement'
                        break
                    motion = (clock(), s['pos_x'], s['pos_y'])
                if pending is not None and FrameGuard.advances(pending['before'], token(s)):
                    if 'selection' not in pending:
                        pending['selection'] = s
                    elif FrameGuard.advances(token(pending['selection']), token(s)):
                        first = pending['selection']
                        if (first['speed'] > 0 and s['speed'] > 0 and ready(s)
                                and eligible(first) and eligible(s)
                                and s['target_guid'] == first['target_guid']):
                            candidate = s
                            break
                        pending = None
                if pending is None and s['speed'] > 0 and clock()-last_tab >= .8:
                    tap(9)
                    last_tab = clock()
                    pending = dict(at=last_tab, before=token(s), speed=s['speed'])
                    report['tabs'].append(pending)
                # Point alternately across the centerline; steer inward near either edge.
                offset = .18 if along < length/3 or along >= 2*length/3 else -.18
                if abs(cross) > (strip.half_width-margin)*.60:
                    offset = math.copysign(.18, cross)
                error = angle_error(heading+offset, s['facing'])
                if abs(error) > .07:
                    hold(0x25 if error > 0 else 0x27, min(.09, abs(error)/3.2))
        s = read()  # W is up; recheck combat and target before delegating.
        post = check(s)
        if post == 'combat' or reason == 'combat':
            if post == 'combat':
                escape('shallow_z_incidental_combat')
            return 'combat'
        if reason or post or candidate is None:
            return reason or post or 'window_end'
        recheck_end = min(deadline, clock()+.45)
        while True:
            if not ready(s) or not eligible(s) or s['target_guid'] != candidate['target_guid']:
                return 'pull_recheck_failed'
            if FrameGuard.advances(token(candidate), token(s)) and s['speed'] == 0:
                break
            if clock() >= recheck_end:
                return 'pull_recheck_failed'
            s = read()
            post = check(s)
            if post == 'combat':
                escape('shallow_z_combat_during_recheck')
            if post:
                return post
        before = (s['level'], s['xp'])
        fight()
        s = read()
        if s['combat'] and not s['dead']:
            escape('shallow_z_combat_after_fight')
            return 'combat'
        if s['dead'] or (s['level'], s['xp']) <= before:
            return 'fight_not_verified'
        report['gains'].append(dict(before=before, after=s))
