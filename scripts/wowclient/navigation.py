"""Navigation geometry, bounded turning, waypoint following, and verified retreat tracks.

Unifies aspect-ratio-aware map math (`ELWYNN_XY_RATIO = 0.666`), advancing-frame
turn confirmation (`client_facing_cast.turn_and_confirm`), obstacle-aware waypoint
following, and boundary retrace (`boundary_retrace` from `grass_combat_priority.py`).
"""
from dataclasses import dataclass, field
import math
import time

from client_facing_cast import turn_and_confirm
from client_forward_escape import angle_error
from client_four_directions import wrap as wrap_angle
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .constants import (
    DEFAULT_GHOST_Y_RATE,
    DEFAULT_WALK_Y_RATE,
    DUSKWOOD_XY_RATIO,
    ELWYNN_XY_RATIO,
    HASH_EMPTY,
    HASH_SUBZONE_TOWER_OF_AZORA,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_WESTFALL,
    VK_A,
    VK_D,
    VK_SPACE,
    VK_W,
)


def xy(state):
    """Extract normalized `(pos_x, pos_y)` tuple from telemetry state."""
    return (state['pos_x'], state['pos_y'])


def heading_to(origin, goal, xy_ratio=ELWYNN_XY_RATIO):
    """WoW facing angle (CCW from North) pointing from `origin` to `goal`."""
    dx = goal[0] - origin[0]
    dy = goal[1] - origin[1]
    return math.atan2(-dx / xy_ratio, -dy) % math.tau


def forward_vector(facing, xy_ratio=ELWYNN_XY_RATIO):
    """Normalized map `(dx, dy)` step direction for a given WoW facing angle."""
    return (-xy_ratio * math.sin(facing), -math.cos(facing))


def clamp_escape_heading(desired_heading, prev_heading, *, max_turn=math.pi / 2):
    """Clamp `desired_heading` to stay within `+-max_turn` (default 90 deg) of `prev_heading`.

    Prevents an ongoing in-combat escape from reversing (>90 deg) back into the
    pursuer across region switches, retry attempts, or soft-boundary slides.
    """
    if desired_heading is None or prev_heading is None:
        return desired_heading
    delta = angle_error(desired_heading % math.tau, prev_heading % math.tau)
    if abs(delta) <= max_turn:
        return desired_heading % math.tau
    return (prev_heading + math.copysign(max_turn, delta)) % math.tau


def world_dist(a, b, xy_ratio=ELWYNN_XY_RATIO):
    """Aspect-ratio-corrected distance between two normalized map points."""
    return math.hypot((b[0] - a[0]) / xy_ratio, b[1] - a[1])


def project_segment(point, start, end):
    """Project `point` onto segment `start -> end`; returns `(along, cross, length)`."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        return 0.0, math.dist(point, start), 0.0
    ux, uy = dx / length, dy / length
    rx, ry = point[0] - start[0], point[1] - start[1]
    along = rx * ux + ry * uy
    cross = abs(rx * uy - ry * ux)
    return along, cross, length


def signed_offset(point, start, end):
    """Signed lateral offset from directed segment `start -> end`."""
    length = math.dist(start, end)
    if length <= 1e-12:
        return 0.0
    return ((point[1] - start[1]) * (end[0] - start[0])
            - (point[0] - start[0]) * (end[1] - start[1])) / length


def trim_waypoints_from_position(waypoints, position, arrival_radius=0.0005, xy_ratio=ELWYNN_XY_RATIO):
    """Trim already-passed prefix waypoints when resuming mid-route.

    Finds the closest waypoint along the ordered sequence; if the character is
    already near or past that waypoint toward the next one, resumes from the
    forward segment instead of walking backward.
    """
    pts = list(waypoints)
    if len(pts) <= 1:
        return pts
    closest_idx = min(range(len(pts)), key=lambda i: world_dist(position, pts[i], xy_ratio))
    if closest_idx + 1 < len(pts):
        along, _, length = project_segment(position, pts[closest_idx], pts[closest_idx + 1])
        if world_dist(position, pts[closest_idx], xy_ratio) <= arrival_radius or (length > 0 and along > 0):
            return pts[closest_idx + 1:]
    return pts[closest_idx:]


def turn_to(goal_facing, state, *, read, send, allowed,
            tolerance=0.12, timeout=2.0, clock=time.monotonic,
            lease_type=TimedKey):
    """Turn to `goal_facing` and verify actual heading on an advancing post-release frame."""
    return turn_and_confirm(
        goal_facing % math.tau,
        state,
        read=read,
        send=send,
        allowed=allowed,
        deadline=clock() + timeout,
        clock=clock,
        lease_type=lease_type,
        tolerance=tolerance,
    )


@dataclass
class WalkResult:
    reached: bool
    reason: str
    state: dict
    steps: list = field(default_factory=list)
    first_displacement_mono: float = None
    first_displacement_pos: tuple = None
    detours: list = field(default_factory=list)


def walk_to_waypoint(goal, state, *, read, send, allowed,
                     arrival_radius=0.00050, heading_tolerance=0.12,
                     stop_if=None, max_stalls=2, detour_strafe=True,
                     in_bounds=None, exclusion_boxes=(),
                     max_step_s=1.4, timeout=35.0, xy_ratio=ELWYNN_XY_RATIO,
                     ghost=False, clock=time.monotonic, sleep=time.sleep,
                     lease_type=TimedKey):
    """Bounded waypoint follower with live stop predicate and local obstacle detour.

    Parameters
    ----------
    stop_if : callable(state) -> bool, optional
        Evaluated continuously during turns and movement (e.g., stop immediately
        when `corpse_popup_state in (1, 2)`, when `combat` begins, or when a
        valid hunt target is found).
    """
    deadline = clock() + timeout
    rate = DEFAULT_GHOST_Y_RATE if ghost else DEFAULT_WALK_Y_RATE
    origin = xy(state)
    result = WalkResult(reached=False, reason='timeout', state=state)
    stalls = 0
    strafe_side = 0
    last_stall_pos = None

    while clock() < deadline:
        if stop_if is not None and stop_if(state):
            result.reached = True
            result.reason = 'stop_condition'
            result.state = state
            return result
        if not allowed(state):
            result.reason = 'gate_closed'
            result.state = state
            return result
        dist_now = world_dist(xy(state), goal, xy_ratio)
        if dist_now <= arrival_radius:
            result.reached = True
            result.reason = 'arrived'
            result.state = state
            return result

        target_angle = heading_to(xy(state), goal, xy_ratio)
        err = angle_error(target_angle, state['facing'])
        if abs(err) > heading_tolerance:
            confirmed, _ = turn_to(
                target_angle,
                state,
                read=read,
                send=send,
                allowed=lambda s: allowed(s) and not (stop_if and stop_if(s)),
                tolerance=heading_tolerance,
                timeout=min(2.0, max(0.25, deadline - clock())),
                clock=clock,
                lease_type=lease_type,
            )
            state = read()
            result.steps.append(state)
            result.state = state
            if stop_if is not None and stop_if(state):
                result.reached = True
                result.reason = 'stop_condition'
                return result
            if confirmed is None:
                if not allowed(state):
                    result.reason = 'gate_closed'
                    return result
                continue

        start_pos = xy(state)
        dist_now = world_dist(start_pos, goal, xy_ratio)
        step_s = min(max_step_s, max(0.16, (dist_now - arrival_radius * 0.4) / rate), max(0.05, deadline - clock()))
        with lease_type(lambda down: send(VK_W, down), step_s) as lease:
            while not lease.expired.wait(0.035):
                cur = read()
                result.steps.append(cur)
                if (result.first_displacement_mono is None and cur.get('speed')
                        and world_dist(origin, goal, xy_ratio) - world_dist(xy(cur), goal, xy_ratio) > 0.00008):
                    result.first_displacement_mono = clock()
                    result.first_displacement_pos = xy(cur)
                if (not allowed(cur)
                        or (stop_if is not None and stop_if(cur))
                        or world_dist(xy(cur), goal, xy_ratio) <= arrival_radius):
                    break

        sleep(0.08)
        state = read()
        result.steps.append(state)
        result.state = state

        if stop_if is not None and stop_if(state):
            result.reached = True
            result.reason = 'stop_condition'
            return result
        if not allowed(state):
            result.reason = 'gate_closed'
            return result

        moved = world_dist(start_pos, xy(state), xy_ratio)
        goal_progress = dist_now - world_dist(xy(state), goal, xy_ratio)
        expected_move = step_s * rate
        min_step_move = max(0.00008, min(0.00035, expected_move * 0.18))
        stalled_step = (
            moved < min_step_move
            or (step_s >= 0.45 and goal_progress < 0.00020)
        )
        if stalled_step:
            stalls += 1
            if detour_strafe and stalls <= max_stalls:
                from .detour import attempt_detour_unstuck

                pref_side = 'left' if (strafe_side % 2 == 0) else 'right'
                strafe_side += 1
                same_spot = (
                    last_stall_pos is not None
                    and world_dist(start_pos, last_stall_pos, xy_ratio) < 0.0020
                )
                last_stall_pos = start_pos
                det = attempt_detour_unstuck(
                    state,
                    goal=goal,
                    read=read,
                    send=send,
                    allowed=allowed,
                    stop_if=stop_if,
                    in_bounds=in_bounds,
                    exclusion_boxes=exclusion_boxes,
                    xy_ratio=xy_ratio,
                    skip_jump=same_spot,
                    walk_rate=rate,
                    preferred_side=pref_side,
                    arrival_radius=arrival_radius,
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                result.detours.append({k: v for k, v in det.items() if k != 'state'})
                state = det['state']
                result.steps.append(state)
                result.state = state
                if stop_if is not None and stop_if(state):
                    result.reached = True
                    result.reason = 'stop_condition'
                    return result
                if not allowed(state) or det.get('stage') == 'aborted_gate':
                    result.reason = 'gate_closed'
                    return result
                if world_dist(xy(state), goal, xy_ratio) <= arrival_radius:
                    result.reached = True
                    result.reason = 'arrived'
                    return result
                if det['ok']:
                    stalls = 0
                    continue
                if det.get('stage') in ('layer2_failed', 'layer2_bounds_blocked'):
                    result.reason = 'no_progress'
                    return result
                continue
            result.reason = 'no_progress'
            return result
        stalls = 0

    result.state = state
    return result


def follow_waypoints(waypoints, state, *, read, send, allowed,
                     stop_if=None, arrival_radius=0.00050,
                     detour_strafe=True, in_bounds=None, exclusion_boxes=(),
                     ghost=False, total_timeout=120.0, per_leg_timeout=35.0,
                     clock=time.monotonic, sleep=time.sleep, lease_type=TimedKey):
    """Sequentially follow ordered `waypoints`, returning `(ok, reason, last_state, leg_records)`."""
    deadline = clock() + total_timeout
    records = []
    for goal in waypoints:
        if stop_if is not None and stop_if(state):
            return True, 'stop_condition', state, records
        remaining = deadline - clock()
        if remaining <= 0:
            return False, 'total_timeout', state, records
        leg = walk_to_waypoint(
            goal,
            state,
            read=read,
            send=send,
            allowed=allowed,
            arrival_radius=arrival_radius,
            stop_if=stop_if,
            detour_strafe=detour_strafe,
            in_bounds=in_bounds,
            exclusion_boxes=exclusion_boxes,
            timeout=min(per_leg_timeout, remaining),
            ghost=ghost,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        records.append(dict(
            goal=list(goal),
            reached=leg.reached,
            reason=leg.reason,
            steps_count=len(leg.steps),
            first_displacement_mono=leg.first_displacement_mono,
            detours=list(leg.detours),
            after=leg.state,
        ))
        state = leg.state
        if leg.reason == 'stop_condition':
            return True, 'stop_condition', state, records
        if not leg.reached:
            return False, leg.reason, state, records
    return True, 'completed', state, records


def boundary_retrace(escape_record, samples, state, in_bounds):
    """Join recorded boundary/coast frames back to the last in-bounds track (11-28 verified)."""
    elapsed = lambda ms: (ms - escape_record['before']['game_ms']) % (1 << 32)
    boundary = escape_record['boundary_stop']
    stopped = elapsed(boundary['game_ms'])
    identity = lambda s: tuple(s[k] for k in ('player_guid', 'map_id', 'zone_hash', 'subzone_hash'))
    if state['dead'] or identity(state) != identity(boundary):
        return []
    track = {}
    for t in [escape_record['before'], *escape_record.get('motion', ()), boundary, escape_record.get('after')]:
        if t is not None:
            track[elapsed(t['game_ms'])] = t
    for sample in samples:
        t = sample['state'] if 'state' in sample else sample
        time_key = elapsed(t['game_ms'])
        if time_key <= stopped + 650:
            track[time_key] = t

    points = []
    newest = min(stopped + 650, elapsed(state['game_ms']))
    for tick, t in sorted(track.items(), reverse=True):
        if tick > newest:
            continue
        if t['dead'] or identity(t) != identity(boundary):
            break
        if not in_bounds(t) and (tick < stopped or math.dist(xy(t), xy(boundary)) > 0.00085):
            break
        if points and (points[-1][0] - tick > 550 or math.dist(xy(t), xy(points[-1][1])) > 0.0011):
            break
        points.append((tick, t))
    if not points or math.dist(xy(points[0][1]), xy(state)) > 0.00042:
        return []
    path = [points[0][1]]
    for _, t in points[1:]:
        delta = math.dist(xy(t), xy(path[-1]))
        if delta > 0.0011:
            break
        if delta >= 0.00050 or t['game_ms'] == boundary['game_ms'] or (in_bounds(t) and not in_bounds(path[-1])):
            path.append(t)
        if len(path) == 14:
            break
    return path if len(path) >= 3 and in_bounds(path[-1]) else []


def north_east_dry_lane(state):
    """Eastvale dry-land east escape lane verified during 11-28 live recovery."""
    x, y = state['pos_x'], state['pos_y']
    return (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_ELWYNN_FOREST
        and state.get('subzone_hash') == HASH_EMPTY
        and 0.7265 <= x <= 0.7541
        and abs(y - (0.67860 - 0.082 * (x - 0.72677))) <= 0.00095
    )


def north_east_exit_heading(state):
    """Heading east along the verified dry lane when within its western entry."""
    if not north_east_dry_lane(state) or state['pos_x'] > 0.732:
        return None
    return heading_to(xy(state), (0.75375, 0.67639))


def eastvale_safe_escape_bounds(state):
    """Verified Eastvale dry-land envelope for Frost Nova + forward escape.

    Covers the east dry lane (x<=0.7545), Eastvale square (0.718..0.728), and
    the west dry grass corridor (0.670..0.718, y<=0.722). Allows the eastern
    edge of Tower of Azora's subzone label (18920) where it overlaps open dry
    meadow at x~0.688..0.692 while keeping clear of water hazards and far west.
    """
    x, y = state['pos_x'], state['pos_y']
    return (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_ELWYNN_FOREST
        and state.get('subzone_hash') in (HASH_EMPTY, HASH_SUBZONE_TOWER_OF_AZORA)
        and 0.6650 <= x <= 0.7545
        and 0.6700 <= y <= 0.7220
    )


eastvale_safe_escape_bounds.bounds_box = (0.6650, 0.7545, 0.6700, 0.7220)


def eastvale_safe_escape_heading(state):
    """Choose a verified open dry-ground escape heading across Eastvale."""
    if north_east_dry_lane(state) and state['pos_x'] <= 0.732:
        return heading_to(xy(state), (0.75375, 0.67639))
    if state['pos_x'] >= 0.700:
        return heading_to(xy(state), (0.670, 0.716))
    return heading_to(xy(state), (0.722, 0.690))


# Verified Eastvale ghost-to-grass bypass route (12-01, avoids tower/tree/fence at .651,.709).
EASTVALE_GY_TO_GRASS_WAYPOINTS = (
    (0.635, 0.705),
    (0.645, 0.716),
    (0.670, 0.716),
    (0.690, 0.704),
    (0.710, 0.698),
    (0.722, 0.690),
)

# Verified reverse live exit from Eastvale grass back toward the graveyard road.
EASTVALE_GRASS_TO_WEST_EXIT = (
    (0.710, 0.698),
    (0.690, 0.704),
    (0.670, 0.716),
    (0.645, 0.716),
    (0.635, 0.705),
    (0.617, 0.702),
)

# Eastvale meadow -> Goldshire main road return route assembled from verified Elwynn
# road segments (`client_road_routes_v1.json` + 11-18/11-20 fence bypass + 11-20 Goldshire SE road).
# Stays south of Tower of Azora (.684,.713 -> .660,.727) to bypass the steep tower hill at .658,.717.
EASTVALE_TO_GOLDSHIRE_WAYPOINTS = (
    (0.710, 0.698),
    (0.690, 0.704),
    (0.684, 0.713),
    (0.660, 0.727),
    (0.650, 0.730),
    (0.640, 0.732),
    (0.634, 0.728),
    (0.628, 0.729),
    (0.615, 0.729),
    (0.590, 0.722),
    (0.566, 0.714),
    (0.540, 0.730),
    (0.520, 0.733),
    (0.503, 0.728),
    (0.4989, 0.7199),
    (0.491, 0.704),
    (0.483, 0.687),
    (0.480, 0.670),
    (0.465, 0.660),
    (0.450, 0.650),
    (0.448, 0.635),
)


def elwynn_open_road_bounds(state):
    """Broad Elwynn Forest zone guard for road transit escape (allows any Elwynn road subzone)."""
    return (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_ELWYNN_FOREST
    )


def elwynn_or_westfall_bounds(state):
    """Cross-zone Elwynn <-> Westfall <-> Duskwood road transit guard."""
    return (
        state.get('map_id') == 0
        and state.get('zone_hash') in (HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_WESTFALL, HASH_ZONE_DUSKWOOD)
    )


def westfall_open_bounds(state):
    """Broad Westfall zone guard."""
    return (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_WESTFALL
    )


def westfall_plains_escape_bounds(state):
    """Verified open golden plains south of Saldean's Farm & north of Sentinel Hill.

    Strictly excludes the northern high-risk zone (`y < 0.36`, Lv18 Dust Devils /
    Lv14 Harvest Watchers near Saldean's Farm).
    """
    x, y = state['pos_x'], state['pos_y']
    return (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_WESTFALL
        and 0.4950 <= x <= 0.6000
        and 0.3600 <= y <= 0.4860
    )


westfall_plains_escape_bounds.bounds_box = (0.4950, 0.6000, 0.3600, 0.4860)


def westfall_plains_escape_heading(state, *, attempt=0, prev_heading=None):
    """Choose a verified safe escape heading across Westfall plains (never north into y < 0.36).

    - From north/central plains (`y <= 0.435`): flee strictly southward toward the
      verified open southern plains (`y >= 0.460`), cycling south / SW / SE across
      retry attempts so boundary or terrain blocks never trap the character.
    - From southern plains (`y > 0.435`): glide smoothly along the open lateral side
      (`primary_dir`) with `dy_step >= 0.0` and bounded angular fan (never flipping
      180 deg East<->West between consecutive attempts, and never heading north).
    """
    x, y = xy(state)
    if y <= 0.435:
        south_targets = (
            (min(max(x, 0.528), 0.562), 0.464),
            (0.512, 0.460),
            (0.580, 0.460),
        )
        h = heading_to((x, y), south_targets[attempt % len(south_targets)])
        return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)

    primary_dir = -1.0 if x >= 0.545 else 1.0
    phase = attempt % 4
    dy_base = max(0.0, 0.464 - y)
    dy_deep = max(0.012, 0.472 - y) if y < 0.472 else 0.008
    # Four smooth fan headings on the same open hemisphere (max pairwise angle < 70 deg <= 90 deg).
    fan = (
        (primary_dir * 0.060, dy_base),
        (primary_dir * 0.032, dy_deep),
        (primary_dir * 0.060, dy_deep),
        (primary_dir * 0.015, dy_deep),
    )
    dx_step, dy_step = fan[phase]
    goal = (x + dx_step, y + dy_step)
    h = heading_to((x, y), goal)
    return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)


_WESTFALL_CRESCENT_EXCLUSIONS = (
    (0.5780, 0.5860, 0.4440, 0.4560),  # East Hills farmhouse ruin & stone chimney
    (0.5600, 0.5730, 0.4600, 0.4830),  # North-of-Sentinel-Hill ruin building
    (0.5200, 0.5820, 0.5120, 0.5460),  # Sentinel Hill Inn, tower, tent, and east fence
)


def westfall_crescent_escape_bounds(state):
    """Expanded open-field escape bounds for the 300+ yd Westfall East-South Crescent.

    Covers North Plains + East Hills + South-of-Sentinel-Hill open plains while excluding
    northern Saldean's Farm (y < 0.360), western Moonbrook (x < 0.485), deep south,
    and the Sentinel Hill Inn/fence & East Hills farmhouse exclusion boxes.
    """
    x, y = state['pos_x'], state['pos_y']
    if not (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_WESTFALL
        and 0.4850 <= x <= 0.6250
        and 0.3600 <= y <= 0.6350
    ):
        return False
    for ex0, ex1, ey0, ey1 in _WESTFALL_CRESCENT_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return False
    return True


westfall_crescent_escape_bounds.bounds_box = (0.4850, 0.6250, 0.3600, 0.6350)
westfall_crescent_escape_bounds.exclusion_boxes = _WESTFALL_CRESCENT_EXCLUSIONS


def westfall_crescent_escape_heading(state, *, attempt=0, prev_heading=None):
    """Safe disengage heading for the Westfall Crescent, never crossing Sentinel Hill's east fence or Inn."""
    x, y = xy(state)
    # East Hills NE wing near P9 (0.596, 0.440) right east of the farmhouse ruin box (0.578..0.586, 0.444..0.456):
    # NEVER flee straight west into the ruin box; flee North/Northeast or South along open hills.
    if x >= 0.585 and 0.435 <= y <= 0.460:
        p9_targets = (
            (0.5880, 0.4150),
            (0.5950, 0.4760),
            (0.5750, 0.4050),
            (0.6020, 0.4780),
        )
        h = heading_to((x, y), p9_targets[attempt % len(p9_targets)])
    elif y <= 0.460:
        h = westfall_plains_escape_heading(state, attempt=attempt, prev_heading=prev_heading)
    # East Hills corridor (east of Sentinel Hill fence x>=0.582, y<=0.555):
    # NEVER flee west into (0.562, 0.510) which dead-ends into the east wooden fence at (0.5798, 0.5175)!
    elif x >= 0.582 and y <= 0.555:
        east_targets = (
            (0.5920, 0.4550),  # North along open East Hills ridge
            (0.5750, 0.5650),  # South-southwest into open south slope below Sentinel Hill
            (0.5880, 0.4220),  # Further north-east open hills
            (0.6050, 0.5500),  # Southeast open slope
        )
        h = heading_to((x, y), east_targets[attempt % len(east_targets)])
    # South of Sentinel Hill (y > 0.555): flee along open southern plains or west bypass.
    elif y > 0.555:
        south_targets = (
            (0.5350, 0.6000) if x >= 0.545 else (0.5650, 0.5850),
            (0.5150, 0.5550),
            (0.5750, 0.5600),
            (0.5085, 0.5250),
        )
        h = heading_to((x, y), south_targets[attempt % len(south_targets)])
    else:
        # West bypass corridor (x < 0.525, 0.460 < y <= 0.555): flee north/northwest toward open plains.
        west_targets = (
            (0.5120, 0.4950) if y > 0.510 else (0.5300, 0.4720),
            (0.5480, 0.4680),
            (0.5085, 0.5250),
            (0.5540, 0.4280),
        )
        h = heading_to((x, y), west_targets[attempt % len(west_targets)])
    return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)


_WESTFALL_SOUTH_EXCLUSIONS = (
    (0.5200, 0.5820, 0.5120, 0.5460),  # Sentinel Hill Inn, tower, tent, and east fence
    (0.5940, 0.6180, 0.5680, 0.6080),  # Dead Acre farmhouse & stationary Defias Knuckleduster/Highwayman
    (0.5150, 0.5480, 0.6180, 0.6400),  # West Gnoll camp (Riverpaw Bandit/Brute)
    (0.5550, 0.6550, 0.6850, 0.7400),  # Dagger Hills southern Gnoll camp & Riverpaw Mystic casters
)


def westfall_south_escape_bounds(state):
    """Open-field escape bounds for Westfall South (Lv14-18 Harvest Reaper / Great Goretusk / Greater Fleshripper).

    Covers East Hills north retreat runway (y>=0.450), east ridge (x<=0.662 dry land),
    and southern plains strictly north of Dagger Hills Gnoll camp (y<=0.684) and east
    of Moonbrook Defias Pillagers (x>=0.525), while excluding Sentinel Hill east fence,
    Dead Acre Defias cluster, and western/southern Gnoll camps.
    """
    x, y = state['pos_x'], state['pos_y']
    if not (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_WESTFALL
        and 0.5250 <= x <= 0.6620
        and 0.4500 <= y <= 0.6840
    ):
        return False
    for ex0, ex1, ey0, ey1 in _WESTFALL_SOUTH_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return False
    return True


westfall_south_escape_bounds.bounds_box = (0.5250, 0.6620, 0.4500, 0.6840)
westfall_south_escape_bounds.exclusion_boxes = _WESTFALL_SOUTH_EXCLUSIONS


def westfall_south_escape_heading(state, *, attempt=0, prev_heading=None):
    """Choose a safe open-direction disengage heading across Westfall South.

    Never flees west into Sentinel Hill east fence, into Dead Acre Defias, west into
    Moonbrook Pillagers, east into Duskwood border river, or south into Dagger Hills
    Gnoll camp; consecutive retry attempts stay in one open hemisphere and are clamped
    to `<= 90 deg` of `prev_heading` (no reversal).
    """
    x, y = xy(state)
    if y <= 0.555:
        # North/East-of-Sentinel-Hill corridor: flee strictly north into verified open East Hills.
        north_targets = (
            (0.5950, 0.4580),  # N into verified open East Hills anchor
            (0.6150, 0.4700),  # NNE open ridge
            (0.5860, 0.4680),  # NNW east of Sentinel Hill north road
            (0.6250, 0.4900),  # NE open ridge
        )
        h = heading_to((x, y), north_targets[attempt % len(north_targets)])
    elif x >= 0.618 and y <= 0.635:
        # East arm (east of Dead Acre): flee north along wide-open east ridge (clear of river x>0.662).
        east_targets = (
            (0.6300, 0.5200),  # N along open east ridge
            (0.6220, 0.5000),  # NNW toward NE ridge
            (0.6400, 0.5400),  # NNE open slope
            (0.6100, 0.4950),  # NW clearing Dead Acre north
        )
        h = heading_to((x, y), east_targets[attempt % len(east_targets)])
    elif y > 0.635:
        # Southern plains (strictly north of Dagger Hills y>=0.685): NEVER flee south.
        if x >= 0.590:
            se_targets = (
                (0.5680, 0.6380),  # WNW open south-central flats
                (0.5840, 0.6200),  # NW south-west of Dead Acre
                (0.5580, 0.6500),  # W open meadow
                (0.5850, 0.6050),  # NNW west-of-Dead-Acre lane
            )
            h = heading_to((x, y), se_targets[attempt % len(se_targets)])
        else:
            sw_targets = (
                (0.5850, 0.5950),  # NNE up open lane west of Dead Acre
                (0.5840, 0.5660),  # NNE further north
                (0.5760, 0.6120),  # N open meadow (east of west Gnoll camp)
                (0.5900, 0.6250),  # NE open flats
            )
            h = heading_to((x, y), sw_targets[attempt % len(sw_targets)])
    else:
        # West-of-Dead-Acre open lane (x < 0.618, 0.555 < y <= 0.635): flee N/NNE between fence & Dead Acre.
        west_lane_targets = (
            (0.5920, 0.5250),  # NNE clearing Sentinel Hill fence & Dead Acre
            (0.5950, 0.4950),  # NNE straight into open north anchor
            (0.5860, 0.5500),  # N open slope
            (0.6020, 0.5050),  # NE open ridge
        )
        h = heading_to((x, y), west_lane_targets[attempt % len(west_lane_targets)])
    return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)


_DUSKWOOD_NW_EXCLUSIONS = (
    (0.0700, 0.0960, 0.3250, 0.3580),  # Sven's Camp tents, campfire & friendly NPCs
    (0.1550, 0.2050, 0.3000, 0.3650),  # Forlorn Rowe hill & Morbent Fel (Lv32 Elite)
    (0.1340, 0.2750, 0.3450, 0.4950),  # Raven Hill Cemetery & Mor'Ladim (Lv35 Elite) + west slope skeletons
    (0.2080, 0.2340, 0.2450, 0.2730),  # Lupos (Lv23 Rare) west-roam buffer around (0.2198, 0.2609)
    (0.3050, 0.3600, 0.2350, 0.2850),  # Lupos (Lv23 Rare) east patrol buffer
)

# Expanded Duskwood North (The Hushed Bank + The Darkened Bank North-Central, x=0.095..0.422):
# DB-verified Lv19-22 wolf/spider belt with >=69 yd clearance from all Lv24+ & Elite threats.
_DUSKWOOD_NORTH_EXCLUSIONS = (
    (0.0700, 0.0960, 0.3250, 0.3580),  # Sven's Camp tents, campfire & friendly NPCs
    (0.1550, 0.2050, 0.3000, 0.3650),  # Forlorn Rowe hill & Morbent Fel (Lv32 Elite)
    (0.1340, 0.2750, 0.3450, 0.4950),  # Raven Hill Cemetery & Mor'Ladim (Lv30 Elite) + skeletons
    (0.2680, 0.2960, 0.3000, 0.3300),  # Abercrombie's shack & Eliza's tombstone
    (0.2550, 0.4300, 0.3050, 0.5000),  # Black Widow Hatchling (Lv24-25, y>=0.3235) & Twilight Grove wall
)

_DUSKWOOD_NORTH_ESCAPE_POLYGON = (
    (0.0920, 0.2520),  # V0:  NW bank corner (south of northern river)
    (0.1600, 0.2450),  # V1:  NW Darkened Bank ridge
    (0.2600, 0.2450),  # V2:  Mid-north Darkened Bank (south of river)
    (0.3150, 0.2180),  # V3:  North-central slope following river curve NE
    (0.3650, 0.1880),  # V4:  NE-central north edge (strictly south of Elwynn bank y<=0.135)
    (0.4280, 0.1860),  # V5:  Far-east north limit
    (0.4280, 0.2540),  # V6:  Far-east south limit (strictly north of Twilight Grove wall)
    (0.3860, 0.2920),  # V7:  SE-central limit (strictly north of Hatchlings y>=0.3235)
    (0.3420, 0.3040),  # V8:  South of East-central Rabid bench (north of Hatchlings)
    (0.2650, 0.3000),  # V9:  North of Abercrombie shack
    (0.2200, 0.3000),  # V10: North of Raven Hill Cemetery margin
    (0.1480, 0.3000),  # V11: Inner elbow notch (west/north of Forlorn Rowe)
    (0.1335, 0.3450),  # V12: Mid-west east margin (west of Raven Hill Cemetery)
    (0.1335, 0.4480),  # V13: SW-east safe corridor
    (0.0920, 0.4480),  # V14: SW corner
)

# West River <-> Westfall east shore dry-land confirmation thresholds:
# Swimming speed in WoW 3.3.5a is ~4.72 yd/s; dry land running speed is ~7.0 yd/s (>= 6.5).
# On the Westfall east bank (zone_hash=36615), x <= 0.662 is confirmed dry ground west of the river bank.
LAND_RUN_SPEED_MIN = 6.5
WESTFALL_EAST_DRY_LAND_X = 0.662
DUSKWOOD_WEST_RIVER_WATER_X = 0.088
DUSKWOOD_WEST_RIVER_RETURN_X = 0.095
DUSKWOOD_EAST_DRY_LAND_X = 0.100
EAST_HEADING = 1.5 * math.pi


def is_duskwood_east_dry_land(state, *, dry_x=DUSKWOOD_EAST_DRY_LAND_X):
    """True when the character is confirmed back on Duskwood east bank dry land."""
    if state.get('map_id', 0) != 0:
        return False
    if state.get('zone_hash') != HASH_ZONE_DUSKWOOD:
        return False
    if state.get('swimming') or state.get('in_water'):
        return False
    return bool(state.get('pos_x', 0.0) >= dry_x)


def needs_duskwood_east_bank_return(state, *, river_x=DUSKWOOD_WEST_RIVER_RETURN_X,
                                    any_non_duskwood=True):
    """True after Duskwood NW west-river escape when still in river or across in Westfall.

    Triggers when alive, on Eastern Kingdoms (`map_id == 0`), and either:
      - In Duskwood (`zone_hash == 16437`) with `pos_x < river_x` (default `0.095`) or `swimming`/`in_water`, OR
      - Crossed out of Duskwood (e.g. Westfall east bank `zone_hash == 36615`).
    """
    if state.get('dead') or state.get('map_id', 0) != 0:
        return False
    zone = state.get('zone_hash')
    if zone == HASH_ZONE_DUSKWOOD:
        return bool(
            state.get('pos_x', 1.0) < river_x
            or state.get('swimming')
            or state.get('in_water')
        )
    if any_non_duskwood and zone in (HASH_ZONE_WESTFALL, HASH_ZONE_ELWYNN_FOREST):
        return True
    if any_non_duskwood and zone != HASH_ZONE_DUSKWOOD:
        return True
    return False


def _duskwood_east_bank_return_heading(state):
    """Choose east-bank return heading that clears both Sven's Camp tents and the SW mob pack.

    Escapes from the SW bank (`Duskwood y > 0.405` -> `Westfall y > 0.425`) previously swam due
    East straight back into the dense SW riverbank mob pack (`y > 0.41`), triggering repeated
    river-return combat loops. Angling ENE (`EAST_HEADING + delta`, decreasing y) steers the
    crossing into the safe inner loop (`Duskwood y <= 0.39`, south of Sven's Camp `y <= 0.358`).
    """
    zone = state.get('zone_hash')
    y = float(state.get('pos_y', 0.0) or 0.0)
    if zone == HASH_ZONE_WESTFALL:
        if y > 0.435:
            return (EAST_HEADING + 0.52) % math.tau
        if y > 0.415:
            return (EAST_HEADING + 0.32) % math.tau
        return EAST_HEADING
    if zone == HASH_ZONE_DUSKWOOD:
        if y > 0.405:
            return (EAST_HEADING + 0.55) % math.tau
        if y > 0.390:
            return (EAST_HEADING + 0.35) % math.tau
        if 0.322 <= y <= 0.360:
            return (EAST_HEADING - 0.22) % math.tau
    return EAST_HEADING


def swim_to_duskwood_east_bank(runtime, state=None, *,
                               dry_x=DUSKWOOD_EAST_DRY_LAND_X,
                               river_x=DUSKWOOD_WEST_RIVER_RETURN_X,
                               budget_s=45.0,
                               allow_ui_open=False,
                               active_fn=None,
                               lease_type=TimedKey):
    """Swim/walk due East from West River or Westfall east bank back onto Duskwood east dry land.

    Continues due East (`heading = 1.5 * pi`) until `zone_hash == HASH_ZONE_DUSKWOOD` and
    `pos_x >= dry_x` (default `0.100`) and not swimming/in_water. Aborts immediately on combat,
    death, stop, or budget exhaustion; taps Space + slight ESE/ENE nudge if stalled on a bank lip.
    """
    def _active():
        if active_fn is not None:
            return bool(active_fn())
        return bool(getattr(runtime, 'running', True))

    def _read():
        if allow_ui_open:
            try:
                return runtime.read(allow_ui_open=True)
            except TypeError:
                return runtime.read()
        return runtime.read()

    if state is None:
        state = _read()

    start_zone = state.get('zone_hash')
    start_pos = list(xy(state))
    if state.get('dead') or state.get('combat'):
        return dict(
            needed=False,
            arrived=False,
            reason='dead_or_combat',
            start_zone=start_zone,
            start_pos=start_pos,
            end_zone=start_zone,
            end_pos=start_pos,
            elapsed_s=0.0,
            jumps=0,
            after=state,
        )
    if not needs_duskwood_east_bank_return(state, river_x=river_x):
        return dict(
            needed=False,
            arrived=True,
            reason='already_east_bank',
            start_zone=start_zone,
            start_pos=start_pos,
            end_zone=start_zone,
            end_pos=start_pos,
            elapsed_s=0.0,
            jumps=0,
            after=state,
        )

    if hasattr(runtime, 'phase'):
        runtime.phase('river_return_east_bank')
    started = runtime.clock()
    deadline = started + max(1.0, float(budget_s))
    heading_offsets = (0.0, -0.26, 0.26, -0.45, 0.45)
    offset_idx = 0
    jumps = 0
    arrived = False
    reason = 'budget_exhausted'

    while _active() and runtime.clock() < deadline:
        if state.get('dead'):
            reason = 'player_dead'
            break
        if state.get('combat'):
            reason = 'combat_interrupted'
            break
        if is_duskwood_east_dry_land(state, dry_x=dry_x):
            arrived = True
            reason = 'arrived_east_dry_land'
            break

        # Steer clear of both Sven's Camp tents (y in 0.322..0.360) and the SW riverbank mob pack
        # (Westfall y > 0.415 / Duskwood y > 0.390 -> ENE into safe inner loop y <= 0.39).
        base_heading = _duskwood_east_bank_return_heading(state) if offset_idx == 0 else EAST_HEADING
        goal_heading = (base_heading + heading_offsets[offset_idx % len(heading_offsets)]) % math.tau

        if abs(angle_error(goal_heading, state.get('facing', 0.0))) > 0.16:
            confirmed, _ = turn_to(
                goal_heading,
                state,
                read=_read,
                send=runtime.send_key,
                allowed=lambda s: _active() and not s.get('dead') and not s.get('combat') and not s.get('chat_open') and not s.get('game_menu'),
                tolerance=0.16,
                timeout=min(2.0, max(0.3, deadline - runtime.clock())),
                clock=runtime.clock,
                lease_type=lease_type,
            )
            state = confirmed if confirmed is not None else _read()
            if state.get('dead'):
                reason = 'player_dead'
                break
            if state.get('combat'):
                reason = 'combat_interrupted'
                break
            if is_duskwood_east_dry_land(state, dry_x=dry_x):
                arrived = True
                reason = 'arrived_east_dry_land'
                break

        chunk_s = min(3.5, max(0.15, deadline - runtime.clock()))
        anchor_pos = xy(state)
        anchor_zone = state.get('zone_hash')
        anchor_at = runtime.clock()
        stalled = False
        with lease_type(lambda down: runtime.send_key(VK_W, down), chunk_s) as lease:
            while not lease.expired.wait(0.04):
                state = _read()
                if not _active() or state.get('dead') or state.get('combat'):
                    break
                if is_duskwood_east_dry_land(state, dry_x=dry_x):
                    arrived = True
                    reason = 'arrived_east_dry_land'
                    break
                if state.get('zone_hash') != anchor_zone:
                    anchor_zone = state.get('zone_hash')
                    anchor_pos = xy(state)
                    anchor_at = runtime.clock()
                elif (runtime.clock() - anchor_at) >= 1.15:
                    cur_ratio = DUSKWOOD_XY_RATIO if state.get('zone_hash') == HASH_ZONE_DUSKWOOD else ELWYNN_XY_RATIO
                    if world_dist(anchor_pos, xy(state), cur_ratio) < 0.00012:
                        stalled = True
                        break
                    anchor_pos = xy(state)
                    anchor_at = runtime.clock()
        if arrived:
            break
        if state.get('dead'):
            reason = 'player_dead'
            break
        if state.get('combat'):
            reason = 'combat_interrupted'
            break
        if stalled and _active() and runtime.clock() < deadline:
            jumps += 1
            offset_idx += 1
            with lease_type(lambda down: runtime.send_key(VK_SPACE, down), 0.08):
                runtime.sleep(0.08)
            state = _read()

    if not arrived and not state.get('dead') and not state.get('combat') and is_duskwood_east_dry_land(state, dry_x=dry_x):
        arrived = True
        reason = 'arrived_east_dry_land'

    if arrived and _active() and not state.get('dead') and not state.get('combat'):
        settle_end = min(deadline + 0.6, runtime.clock() + 0.5)
        while _active() and state.get('speed', 0.0) > 0 and not state.get('dead') and not state.get('combat') and runtime.clock() < settle_end:
            runtime.sleep(0.03)
            state = _read()

    return dict(
        needed=True,
        arrived=arrived,
        reason=reason,
        start_zone=start_zone,
        start_pos=start_pos,
        end_zone=state.get('zone_hash'),
        end_pos=list(xy(state)),
        elapsed_s=round(runtime.clock() - started, 2),
        jumps=jumps,
        after=state,
    )


def is_westfall_river_dry_land(state, *, min_land_speed=LAND_RUN_SPEED_MIN,
                               dry_x=WESTFALL_EAST_DRY_LAND_X):
    """True when a character who crossed into Westfall (`zone_hash=36615`) is confirmed on dry land.

    Confirms dry ground when either:
      - Normal land running speed has resumed (`speed >= 6.5`), OR
      - Map coordinate has cleared the Westfall east river bank (`pos_x <= 0.662`).
    """
    if state.get('zone_hash') != HASH_ZONE_WESTFALL:
        return False
    if state.get('swimming') or state.get('in_water'):
        return False
    return bool(
        state.get('pos_x', 1.0) <= dry_x
        or state.get('speed', 0.0) >= min_land_speed
    )


def is_in_water(state, *, westfall_dry_x=WESTFALL_EAST_DRY_LAND_X,
                duskwood_river_x=DUSKWOOD_WEST_RIVER_WATER_X):
    """Best-effort telemetry check for whether the character is currently in water/river."""
    if state.get('swimming') or state.get('in_water'):
        return True
    zone = state.get('zone_hash')
    x = state.get('pos_x', 0.5)
    if zone == HASH_ZONE_DUSKWOOD and x < duskwood_river_x:
        return True
    if zone == HASH_ZONE_WESTFALL and x > westfall_dry_x:
        return True
    return False


def duskwood_nw_escape_bounds(state):
    """Open-field escape bounds for Duskwood NW (The Hushed Bank + Darkened Bank west)."""
    x, y = state['pos_x'], state['pos_y']
    if not (
        state.get('map_id') == 0
        and state.get('zone_hash') == HASH_ZONE_DUSKWOOD
        and 0.0920 <= x <= 0.2680
        and 0.2520 <= y <= 0.4480
    ):
        return False
    for ex0, ex1, ey0, ey1 in _DUSKWOOD_NW_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return False
    return True


def _duskwood_nw_hard_danger(state):
    """Fatal hard-danger zones in Duskwood NW escape: Elites/exclusions, north river, far-east cluster.

    Western river crossing (`x < 0.0880`), south road to West Bridge (`y > 0.5050`), and
    adjacent safe zones (`HASH_ZONE_WESTFALL`, `HASH_ZONE_ELWYNN_FOREST`) are explicitly
    ALLOWED as emergency escape and corpse-revive exit corridors.
    """
    if state.get('map_id') != 0:
        return True
    zone = state.get('zone_hash')
    if zone in (HASH_ZONE_WESTFALL, HASH_ZONE_ELWYNN_FOREST):
        return False
    if zone != HASH_ZONE_DUSKWOOD:
        return True
    x, y = state['pos_x'], state['pos_y']
    # Northern Nazferiti River (y < 0.250) and far-east Lupos/Corner-10 dense cluster (x > 0.272).
    if x > 0.2720 or y < 0.2500:
        return True
    for ex0, ex1, ey0, ey1 in _DUSKWOOD_NW_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return True
    return False


def _duskwood_nw_west_river_escape_ok(state, heading):
    """True when fleeing westward into/across West River or pushing ashore in Westfall."""
    if state.get('map_id') != 0:
        return False
    if abs(angle_error(heading % math.tau, math.pi / 2)) > 1.15:
        return False
    zone = state.get('zone_hash')
    if zone == HASH_ZONE_WESTFALL:
        return True
    if zone == HASH_ZONE_DUSKWOOD:
        x, y = state['pos_x'], state['pos_y']
        return x <= 0.1550 and y >= 0.2800 and not _duskwood_nw_hard_danger(state)
    return False


duskwood_nw_escape_bounds.bounds_box = (0.0920, 0.2680, 0.2520, 0.4480)
duskwood_nw_escape_bounds.exclusion_boxes = _DUSKWOOD_NW_EXCLUSIONS
duskwood_nw_escape_bounds.hard_danger_fn = _duskwood_nw_hard_danger
duskwood_nw_escape_bounds.corridor_escape_fn = _duskwood_nw_west_river_escape_ok


def duskwood_nw_safe_start_corridor(state):
    """Safe west-bank / West Bridge logout corridor for direct Duskwood NW patrol entry.

    Allows `patrol` to start directly from safe Duskwood west-bank logout points south of
    `DUSKWOOD_NW_BOX` (`y_max=0.4220`), such as `(0.1209, 0.4255)`, `(0.1226, 0.4437)`, and
    `(0.1060, 0.4400)`, while strictly requiring Duskwood (`map_id=0, zone_hash=16437`),
    containment inside `duskwood_nw_escape_bounds` (`y <= 0.4480`), and clearance from all
    exclusion zones (Raven Hill Cemetery, Forlorn Rowe, Sven's Camp, Lupos).
    """
    return bool(duskwood_nw_escape_bounds(state))


def _nav_point_in_polygon(pt, polygon):
    px, py = pt
    inside = False
    x1, y1 = polygon[-1]
    for x2, y2 in polygon:
        if (y1 > py) != (y2 > py):
            xi = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px <= xi + 1e-9:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def duskwood_north_escape_bounds(state):
    """Open-field escape bounds for expanded Duskwood North (Hushed Bank + Darkened Bank North-Central)."""
    if state.get('map_id') != 0 or state.get('zone_hash') != HASH_ZONE_DUSKWOOD:
        return False
    x, y = state['pos_x'], state['pos_y']
    if not (0.0920 <= x <= 0.4280 and 0.1860 <= y <= 0.4480):
        return False
    for ex0, ex1, ey0, ey1 in _DUSKWOOD_NORTH_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return False
    return _nav_point_in_polygon((x, y), _DUSKWOOD_NORTH_ESCAPE_POLYGON)


def _duskwood_north_hard_danger(state):
    """Fatal hard-danger zones in Duskwood North escape: Elites/Hatchlings/exclusions, north river, east border."""
    if state.get('map_id') != 0:
        return True
    zone = state.get('zone_hash')
    if zone in (HASH_ZONE_WESTFALL, HASH_ZONE_ELWYNN_FOREST):
        return False
    if zone != HASH_ZONE_DUSKWOOD:
        return True
    x, y = state['pos_x'], state['pos_y']
    if x > 0.4320 or y < 0.1820:
        return True
    if x > 0.1400 and y > 0.3050:
        return True
    for ex0, ex1, ey0, ey1 in _DUSKWOOD_NORTH_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return True
    return False


duskwood_north_escape_bounds.bounds_box = (0.0920, 0.4280, 0.1860, 0.4480)
duskwood_north_escape_bounds.exclusion_boxes = _DUSKWOOD_NORTH_EXCLUSIONS
duskwood_north_escape_bounds.hard_danger_fn = _duskwood_north_hard_danger
duskwood_north_escape_bounds.corridor_escape_fn = _duskwood_nw_west_river_escape_ok


def duskwood_north_safe_start_corridor(state):
    """Safe start corridor for expanded Duskwood North patrol entry."""
    return bool(duskwood_north_escape_bounds(state))


def duskwood_north_escape_heading(state, *, attempt=0, prev_heading=None):
    """Emergency escape heading for expanded Duskwood North (x=0.095..0.422).

    - East/north-central Darkened Bank (`x > 0.320`): steer W/WSW along the safe open
      ridge toward `(0.265, 0.265)` — strictly south of Nazferiti River and >=55 yd north
      of Black Widow Hatchlings (`y >= 0.3235`) and Abercrombie's shack (`0.281, 0.315`).
    - Mid-central bridge (`0.205 < x <= 0.320`): steer due West/WSW toward `(0.165, 0.282)`.
    - West arm / NW elbow (`x <= 0.205`) or Westfall: reuse proven `duskwood_nw_escape_heading`.
    """
    if state.get('zone_hash') == HASH_ZONE_WESTFALL:
        return duskwood_nw_escape_heading(state, attempt=attempt, prev_heading=prev_heading)
    x, y = xy(state)
    if x > 0.320:
        east_targets = (
            (0.2650, max(y, 0.2620)),  # WSW along safe open Darkened Bank ridge (dy >= 0)
            (0.2450, max(y, 0.2720)),  # Longer WSW runway clear of Hatchlings & river
            (0.2850, max(y, 0.2580)),  # West-southwest alternate lane
            (0.2200, max(y, 0.2780)),  # Direct west toward NW core
        )
        h = heading_to((x, y), east_targets[attempt % len(east_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
        return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)
    if x > 0.205:
        mid_targets = (
            (0.1650, max(y, 0.2820)),  # West strictly north of Abercrombie & Raven Hill
            (0.1400, max(y, 0.2860)),  # Longer west toward NW elbow
            (0.1140, max(y, 0.2920)),  # West bank runway
            (0.1750, max(y, 0.2860)),  # Alternate WSW lane
        )
        h = heading_to((x, y), mid_targets[attempt % len(mid_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
        return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)
    return duskwood_nw_escape_heading(state, attempt=attempt, prev_heading=prev_heading)


# Verified Raven Hill Cemetery ghost exit route (2026-12-07 live recovery t_4b43f1fffd):
# Graveyard (0.1997, 0.4945) is fenced; sole iron gate is SSW at (0.1920, 0.5140).
# Short <=0.03 legs bypass the large tree at (0.1435, 0.5202) and enter the west bank safely.
DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK = (
    (0.1920, 0.5140),
    (0.1750, 0.5250),
    (0.1550, 0.5220),
    (0.1380, 0.5050),
    (0.1220, 0.4850),
    (0.1180, 0.4450),
    (0.1180, 0.4120),
)

# Verified safe exit route for Duskwood NW corpse recovery:
# North-arm revives route west via the open NW elbow (west of Forlorn Rowe) and then straight west
# into the West River -> Westfall east bank (never running into the SW bank mob pack at 0.106,0.440).
# West-arm revives (`x <= 0.145, y >= 0.285`) go directly due West across the West River into Westfall.
DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS = (
    (0.1140, 0.2920),
    (0.0720, 0.2920),
)


def duskwood_nw_escape_heading(state, *, attempt=0, prev_heading=None):
    """Emergency escape heading for Duskwood NW with direct West-River -> Westfall crossing.

    - Already in Westfall (`zone_hash=36615`): keep heading due West onto dry east bank until clear.
    - West arm (`x <= 0.145, y >= 0.285`): head straight due West (`pi/2 ≈ 1.5708`) into the West
      River and swim across to Westfall east shore (with slight WSW detour around Sven's Camp
      tents at `y in [0.318, 0.362]`).
    - North arm (`x > 0.145`): bypass Lupos south flank / head W/WSW toward NW elbow, never north.
    """
    if state.get('zone_hash') == HASH_ZONE_WESTFALL:
        westfall_shore = (
            math.pi / 2,
            math.pi / 2 + 0.14,
            math.pi / 2 - 0.14,
            math.pi / 2 + 0.24,
        )
        return clamp_escape_heading(
            westfall_shore[attempt % len(westfall_shore)],
            prev_heading,
            max_turn=math.pi / 2,
        )
    x, y = xy(state)
    if x > 0.205 and y <= 0.275:
        # Near/east of Lupos west-roam pocket (0.2198, 0.2609): dip SW to the south flank
        # (y>=0.292) first so escape vectors clear (0.2080..0.2340, 0.2450..0.2730).
        lupos_bypass = (
            (max(0.1800, x - 0.025), 0.2920),  # SW around Lupos west-roam south flank (dy > 0)
            (max(0.1650, x - 0.045), 0.2940),  # WSW along safe bench north of Forlorn Rowe
            (0.1040, 0.2920),                  # Long WSW toward west bank
            (max(0.1950, x - 0.018), 0.2920),  # Steeper SSW drop away from river & Lupos
        )
        h = heading_to((x, y), lupos_bypass[attempt % len(lupos_bypass)], xy_ratio=DUSKWOOD_XY_RATIO)
    elif x > 0.175 and y <= 0.298:
        safe_y = max(y, 0.2860)
        north_targets = (
            (0.1040, safe_y),          # Strictly due West / slight WSW (dy >= 0, NEVER crosses northern river!)
            (0.1040, max(y, 0.3150)),  # WSW along open Hushed Bank west lane
            (0.1140, max(y, 0.3450)),  # SW toward west bank (west of Forlorn Rowe)
            (0.1060, max(y, 0.2950)),  # West-southwest staying strictly south of river
        )
        h = heading_to((x, y), north_targets[attempt % len(north_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
    elif (0.100 <= x < 0.135
            and 0.260 <= y <= 0.425
            and not state.get('swimming')
            and not state.get('in_water')):
        # Near-river dry east bank (x < 0.135, still on dry ground): escape/Blink parallel
        # south-SSW along the open Hushed Bank east shore first to avoid unnecessary river
        # plunges & swim-back overhead; fall back to West River crossing on attempts 2-3 if blocked.
        if 0.3180 <= y <= 0.3620:
            # Clear Sven's Camp tents (0.0700..0.0960, 0.3250..0.3580) on east side first,
            # then fall back to WSW river bypass strictly south of the tents.
            east_bank_or_sven_fallback = (
                math.pi - 0.14,  # Parallel south-SSW along dry east bank (east of Sven's Camp)
                math.pi - 0.34,  # Slightly wider SSW along east bank
                heading_to((x, y), (0.0600, max(y + 0.036, 0.3720)), xy_ratio=DUSKWOOD_XY_RATIO),
                heading_to((x, y), (0.0650, max(y + 0.045, 0.3820)), xy_ratio=DUSKWOOD_XY_RATIO),
            )
            h = east_bank_or_sven_fallback[attempt % len(east_bank_or_sven_fallback)]
        else:
            east_bank_or_river_fallback = (
                math.pi - 0.14,       # Parallel south-SSW along dry east bank (stays dry, vx<0, vy>0)
                math.pi - 0.34,       # SSW along east bank (sidestep obstacles, stays dry)
                math.pi / 2 + 0.35,   # WSW fallback toward West River if east bank blocked
                math.pi / 2,          # Direct due West into West River fallback
            )
            h = east_bank_or_river_fallback[attempt % len(east_bank_or_river_fallback)]
    elif x <= 0.145 and y >= 0.285:
        # West arm: rush straight West into the West River and swim across to Westfall east shore!
        if 0.3180 <= y <= 0.3620:
            # Clear Sven's Camp tents (0.0700..0.0960, 0.3250..0.3580) via WSW into the river
            # (strictly dy >= 0 so escape headings NEVER tilt north).
            sven_bypass = (
                heading_to((x, y), (0.0600, max(y + 0.036, 0.3720)), xy_ratio=DUSKWOOD_XY_RATIO),
                heading_to((x, y), (0.0650, max(y + 0.045, 0.3820)), xy_ratio=DUSKWOOD_XY_RATIO),
                heading_to((x, y), (0.0680, max(y + 0.050, 0.3900)), xy_ratio=DUSKWOOD_XY_RATIO),
                heading_to((x, y), (0.0600, max(y + 0.055, 0.3950)), xy_ratio=DUSKWOOD_XY_RATIO),
            )
            h = sven_bypass[attempt % len(sven_bypass)]
        else:
            west_river_headings = (
                math.pi / 2,
                math.pi / 2 + 0.12,
                math.pi / 2 + 0.22,
                math.pi / 2 + 0.30,
            )
            h = west_river_headings[attempt % len(west_river_headings)]
    elif x > 0.145 and y <= 0.298:
        elbow_targets = (
            (0.0850, max(y + 0.015, 0.2950)),  # WSW straight across NW elbow toward West River
            (0.1100, 0.3750),                  # Long SW runway down open Hushed Bank (west of Forlorn Rowe)
            (0.1040, max(y, 0.3150)),          # WSW open grass
            (0.1040, max(y, 0.2920)),          # Due West fallback
        )
        h = heading_to((x, y), elbow_targets[attempt % len(elbow_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
    else:
        # Fallback (e.g. NW corner y < 0.285 or east of west arm): head W/WSW toward West River.
        fallback_targets = (
            (0.0720, max(y + 0.012, 0.2920)),
            (0.0720, max(y + 0.025, 0.3050)),
            (0.0850, max(y + 0.020, 0.2950)),
            (0.0720, max(y + 0.035, 0.3150)),
        )
        h = heading_to((x, y), fallback_targets[attempt % len(fallback_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
    return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)


# Verified Goldshire town service routes (from 11-17/11-18/11-19 live trajectories in Elwynn Forest).
# Split outdoor approach from strict indoor doorway/staircase segments so 2D trimming never cuts walls/floors.
# Blacksmith doorway is on the southwest face (route_0.41_0.657 + route_door3: .4101,.6571 -> .4122,.6596 -> .4128,.6584 -> .4140,.6572).
GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH = (
    (0.448, 0.635),
    (0.447, 0.641),
    (0.430, 0.650),
    (0.425, 0.650),
    (0.425, 0.665),
    (0.4165, 0.6635),
    (0.4126, 0.6617),
    (0.4116, 0.6603),
    (0.4108, 0.6578),
    (0.4101, 0.6571),
)

GOLDSHIRE_BLACKSMITH_DOOR_IN = (
    (0.4109, 0.6581),
    (0.4117, 0.6591),
    (0.4122, 0.6596),
    (0.4128, 0.6584),
    (0.4140, 0.6572),
)

GOLDSHIRE_ROAD_TO_BLACKSMITH = GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH + GOLDSHIRE_BLACKSMITH_DOOR_IN

GOLDSHIRE_BLACKSMITH_TO_ROAD = (
    (0.4128, 0.6584),
    (0.4122, 0.6596),
    (0.4114, 0.6588),
    (0.4101, 0.6571),
    (0.4116, 0.6603),
    (0.4126, 0.6617),
    (0.4165, 0.6635),
    (0.425, 0.665),
    (0.425, 0.650),
    (0.430, 0.650),
)

# Verified Lion's Pride Inn outdoor approach + strict indoor staircase to Mage Trainer Zaldimar Wefhellt.
GOLDSHIRE_ROAD_TO_INN_DOOR = (
    (0.448, 0.635),
    (0.447, 0.641),
    (0.430, 0.650),
    (0.428, 0.657),
    (0.4320, 0.6570),
    (0.4320, 0.6592),
    (0.4320, 0.6606),
)

GOLDSHIRE_INN_STAIRS_UP = (
    (0.4334, 0.66088),
    (0.43346, 0.65968),
    (0.4348, 0.6598),
    (0.4348, 0.6635),
    (0.4389, 0.66394),
    (0.43896, 0.66165),
    (0.43479, 0.66123),
    (0.43471, 0.66259),
    (0.43267, 0.66236),
)

GOLDSHIRE_ROAD_TO_INN_TRAINER = GOLDSHIRE_ROAD_TO_INN_DOOR + GOLDSHIRE_INN_STAIRS_UP

# Resume path from the mid-staircase landing up to Mage Trainer Zaldimar Wefhellt.
GOLDSHIRE_INN_LANDING_TO_TRAINER = (
    (0.43895, 0.66415),
    (0.43896, 0.66165),
    (0.43479, 0.66123),
    (0.43471, 0.66259),
    (0.43267, 0.66236),
)

# Verified exit from upstairs bedroom back down the staircase to Goldshire main road.
# Keeps south-center on the landing (.43895,.66425) and mid-stair (.4368,.6640) to clear the north rail post.
GOLDSHIRE_INN_TRAINER_TO_ROAD = (
    (0.43471, 0.66259),
    (0.43479, 0.66123),
    (0.4355, 0.6616),
    (0.43896, 0.66165),
    (0.43895, 0.66425),
    (0.4368, 0.6640),
    (0.4342, 0.6635),
    (0.43421, 0.65953),
    (0.43346, 0.65968),
    (0.4334, 0.66088),
    (0.4320, 0.6606),
    (0.4320, 0.6570),
    (0.428, 0.657),
    (0.430, 0.650),
)

# Verified Lion's Pride Inn ground-floor indoor path from doorway to Innkeeper Farley
# (world (-9462.66, 16.1915, 57.0459) -> Elwynn map (0.43771, 0.65779), facing South behind bar).
GOLDSHIRE_INN_DOOR_TO_FARLEY = (
    (0.4334, 0.66088),
    (0.43346, 0.65968),
    (0.4348, 0.6598),
    (0.4363, 0.6595),
)

GOLDSHIRE_ROAD_TO_INN_FARLEY = GOLDSHIRE_ROAD_TO_INN_DOOR + GOLDSHIRE_INN_DOOR_TO_FARLEY

GOLDSHIRE_INN_FARLEY_TO_ROAD = (
    (0.4363, 0.6595),
    (0.4348, 0.6598),
    (0.43346, 0.65968),
    (0.4334, 0.66088),
    (0.4320, 0.6606),
    (0.4320, 0.6570),
    (0.428, 0.657),
    (0.430, 0.650),
)

# Verified outdoor vendor route (Tharynn Bouden at .4191, .6710).
GOLDSHIRE_ROAD_TO_THARYNN = (
    (0.448, 0.635),
    (0.447, 0.641),
    (0.430, 0.650),
    (0.428, 0.661),
    (0.428, 0.669),
    (0.421, 0.670),
    (0.4191, 0.6710),
)

GOLDSHIRE_THARYNN_TO_ROAD = (
    (0.421, 0.670),
    (0.428, 0.669),
    (0.428, 0.661),
    (0.430, 0.650),
)
