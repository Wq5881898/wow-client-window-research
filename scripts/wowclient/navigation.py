"""Navigation geometry, bounded turning, waypoint following, and verified retreat tracks.

Unifies aspect-ratio-aware map math (`ELWYNN_XY_RATIO = 0.666`), advancing-frame
turn confirmation (`client_facing_cast.turn_and_confirm`), obstacle-aware waypoint
following, and boundary retrace (`boundary_retrace` from `grass_combat_priority.py`).
"""
from dataclasses import dataclass, field
import math
import time

from client_forward_escape import angle_error
from client_four_directions import wrap as wrap_angle
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .turning import turn_and_confirm_pluggable as turn_and_confirm

from .config import RetreatPolicyConfig
from .constants import (
    DEFAULT_GHOST_Y_RATE,
    DEFAULT_WALK_Y_RATE,
    DUSKWOOD_XY_RATIO,
    ELWYNN_XY_RATIO,
    HASH_EMPTY,
    HASH_SUBZONE_TOWER_OF_AZORA,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_IRONFORGE,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    VK_A,
    VK_D,
    VK_LEFT,
    VK_RIGHT,
    VK_S,
    VK_SPACE,
    VK_W,
    WETLANDS_XY_RATIO,
    zone_xy_ratio,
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


def _should_advance_downstream(cur_xy, goal, downstream_goals, xy_ratio):
    """Return True if `cur_xy` has already bypassed `goal` toward a downstream waypoint.

    Prevents 180-degree backtracking after clearing a tree/obstacle around an
    intermediate waypoint.
    """
    if not downstream_goals:
        return False
    d_goal = world_dist(cur_xy, goal, xy_ratio)
    best_down_dist = min(world_dist(cur_xy, dg, xy_ratio) for dg in downstream_goals)
    if best_down_dist + 0.0002 < d_goal:
        return True
    dg0 = downstream_goals[0]
    d_cur_dg0 = world_dist(cur_xy, dg0, xy_ratio)
    d_goal_dg0 = world_dist(goal, dg0, xy_ratio)
    if d_goal > 1e-6 and d_cur_dg0 > 1e-6 and d_cur_dg0 < d_goal_dg0:
        h_goal = heading_to(cur_xy, goal, xy_ratio)
        h_dg0 = heading_to(cur_xy, dg0, xy_ratio)
        if abs(angle_error(h_goal, h_dg0)) > 1.85:
            return True
    return False


def is_submerged_or_drowning(state, prev_state=None):
    """Return True when the player is submerged / showing Breath bar or taking drowning ticks (HR-031)."""
    if not isinstance(state, dict) or state.get('dead'):
        return False
    if state.get('water_breath_active'):
        return True
    # Zero-reload fallback: out-of-combat sudden non-combat HP loss (~10-25% max HP drowning tick)
    # while moving at swim speed (<= 5.5 yd/s) or stationary underwater.
    if isinstance(prev_state, dict) and not state.get('combat') and not prev_state.get('combat'):
        max_hp = int(state.get('max_health') or 0)
        hp_now = int(state.get('health') or 0)
        hp_prev = int(prev_state.get('health') or 0)
        speed = float(state.get('speed') or 0.0)
        if max_hp > 0 and hp_now > 0 and hp_prev > hp_now:
            drop = hp_prev - hp_now
            if drop >= max(30, int(max_hp * 0.08)) and speed <= 5.5:
                return True
    return False


def surface_and_escape_water(
    state,
    *,
    read,
    send,
    allowed,
    nav3d=None,
    zone_hash=None,
    xy_ratio=ELWYNN_XY_RATIO,
    surface_burst_s=1.6,
    max_surface_bursts=4,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Emergency anti-drowning recovery (HR-031): hold Space to surface FIRST, then 3D shore escape."""
    rec = dict(
        triggered=True,
        surfaced=False,
        surface_bursts=0,
        shore_escape=None,
        state=state,
    )
    cur = state
    for burst in range(1, max(1, int(max_surface_bursts)) + 1):
        if not allowed(cur) or cur.get('dead'):
            rec['state'] = cur
            return rec
        rec['surface_bursts'] = burst
        with lease_type(lambda down: send(VK_SPACE, down), float(surface_burst_s)) as lease:
            while not lease.expired.wait(0.05):
                cur = read()
                if not allowed(cur) or cur.get('dead'):
                    rec['state'] = cur
                    return rec
                if cur.get('water_breath_telemetry') and not cur.get('water_breath_active'):
                    rec['surfaced'] = True
                    break
        sleep(0.10)
        cur = read()
        rec['state'] = cur
        if cur.get('dead'):
            return rec
        if not cur.get('water_breath_active'):
            rec['surfaced'] = True
            break

    # Step 2: once surfaced, attempt 3D Detour shore-escape onto dry ground if nav3d is available.
    eff_zone = zone_hash if zone_hash is not None else cur.get('zone_hash')
    if nav3d is not None and eff_zone is not None and getattr(nav3d, 'available', lambda: False)() and hasattr(nav3d, 'find_3d_shore_escape_norm'):
        plan = nav3d.find_3d_shore_escape_norm(xy(cur), eff_zone)
        rec['shore_escape'] = {k: v for k, v in plan.items() if k != 'waypoints_norm'}
        for _refresh_i in range(12):
            try:
                cur = read()
                break
            except RuntimeError as _exc:
                if str(_exc) not in ('waiting for advancing game frames', 'capture interrupted'):
                    raise
                sleep(0.06)
        if plan.get('ok') and plan.get('waypoints_norm'):
            for swp in list(plan['waypoints_norm'])[:8]:
                if not allowed(cur) or cur.get('dead'):
                    break
                step_res = walk_to_waypoint(
                    swp,
                    cur,
                    read=read,
                    send=send,
                    allowed=allowed,
                    arrival_radius=0.0012,
                    max_stalls=1,
                    detour_strafe=False,
                    nav3d=None,
                    max_step_s=0.85,
                    timeout=10.0,
                    xy_ratio=xy_ratio,
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                cur = step_res.state
                rec['state'] = cur
                if not step_res.reached:
                    break
    return rec


def _attempt_narrow_backoff_detour3d(
    state,
    goal,
    *,
    nav3d,
    eff_zone,
    downstream_goals,
    read,
    send,
    allowed,
    stop_if,
    in_bounds,
    exclusion_boxes,
    arrival_radius,
    heading_tolerance,
    max_step_s,
    deadline,
    xy_ratio,
    rate,
    ghost,
    clock,
    sleep,
    lease_type,
    trigger_reason,
):
    """Bounded narrow-doorway/bridge unstuck: verify safe space behind -> VK_S backoff -> Detour3D replan.

    Prevents deadlocks when pressed flush against a gate wall, stone bridge pillar, or inn
    doorframe where left/right lateral strafe probes both hit walls/ledges (`layer2_bounds_blocked`)
    or when `detour_strafe=False` in an indoor doorway.

    Safety invariants:
      - Never backs off if the space behind exits `in_bounds`, enters `exclusion_boxes`, or fails
        `nav3d.probe_lateral_safety_norm` (cliff/ledge drop-off protection).
      - Strictly bounded to a single short `VK_S` backoff (`0.55s` or `0.35s`) followed by a
        3D Detour replan toward `goal` or the next reachable downstream waypoint (`downstream_goals[:3]`).
    """
    from .detour import _point_in_exclusion_boxes, _state_with_xy

    origin_xy = xy(state)
    replan_fn = getattr(nav3d, 'replan_unstuck_norm', None)
    if nav3d is None or not callable(replan_fn):
        return dict(
            ok=False,
            stage='narrow_backoff_detour3d',
            trigger=trigger_reason,
            reason='nav3d_unavailable',
            state=state,
        )

    probe_fn = (
        getattr(nav3d, 'probe_lateral_safety_norm', None)
        if (eff_zone is not None and getattr(nav3d, 'available', lambda: False)())
        else None
    )
    back_heading = (float(state.get('facing', 0.0)) + math.pi) % math.tau
    fx, fy = forward_vector(back_heading, xy_ratio)

    chosen_back_s = None
    last_block_reason = 'no_safe_backoff'
    for cand_s in (0.55, 0.35):
        if clock() + cand_s >= deadline:
            last_block_reason = 'timeout'
            continue
        est_dist = cand_s * rate * 0.65
        back_pt = (origin_xy[0] + fx * est_dist * xy_ratio, origin_xy[1] + fy * est_dist)
        if exclusion_boxes and _point_in_exclusion_boxes(back_pt, exclusion_boxes):
            last_block_reason = 'exclusion_box'
            continue
        if in_bounds is not None and not in_bounds(_state_with_xy(state, back_pt)):
            last_block_reason = 'out_of_bounds'
            continue
        if callable(probe_fn):
            try:
                p3d = probe_fn(origin_xy, back_pt, eff_zone, max_drop_yd=2.5)
            except Exception:
                p3d = dict(safe=True, reason='probe_exception')
            if isinstance(p3d, dict) and not p3d.get('safe', True):
                last_block_reason = str(p3d.get('reason') or '3d_unsafe')
                continue
        chosen_back_s = cand_s
        break

    if chosen_back_s is None:
        return dict(
            ok=False,
            stage='narrow_backoff_detour3d',
            trigger=trigger_reason,
            reason='backoff_blocked:' + last_block_reason,
            backoff_blocked_reason=last_block_reason,
            state=state,
        )

    cur_state = state
    aborted_gate = False
    stopped_cond = False
    with lease_type(lambda down: send(VK_S, down), chosen_back_s) as lease:
        while not lease.expired.wait(0.04):
            cur_state = read()
            if stop_if is not None and stop_if(cur_state):
                stopped_cond = True
                break
            if not allowed(cur_state):
                aborted_gate = True
                break
            if in_bounds is not None and not in_bounds(cur_state):
                break
            if clock() >= deadline:
                break
    for _ri in range(6):
        try:
            cur_state = read()
            break
        except RuntimeError:
            sleep(0.05)

    if stopped_cond or (stop_if is not None and stop_if(cur_state)):
        return dict(
            ok=True,
            stage='narrow_backoff_detour3d',
            trigger=trigger_reason,
            reason='stop_condition',
            backed_s=chosen_back_s,
            state=cur_state,
        )
    if aborted_gate or not allowed(cur_state):
        return dict(
            ok=False,
            stage='narrow_backoff_detour3d',
            trigger=trigger_reason,
            reason='gate_closed',
            backed_s=chosen_back_s,
            state=cur_state,
        )

    after_back = xy(cur_state)
    backed_moved = world_dist(origin_xy, after_back, xy_ratio)

    targets = [('goal', None, goal)]
    for dg_i, dg in enumerate(tuple(downstream_goals)[:3]):
        targets.append(('downstream', dg_i, dg))

    sub_max_step_s = min(float(max_step_s), 0.85)
    attempts = []
    for tgt_kind, dg_idx, tgt_xy in targets:
        if clock() >= deadline or not allowed(cur_state):
            break
        replan = replan_fn(after_back, tgt_xy, eff_zone)
        for _ri in range(6):
            try:
                cur_state = read()
                break
            except RuntimeError:
                sleep(0.05)
        if not (isinstance(replan, dict) and replan.get('ok') and replan.get('waypoints_norm')):
            attempts.append(dict(target=tgt_kind, downstream_idx=dg_idx, replan_ok=False, reason=(replan.get('reason') if isinstance(replan, dict) else 'invalid')))
            continue

        sub_wps = list(replan['waypoints_norm'])[:12]
        sub_origin = xy(cur_state)
        sub_reached_all = True
        for swp in sub_wps:
            if clock() >= deadline or not allowed(cur_state) or (stop_if is not None and stop_if(cur_state)):
                sub_reached_all = False
                break
            sub_res = walk_to_waypoint(
                swp,
                cur_state,
                read=read,
                send=send,
                allowed=allowed,
                arrival_radius=max(arrival_radius, 0.0006),
                heading_tolerance=heading_tolerance,
                stop_if=stop_if,
                max_stalls=1,
                detour_strafe=False,
                nav3d=None,
                max_step_s=sub_max_step_s,
                timeout=min(12.0, max(1.0, deadline - clock())),
                xy_ratio=xy_ratio,
                ghost=ghost,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            cur_state = sub_res.state
            if stop_if is not None and stop_if(cur_state):
                return dict(
                    ok=True,
                    stage='narrow_backoff_detour3d',
                    trigger=trigger_reason,
                    reason='stop_condition',
                    backed_s=chosen_back_s,
                    backed_moved=round(backed_moved, 5),
                    target_kind=tgt_kind,
                    downstream_idx=dg_idx,
                    sub_wps=len(sub_wps),
                    state=cur_state,
                )
            if not allowed(cur_state):
                return dict(
                    ok=False,
                    stage='narrow_backoff_detour3d',
                    trigger=trigger_reason,
                    reason='gate_closed',
                    backed_s=chosen_back_s,
                    backed_moved=round(backed_moved, 5),
                    target_kind=tgt_kind,
                    downstream_idx=dg_idx,
                    sub_wps=len(sub_wps),
                    state=cur_state,
                )
            if world_dist(xy(cur_state), goal, xy_ratio) <= arrival_radius:
                return dict(
                    ok=True,
                    stage='narrow_backoff_detour3d',
                    trigger=trigger_reason,
                    reason='arrived',
                    backed_s=chosen_back_s,
                    backed_moved=round(backed_moved, 5),
                    target_kind=tgt_kind,
                    downstream_idx=dg_idx,
                    sub_wps=len(sub_wps),
                    state=cur_state,
                )
            if not sub_res.reached:
                sub_reached_all = False
                break

        sub_moved = world_dist(sub_origin, xy(cur_state), xy_ratio)
        total_moved = world_dist(origin_xy, xy(cur_state), xy_ratio)
        reached_downstream = (
            tgt_kind == 'downstream'
            and (
                sub_reached_all
                or world_dist(xy(cur_state), tgt_xy, xy_ratio) <= max(arrival_radius, 0.0008)
                or _should_advance_downstream(xy(cur_state), goal, downstream_goals, xy_ratio)
            )
        )
        sub_ok = bool(
            reached_downstream
            or (sub_reached_all and sub_moved >= max(0.0006, arrival_radius * 0.5))
            or total_moved >= max(0.0010, arrival_radius * 0.7)
        )
        attempts.append(dict(
            target=tgt_kind,
            downstream_idx=dg_idx,
            replan_ok=True,
            sub_wps=len(sub_wps),
            moved=round(sub_moved, 5),
            total_moved=round(total_moved, 5),
            sub_reached_all=sub_reached_all,
            ok=sub_ok,
        ))
        if sub_ok:
            return dict(
                ok=True,
                stage='narrow_backoff_detour3d',
                trigger=trigger_reason,
                reason=('detour_advanced_to_downstream' if reached_downstream else (replan.get('reason') or 'detour3d_after_backoff')),
                backed_s=chosen_back_s,
                backed_moved=round(backed_moved, 5),
                target_kind=tgt_kind,
                downstream_idx=dg_idx,
                sub_wps=len(sub_wps),
                moved=round(sub_moved, 5),
                total_moved=round(total_moved, 5),
                advanced_downstream=bool(reached_downstream),
                attempts=attempts,
                state=cur_state,
            )

    return dict(
        ok=False,
        stage='narrow_backoff_detour3d',
        trigger=trigger_reason,
        reason='detour3d_after_backoff_failed',
        backed_s=chosen_back_s,
        backed_moved=round(backed_moved, 5),
        attempts=attempts,
        state=cur_state,
    )


def walk_to_waypoint(goal, state, *, read, send, allowed,
                     arrival_radius=0.00050, heading_tolerance=0.12,
                     stop_if=None, max_stalls=2, detour_strafe=True,
                     wide_detour=False, continuous_run=False,
                     steer_while_running=False, steer_deadband_rad=0.175,
                     steer_stop_turn_rad=0.78, steer_cooldown_s=0.25,
                     in_bounds=None, exclusion_boxes=(),
                     downstream_goals=(),
                     nav3d=None, zone_hash=None,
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
    narrow_backoffs = 0
    max_narrow_backoffs = 2
    eff_deadband = (
        float(steer_deadband_rad)
        if float(steer_deadband_rad) > 0.0
        else float(heading_tolerance)
    )
    eff_stop_turn = max(eff_deadband, float(steer_stop_turn_rad))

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
        pre_turn_tol = eff_stop_turn if steer_while_running else heading_tolerance
        if abs(err) > pre_turn_tol:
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
        eff_max_step = max(max_step_s, 2.5) if continuous_run else max_step_s
        step_s = min(eff_max_step, max(0.16, (dist_now - arrival_radius * 0.4) / rate), max(0.05, deadline - clock()))
        step_start_mono = clock()
        last_steer_mono = step_start_mono - float(steer_cooldown_s)
        steer_stop_turn_needed = False
        mid_step_stalled = False
        # Sliding-window mid-step stall detection: after 0.30s acceleration grace
        # and >= 0.55s cumulative run, compare against the position >= 0.45s ago.
        _mid_stall_min_run_s = 0.55
        _mid_stall_window_s = 0.45
        _mid_stall_grace_s = 0.30
        pos_samples = [(step_start_mono, start_pos)]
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
                if steer_while_running and not getattr(lease.expired, 'is_set', lambda: False)():
                    steer_angle = heading_to(xy(cur), goal, xy_ratio)
                    steer_err = angle_error(steer_angle, cur['facing'])
                    abs_steer_err = abs(steer_err)
                    if abs_steer_err > eff_stop_turn:
                        steer_stop_turn_needed = True
                        break
                    now_s = clock()
                    if abs_steer_err > eff_deadband and (now_s - last_steer_mono) >= steer_cooldown_s:
                        from .turning import get_active_turn_controller
                        steered = get_active_turn_controller().steer_while_running(steer_err, sleep=sleep, state=cur)
                        if steered is not None:
                            cur_p = read()
                            result.steps.append(cur_p)
                            cur = cur_p
                            last_steer_mono = clock()
                            if (not allowed(cur_p)
                                    or (stop_if is not None and stop_if(cur_p))
                                    or world_dist(xy(cur_p), goal, xy_ratio) <= arrival_radius):
                                break
                        else:
                            steer_vk = VK_LEFT if steer_err > 0 else VK_RIGHT
                            pulse_s = min(0.090, max(0.040, (abs_steer_err / 3.24) * 0.55))
                            abort_step = False
                            with lease_type(lambda down, _vk=steer_vk: send(_vk, down), pulse_s) as steer_lease:
                                while not steer_lease.expired.wait(0.02):
                                    cur_p = read()
                                    result.steps.append(cur_p)
                                    cur = cur_p
                                    if (not allowed(cur_p)
                                            or (stop_if is not None and stop_if(cur_p))
                                            or world_dist(xy(cur_p), goal, xy_ratio) <= arrival_radius):
                                        abort_step = True
                                        break
                            last_steer_mono = clock()
                            if abort_step:
                                break
                sample_t = clock()
                sample_pos = xy(cur)
                pos_samples.append((sample_t, sample_pos))
                elapsed_s = sample_t - step_start_mono
                if elapsed_s >= _mid_stall_min_run_s and elapsed_s >= _mid_stall_grace_s:
                    # Advance reference pointer to the latest sample at least 0.45s old.
                    ref_idx = None
                    for idx, (pt_t, _pt_pos) in enumerate(pos_samples):
                        if (sample_t - pt_t) >= _mid_stall_window_s:
                            ref_idx = idx
                        else:
                            break
                    if ref_idx is not None:
                        ref_t, ref_pos = pos_samples[ref_idx]
                        if ref_idx > 0:
                            del pos_samples[:ref_idx]
                        window_dt = sample_t - ref_t
                        window_moved = world_dist(ref_pos, sample_pos, xy_ratio)
                        min_win_move = max(0.00010, window_dt * rate * 0.22)
                        if window_moved < min_win_move:
                            mid_step_stalled = True
                            break

        if not continuous_run:
            sleep(0.08)
        prev_step_state = state
        state = read()
        result.steps.append(state)
        result.state = state

        # HR-031 anti-drowning guard: if submerged/breath bar active or taking non-combat drowning ticks,
        # immediately surface with Space FIRST, then run 3D Detour shore escape before continuing.
        if not ghost and is_submerged_or_drowning(state, prev_step_state):
            w_rec = surface_and_escape_water(
                state,
                read=read,
                send=send,
                allowed=allowed,
                nav3d=nav3d,
                zone_hash=(zone_hash if zone_hash is not None else state.get('zone_hash')),
                xy_ratio=xy_ratio,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            result.detours.append(dict(
                stage='water_surface_escape',
                surfaced=bool(w_rec.get('surfaced')),
                surface_bursts=int(w_rec.get('surface_bursts') or 0),
                shore_escape=w_rec.get('shore_escape'),
            ))
            state = w_rec['state']
            result.steps.append(state)
            result.state = state
            if stop_if is not None and stop_if(state):
                result.reached = True
                result.reason = 'stop_condition'
                return result
            if not allowed(state):
                result.reason = 'gate_closed'
                return result
            continue

        if stop_if is not None and stop_if(state):
            result.reached = True
            result.reason = 'stop_condition'
            return result
        if not allowed(state):
            result.reason = 'gate_closed'
            return result
        if steer_stop_turn_needed:
            continue
        if world_dist(xy(state), goal, xy_ratio) <= arrival_radius:
            result.reached = True
            result.reason = 'arrived'
            return result

        moved = world_dist(start_pos, xy(state), xy_ratio)
        goal_progress = dist_now - world_dist(xy(state), goal, xy_ratio)
        expected_move = step_s * rate
        min_step_move = max(0.00008, expected_move * 0.24)
        min_goal_progress = max(0.00020, expected_move * 0.16)
        stalled_step = (
            mid_step_stalled
            or moved < min_step_move
            or (step_s >= 0.45 and goal_progress < min_goal_progress)
        )
        if stalled_step:
            stalls += 1
            # Live 3D Detour NavMesh stall re-planning (replaces blind 2D wall-feeling when nav3d is enabled, incl. ghost corpse runs).
            if nav3d is not None and stalls <= max_stalls:
                eff_zone = zone_hash if zone_hash is not None else state.get('zone_hash')
                replan = nav3d.replan_unstuck_norm(xy(state), goal, eff_zone)
                for _refresh_i in range(12):
                    try:
                        state = read()
                        break
                    except RuntimeError:
                        sleep(0.06)
                if replan.get('ok') and replan.get('waypoints_norm'):
                    sub_wps = list(replan['waypoints_norm'])[:12]
                    sub_origin = xy(state)
                    sub_ok = False
                    sub_reached_all = True
                    sub_max_step_s = min(float(max_step_s), 0.85)
                    for swp in sub_wps:
                        if clock() >= deadline or not allowed(state) or (stop_if is not None and stop_if(state)):
                            sub_reached_all = False
                            break
                        sub_res = walk_to_waypoint(
                            swp,
                            state,
                            read=read,
                            send=send,
                            allowed=allowed,
                            arrival_radius=max(arrival_radius, 0.0006),
                            heading_tolerance=heading_tolerance,
                            stop_if=stop_if,
                            max_stalls=1,
                            detour_strafe=False,
                            nav3d=None,
                            max_step_s=sub_max_step_s,
                            timeout=min(12.0, max(1.0, deadline - clock())),
                            xy_ratio=xy_ratio,
                            ghost=ghost,
                            clock=clock,
                            sleep=sleep,
                            lease_type=lease_type,
                        )
                        state = sub_res.state
                        result.steps.append(state)
                        result.state = state
                        if stop_if is not None and stop_if(state):
                            result.detours.append(dict(stage='detour3d', reason=replan.get('reason'), max_slope_deg=replan.get('max_slope_deg'), sub_wps=len(sub_wps), ok=True))
                            result.reached = True
                            result.reason = 'stop_condition'
                            return result
                        if not allowed(state):
                            result.detours.append(dict(stage='detour3d', reason=replan.get('reason'), max_slope_deg=replan.get('max_slope_deg'), sub_wps=len(sub_wps), ok=False))
                            result.reason = 'gate_closed'
                            return result
                        if world_dist(xy(state), goal, xy_ratio) <= arrival_radius:
                            result.detours.append(dict(stage='detour3d', reason=replan.get('reason'), max_slope_deg=replan.get('max_slope_deg'), sub_wps=len(sub_wps), ok=True))
                            result.reached = True
                            result.reason = 'arrived'
                            return result
                        if not sub_res.reached:
                            sub_reached_all = False
                            break
                    sub_moved = world_dist(sub_origin, xy(state), xy_ratio)
                    sub_goal_progress = dist_now - world_dist(xy(state), goal, xy_ratio)
                    sub_ok = bool(
                        (sub_reached_all and sub_moved >= max(0.0008, arrival_radius * 0.6))
                        or (sub_moved >= max(0.0012, arrival_radius * 0.8) and sub_goal_progress >= max(0.0005, arrival_radius * 0.4))
                    )
                    result.detours.append(dict(
                        stage='detour3d',
                        reason=replan.get('reason'),
                        max_slope_deg=replan.get('max_slope_deg'),
                        sub_wps=len(sub_wps),
                        moved=round(sub_moved, 5),
                        goal_progress=round(sub_goal_progress, 5),
                        sub_reached_all=sub_reached_all,
                        ok=sub_ok,
                    ))
                    if sub_ok:
                        stalls = 0
                        if _should_advance_downstream(xy(state), goal, downstream_goals, xy_ratio):
                            result.detours[-1]['advanced_downstream'] = True
                            result.reached = True
                            result.reason = 'detour_advanced_to_downstream'
                            result.state = state
                            return result
                        continue
                # Indoor/corridor strict-centerline mode (`detour_strafe=False`, e.g., inn doorway
                # exit/entry) with `nav3d` enabled: if direct 3D replan failed while pressed flush
                # against a doorframe/post, try a bounded safe VK_S backoff + Detour3D replan
                # before giving up. (High-altitude hollow stairs with `nav3d=None` never enter here.)
                if (not detour_strafe) and narrow_backoffs < max_narrow_backoffs:
                    narrow_backoffs += 1
                    nb = _attempt_narrow_backoff_detour3d(
                        state,
                        goal,
                        nav3d=nav3d,
                        eff_zone=eff_zone,
                        downstream_goals=downstream_goals,
                        read=read,
                        send=send,
                        allowed=allowed,
                        stop_if=stop_if,
                        in_bounds=in_bounds,
                        exclusion_boxes=exclusion_boxes,
                        arrival_radius=arrival_radius,
                        heading_tolerance=heading_tolerance,
                        max_step_s=max_step_s,
                        deadline=deadline,
                        xy_ratio=xy_ratio,
                        rate=rate,
                        ghost=ghost,
                        clock=clock,
                        sleep=sleep,
                        lease_type=lease_type,
                        trigger_reason='indoor_detour3d_stall',
                    )
                    result.detours.append({k: v for k, v in nb.items() if k != 'state'})
                    state = nb['state']
                    result.steps.append(state)
                    result.state = state
                    if nb.get('reason') == 'stop_condition' or (stop_if is not None and stop_if(state)):
                        result.reached = True
                        result.reason = 'stop_condition'
                        return result
                    if nb.get('reason') == 'gate_closed' or not allowed(state):
                        result.reason = 'gate_closed'
                        return result
                    if nb.get('reason') == 'arrived' or world_dist(xy(state), goal, xy_ratio) <= arrival_radius:
                        result.reached = True
                        result.reason = 'arrived'
                        return result
                    if nb.get('ok'):
                        stalls = 0
                        if nb.get('advanced_downstream') or _should_advance_downstream(xy(state), goal, downstream_goals, xy_ratio):
                            result.detours[-1]['advanced_downstream'] = True
                            result.reached = True
                            result.reason = 'detour_advanced_to_downstream'
                            result.state = state
                            return result
                        continue
            # When nav3d replanning fails or a thin obstacle (e.g. tree trunk missing from
            # mmaps) still blocks sub-waypoints (`not sub_ok`), immediately fall through to
            # `attempt_detour_unstuck` in the SAME stall iteration.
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
                    wide_detour=bool(wide_detour or (stalls >= 2)),
                    nav3d=nav3d,
                    zone_hash=(zone_hash if zone_hash is not None else state.get('zone_hash')),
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
                    cur_xy = xy(state)
                    # If detour already carried us closer to / past `goal` toward a downstream
                    # waypoint, advance forward instead of 180-degree backtracking.
                    if _should_advance_downstream(cur_xy, goal, downstream_goals, xy_ratio):
                        result.detours[-1]['advanced_downstream'] = True
                        result.reached = True
                        result.reason = 'detour_advanced_to_downstream'
                        result.state = state
                        return result
                    # Explicitly re-acquire the exact heading back toward `goal` right after clearing the obstacle.
                    reacq_h = heading_to(cur_xy, goal, xy_ratio)
                    if abs(angle_error(reacq_h, state['facing'])) > heading_tolerance:
                        turn_to(
                            reacq_h,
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
                    result.detours[-1]['reacquired_heading'] = round(reacq_h, 4)
                    continue
                if det.get('stage') == 'layer2_bounds_blocked' and nav3d is not None and narrow_backoffs < max_narrow_backoffs:
                    narrow_backoffs += 1
                    eff_zone_nb = zone_hash if zone_hash is not None else state.get('zone_hash')
                    nb = _attempt_narrow_backoff_detour3d(
                        state,
                        goal,
                        nav3d=nav3d,
                        eff_zone=eff_zone_nb,
                        downstream_goals=downstream_goals,
                        read=read,
                        send=send,
                        allowed=allowed,
                        stop_if=stop_if,
                        in_bounds=in_bounds,
                        exclusion_boxes=exclusion_boxes,
                        arrival_radius=arrival_radius,
                        heading_tolerance=heading_tolerance,
                        max_step_s=max_step_s,
                        deadline=deadline,
                        xy_ratio=xy_ratio,
                        rate=rate,
                        ghost=ghost,
                        clock=clock,
                        sleep=sleep,
                        lease_type=lease_type,
                        trigger_reason='layer2_bounds_blocked',
                    )
                    result.detours.append({k: v for k, v in nb.items() if k != 'state'})
                    state = nb['state']
                    result.steps.append(state)
                    result.state = state
                    if nb.get('reason') == 'stop_condition' or (stop_if is not None and stop_if(state)):
                        result.reached = True
                        result.reason = 'stop_condition'
                        return result
                    if nb.get('reason') == 'gate_closed' or not allowed(state):
                        result.reason = 'gate_closed'
                        return result
                    if nb.get('reason') == 'arrived' or world_dist(xy(state), goal, xy_ratio) <= arrival_radius:
                        result.reached = True
                        result.reason = 'arrived'
                        return result
                    if nb.get('ok'):
                        stalls = 0
                        if nb.get('advanced_downstream') or _should_advance_downstream(xy(state), goal, downstream_goals, xy_ratio):
                            result.detours[-1]['advanced_downstream'] = True
                            result.reached = True
                            result.reason = 'detour_advanced_to_downstream'
                            result.state = state
                            return result
                        continue
                if det.get('stage') in ('layer2_failed', 'layer2_bounds_blocked', 'layer3_failed'):
                    result.reason = 'no_progress'
                    return result
                continue
            result.reason = 'no_progress'
            return result
        stalls = 0

    result.state = state
    return result


def corridor_lookahead_point(pos, entry, exit_pt, *, lookahead=0.0025, xy_ratio=ELWYNN_XY_RATIO):
    """Project `pos` onto centerline segment `(entry -> exit_pt)` and return `(lookahead_xy, cross_dist)`.

    Uses aspect-corrected coordinates (`x / xy_ratio, y`) so bridge/corridor steering
    smoothly pulls the character back onto the deck centerline without cutting corners
    into bridgehead pillars or swinging into opposite railings.
    """
    sx, sy = entry[0] / xy_ratio, entry[1]
    ex, ey = exit_pt[0] / xy_ratio, exit_pt[1]
    px, py = pos[0] / xy_ratio, pos[1]
    dx, dy = ex - sx, ey - sy
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-9:
        return (float(exit_pt[0]), float(exit_pt[1])), world_dist(pos, exit_pt, xy_ratio)
    ux, uy = dx / seg_len, dy / seg_len
    along = (px - sx) * ux + (py - sy) * uy
    cross = abs((px - sx) * (-uy) + (py - sy) * ux)
    target_along = min(seg_len, max(0.0, along) + max(0.0003, float(lookahead)))
    lx = (sx + ux * target_along) * xy_ratio
    ly = sy + uy * target_along
    return (lx, ly), cross


def walk_corridor_segment(entry, exit_pt, state, *, read, send, allowed,
                          arrival_radius=0.00045, lookahead=0.0025,
                          heading_tolerance=0.14, stop_if=None,
                          max_stalls=3, backoff_s=0.35, max_step_s=2.4,
                          timeout=35.0, xy_ratio=ELWYNN_XY_RATIO, ghost=False,
                          clock=time.monotonic, sleep=time.sleep,
                          lease_type=TimedKey):
    """Bridge / narrow-corridor centerline follower with axial backoff recovery.

    Instead of Layer 2 `+-78 deg` lateral strafes (which bounce between bridge railings),
    continuously steers toward `corridor_lookahead_point(pos, entry, exit_pt)`. On a stall
    against a bridgehead pillar or rail, executes a brief axial `VK_S` backoff and re-aligns
    onto the centerline lookahead point.
    """
    from .constants import VK_S

    deadline = clock() + timeout
    rate = DEFAULT_GHOST_Y_RATE if ghost else DEFAULT_WALK_Y_RATE
    origin = xy(state)
    result = WalkResult(reached=False, reason='timeout', state=state)
    stalls = 0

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
        dist_exit = world_dist(xy(state), exit_pt, xy_ratio)
        if dist_exit <= arrival_radius:
            result.reached = True
            result.reason = 'arrived'
            result.state = state
            return result

        aim_pt, _cross = corridor_lookahead_point(
            xy(state), entry, exit_pt, lookahead=lookahead, xy_ratio=xy_ratio
        )
        target_angle = heading_to(xy(state), aim_pt, xy_ratio)
        err = angle_error(target_angle, state['facing'])
        if abs(err) > heading_tolerance:
            confirmed, _ = turn_to(
                target_angle,
                state,
                read=read,
                send=send,
                allowed=lambda s: allowed(s) and not (stop_if and stop_if(s)),
                tolerance=heading_tolerance,
                timeout=min(1.8, max(0.25, deadline - clock())),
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
        dist_exit = world_dist(start_pos, exit_pt, xy_ratio)
        step_s = min(max_step_s, max(0.18, (dist_exit - arrival_radius * 0.3) / rate), max(0.05, deadline - clock()))
        with lease_type(lambda down: send(VK_W, down), step_s) as lease:
            while not lease.expired.wait(0.035):
                cur = read()
                result.steps.append(cur)
                if (result.first_displacement_mono is None and cur.get('speed')
                        and world_dist(origin, exit_pt, xy_ratio) - world_dist(xy(cur), exit_pt, xy_ratio) > 0.00008):
                    result.first_displacement_mono = clock()
                    result.first_displacement_pos = xy(cur)
                if (not allowed(cur)
                        or (stop_if is not None and stop_if(cur))
                        or world_dist(xy(cur), exit_pt, xy_ratio) <= arrival_radius):
                    break
                cur_aim, _ = corridor_lookahead_point(
                    xy(cur), entry, exit_pt, lookahead=lookahead, xy_ratio=xy_ratio
                )
                if abs(angle_error(heading_to(xy(cur), cur_aim, xy_ratio), cur['facing'])) > heading_tolerance * 1.6:
                    break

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
        if world_dist(xy(state), exit_pt, xy_ratio) <= arrival_radius:
            result.reached = True
            result.reason = 'arrived'
            return result

        moved = world_dist(start_pos, xy(state), xy_ratio)
        expected_move = step_s * rate
        min_step_move = max(0.00008, min(0.00030, expected_move * 0.16))
        if moved < min_step_move:
            stalls += 1
            if stalls > max_stalls:
                result.reason = 'no_progress'
                return result
            # Axial backoff only (never +-78 deg lateral strafe on a bridge!)
            back_s = max(0.15, min(0.60, float(backoff_s)))
            with lease_type(lambda down: send(VK_S, down), back_s) as back_lease:
                while not back_lease.expired.wait(0.035):
                    cur = read()
                    if not allowed(cur) or (stop_if is not None and stop_if(cur)):
                        break
            sleep(0.05)
            state = read()
            result.steps.append(state)
            result.state = state
            result.detours.append(dict(stage='corridor_axial_backoff', stall=stalls, pos=list(xy(state))))
            continue
        stalls = 0
    return result


def follow_waypoints(waypoints, state, *, read, send, allowed,
                     stop_if=None, arrival_radius=0.00050,
                     detour_strafe=True, in_bounds=None, exclusion_boxes=(),
                     continuous_run=True, steer_while_running=True,
                     steer_deadband_rad=0.175, steer_stop_turn_rad=0.95,
                     steer_cooldown_s=0.25, max_step_s=2.5,
                     nav3d=None, zone_hash=None,
                     ghost=False, total_timeout=120.0, per_leg_timeout=35.0,
                     xy_ratio=ELWYNN_XY_RATIO,
                     clock=time.monotonic, sleep=time.sleep, lease_type=TimedKey):
    """Sequentially follow ordered `waypoints`, returning `(ok, reason, last_state, leg_records)`."""
    deadline = clock() + total_timeout
    records = []
    wp_list = list(waypoints)
    idx = 0
    while idx < len(wp_list):
        goal = wp_list[idx]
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
            downstream_goals=tuple(wp_list[idx + 1:]),
            continuous_run=continuous_run,
            steer_while_running=steer_while_running,
            steer_deadband_rad=steer_deadband_rad,
            steer_stop_turn_rad=steer_stop_turn_rad,
            steer_cooldown_s=steer_cooldown_s,
            max_step_s=max_step_s,
            nav3d=nav3d,
            zone_hash=zone_hash,
            in_bounds=in_bounds,
            exclusion_boxes=exclusion_boxes,
            timeout=min(per_leg_timeout, remaining),
            ghost=ghost,
            xy_ratio=xy_ratio,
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
        if leg.reason == 'detour_advanced_to_downstream' and idx + 1 < len(wp_list):
            cur_xy = xy(state)
            idx = min(
                range(idx + 1, len(wp_list)),
                key=lambda j: world_dist(cur_xy, wp_list[j], xy_ratio),
            )
        else:
            idx += 1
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
SOUTH_HEADING = math.pi

# Nazferiti River north-bank shoreline polyline along Duskwood North (x=0.092..0.428).
# Water lies immediately north (`y < duskwood_north_river_y(x)`) toward Elwynn Forest.
DUSKWOOD_NORTH_RIVER_POLYLINE = (
    (0.0920, 0.2400),
    (0.1600, 0.2330),
    (0.2600, 0.2330),
    (0.3150, 0.2060),
    (0.3650, 0.1740),
    (0.4280, 0.1720),
)


def duskwood_north_river_y(x):
    """Interpolate the Northern Nazferiti River water edge `y` for Duskwood map coordinate `x`."""
    pts = DUSKWOOD_NORTH_RIVER_POLYLINE
    px = float(x)
    if px <= pts[0][0]:
        return pts[0][1]
    if px >= pts[-1][0]:
        return pts[-1][1]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= px <= x2:
            if abs(x2 - x1) < 1e-9:
                return min(y1, y2)
            t = (px - x1) / (x2 - x1)
            return y1 + t * (y2 - y1)
    return pts[-1][1]


def is_duskwood_east_dry_land(state, *, dry_x=DUSKWOOD_EAST_DRY_LAND_X):
    """True when the character is confirmed back on Duskwood dry land (east of West River & south of North River)."""
    if state.get('map_id', 0) != 0:
        return False
    if state.get('zone_hash') != HASH_ZONE_DUSKWOOD:
        return False
    if state.get('swimming') or state.get('in_water'):
        return False
    x = float(state.get('pos_x', 0.0) or 0.0)
    y = float(state.get('pos_y', 0.0) or 0.0)
    if x < dry_x:
        return False
    if 0.0920 <= x <= 0.4320 and y < duskwood_north_river_y(x) + 0.0080:
        return False
    return True


def needs_duskwood_east_bank_return(state, *, river_x=DUSKWOOD_WEST_RIVER_RETURN_X,
                                    any_non_duskwood=True):
    """True after Duskwood west/north river escape when still in river or across in Westfall/Elwynn.

    Triggers when alive, on Eastern Kingdoms (`map_id == 0`), and either:
      - In Duskwood (`zone_hash == 16437`) with `pos_x < river_x` (default `0.095`),
        north of the Nazferiti River bank (`pos_y < duskwood_north_river_y(x) + 0.004`),
        or `swimming`/`in_water`, OR
      - Crossed out of Duskwood (e.g. Westfall `zone_hash == 36615` or Elwynn `48885`).
    """
    if state.get('dead') or state.get('map_id', 0) != 0:
        return False
    zone = state.get('zone_hash')
    if zone == HASH_ZONE_DUSKWOOD:
        x = float(state.get('pos_x', 1.0) or 0.0)
        y = float(state.get('pos_y', 0.5) or 0.0)
        in_north_river = (0.0920 <= x <= 0.4320 and y < duskwood_north_river_y(x) + 0.0040)
        return bool(
            x < river_x
            or in_north_river
            or state.get('swimming')
            or state.get('in_water')
        )
    if any_non_duskwood and zone in (HASH_ZONE_WESTFALL, HASH_ZONE_ELWYNN_FOREST):
        return True
    if any_non_duskwood and zone != HASH_ZONE_DUSKWOOD:
        return True
    return False


def _duskwood_east_bank_return_heading(state):
    """Choose river-return heading back onto Duskwood dry land (East from West River, South from North River)."""
    zone = state.get('zone_hash')
    x = float(state.get('pos_x', 0.0) or 0.0)
    y = float(state.get('pos_y', 0.0) or 0.0)
    if zone == HASH_ZONE_ELWYNN_FOREST:
        return SOUTH_HEADING
    if zone == HASH_ZONE_WESTFALL:
        if y > 0.435:
            return (EAST_HEADING + 0.52) % math.tau
        if y > 0.415:
            return (EAST_HEADING + 0.32) % math.tau
        return EAST_HEADING
    if zone == HASH_ZONE_DUSKWOOD:
        if x >= 0.1120 and y < duskwood_north_river_y(x) + 0.0160:
            # Returning from Northern Nazferiti River: swim South back onto Duskwood north bank.
            return SOUTH_HEADING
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
                    cur_ratio = zone_xy_ratio(state.get('zone_hash'))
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
    y = state.get('pos_y', 0.5)
    if zone == HASH_ZONE_DUSKWOOD and x < duskwood_river_x:
        return True
    if zone == HASH_ZONE_DUSKWOOD and 0.0920 <= x <= 0.4320 and y < duskwood_north_river_y(x):
        return True
    if zone == HASH_ZONE_WESTFALL and x > westfall_dry_x:
        return True
    return False


def _point_in_hard_danger(state, pt, in_bounds):
    """Return True if map coordinate `pt=(x, y)` lies inside `in_bounds` hard danger / exclusions."""
    if in_bounds is None:
        return False
    probe = dict(state, pos_x=float(pt[0]), pos_y=float(pt[1]))
    hard_fn = getattr(in_bounds, 'hard_danger_fn', None)
    if hard_fn is not None and hard_fn(probe):
        return True
    excl = getattr(in_bounds, 'exclusion_boxes', None)
    if excl:
        px, py = float(pt[0]), float(pt[1])
        for ex0, ex1, ey0, ey1 in excl:
            if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                return True
    return False


def _is_hard_danger(state, in_bounds):
    """Return True if `state`'s position lies inside `in_bounds` hard danger / exclusions."""
    if not state or in_bounds is None:
        return False
    return _point_in_hard_danger(state, xy(state), in_bounds)


def _segment_hits_hard_danger(state, start_pt, end_pt, in_bounds, *, steps=4):
    """Return True if any sample along `start_pt -> end_pt` enters a hard-danger zone."""
    if in_bounds is None:
        return False
    x0, y0 = float(start_pt[0]), float(start_pt[1])
    x1, y1 = float(end_pt[0]), float(end_pt[1])
    for i in range(1, steps + 1):
        t = i / float(steps)
        if _point_in_hard_danger(state, (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t), in_bounds):
            return True
    return False


def _ray_hits_hard_danger(state, heading, in_bounds, *, xy_ratio=None, dists=(0.006, 0.013, 0.022)):
    """Return True if stepping along `heading` hits a hard-danger zone within `dists`."""
    if in_bounds is None:
        return False
    ratio = xy_ratio
    if ratio is None:
        ratio = zone_xy_ratio(state.get('zone_hash'))
    vx, vy = forward_vector(heading % math.tau, ratio)
    px, py = float(state.get('pos_x', 0.0)), float(state.get('pos_y', 0.0))
    for d in dists:
        if _point_in_hard_danger(state, (px + vx * d, py + vy * d), in_bounds):
            return True
    return False


class ClearedTrail:
    """Rolling trail of recently traversed and cleared safe coordinates for retreat & 2-mob kiting.

    Records safe out-of-combat positions while patrolling/approaching and immediately after
    clean kills so the mage always knows which direction behind it is already cleared.
    """

    def __init__(self, *, max_points=48, min_step=0.0040):
        self.max_points = int(max_points)
        self.min_step = float(min_step)
        self.points = []  # list of (x, y, zone_hash, map_id, cleared_flag)
        self.retreating = False

    def set_retreating(self, active):
        self.retreating = bool(active)

    def clear(self):
        self.points.clear()

    def __len__(self):
        return len(self.points)

    def record(self, state, *, force=False, cleared=False, in_bounds=None, retreating=False):
        """Record `state`'s position if alive, out of combat, not retreating, on dry land, and outside hard danger."""
        if not state or state.get('dead'):
            return False
        if retreating or self.retreating or state.get('retreating') or state.get('combat'):
            return False
        if state.get('swimming') or state.get('in_water') or is_in_water(state):
            return False
        if in_bounds is not None and _is_hard_danger(state, in_bounds):
            return False
        x, y = xy(state)
        zone = state.get('zone_hash')
        map_id = state.get('map_id', 0)
        ratio = zone_xy_ratio(zone)
        if self.points:
            lx, ly, lzone, lmap, _ = self.points[-1]
            if lzone != zone or lmap != map_id:
                self.points.clear()
            elif not force and world_dist((x, y), (lx, ly), ratio) < self.min_step:
                if cleared:
                    self.points[-1] = (x, y, zone, map_id, True)
                    return True
                return False
        self.points.append((float(x), float(y), zone, map_id, bool(cleared)))
        if len(self.points) > self.max_points:
            del self.points[:-self.max_points]
        return True

    def record_cleared(self, state, *, in_bounds=None, retreating=False):
        """Explicitly mark `state`'s current spot as a cleared safe anchor (e.g. after a kill)."""
        return self.record(state, force=True, cleared=True, in_bounds=in_bounds, retreating=retreating)

    def backtrack_candidate(self, state, *, in_bounds=None, min_dist=0.0060,
                            max_dist=0.0900, avoid_facing=None, min_away_rad=1.05):
        """Find the safest recently-cleared backtrack anchor behind `state`.

        Prefers anchors at distance `>= min_dist` (ideal ~0.015..0.045) that are clear of
        `in_bounds` hard danger and, when `avoid_facing` is set, point away from the mob
        (`abs(angle_error(heading, avoid_facing)) >= min_away_rad`).
        Returns `dict(heading, anchor, dist, away_rad, cleared)` or `None`.
        """
        if not self.points or not state:
            return None
        cur = xy(state)
        zone = state.get('zone_hash')
        map_id = state.get('map_id', 0)
        ratio = zone_xy_ratio(zone)

        best_away = None
        best_any = None
        for idx in range(len(self.points) - 1, -1, -1):
            px, py, pzone, pmap, was_cleared = self.points[idx]
            if pzone != zone or pmap != map_id:
                continue
            d = world_dist(cur, (px, py), ratio)
            if d < min_dist or d > max_dist:
                continue
            if _segment_hits_hard_danger(state, cur, (px, py), in_bounds, steps=4):
                continue
            h = heading_to(cur, (px, py), xy_ratio=ratio)
            if _ray_hits_hard_danger(state, h, in_bounds, xy_ratio=ratio, dists=(0.006, 0.013)):
                continue
            away_rad = abs(angle_error(h, avoid_facing % math.tau)) if avoid_facing is not None else math.pi
            # Score: prefer recent cleared anchors at ~0.018..0.045 distance cleanly behind avoid_facing.
            recency_bonus = (len(self.points) - 1 - idx) * 0.0015
            ideal_dist_pen = abs(d - 0.028) * 1.4
            cleared_bonus = -0.006 if was_cleared else 0.0
            away_bonus = -0.012 * (away_rad / math.pi)
            score = ideal_dist_pen + recency_bonus + cleared_bonus + away_bonus
            cand = dict(
                heading=h % math.tau,
                anchor=(px, py),
                dist=d,
                away_rad=away_rad,
                cleared=bool(was_cleared),
                score=score,
            )
            if avoid_facing is None or away_rad >= min_away_rad:
                if best_away is None or cand['score'] < best_away['score']:
                    best_away = cand
            if best_any is None or cand['score'] < best_any['score']:
                best_any = cand
        if best_away is not None:
            return best_away
        if avoid_facing is None:
            return best_any
        return None


def _closest_point_on_segment_scaled(pt, a, b, xy_ratio):
    """Return `(closest_pt, scaled_dist)` from `pt` to segment `a->b` in aspect-corrected space."""
    px, py = pt[0] / xy_ratio, pt[1]
    ax, ay = a[0] / xy_ratio, a[1]
    bx, by = b[0] / xy_ratio, b[1]
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-12:
        t = 0.0
    else:
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    cx_s = ax + t * dx
    cy_s = ay + t * dy
    dist = math.hypot(px - cx_s, py - cy_s)
    return (cx_s * xy_ratio, cy_s), dist


def nearest_river_escape(state, *, in_bounds=None, max_dist=0.0580,
                         north_max_dist=0.0450, west_max_dist=None):
    """Compute shortest perpendicular jump into Duskwood's West River or North Nazferiti River.

    Returns `dict(heading, target, dist, bank)` when within `west_max_dist`/`north_max_dist`
    of a safe river entry (strictly avoiding land redlines such as Sven's Camp tents, Lupos,
    Raven Hill, Black Widows), or `None` when inland / outside Duskwood.
    """
    if not state or state.get('map_id', 0) != 0:
        return None
    zone = state.get('zone_hash')
    if zone == HASH_ZONE_WESTFALL:
        return dict(heading=math.pi / 2, target=(0.650, state.get('pos_y', 0.40)), dist=0.0, bank='westfall_shore')
    if zone == HASH_ZONE_ELWYNN_FOREST:
        return dict(heading=0.0, target=(state.get('pos_x', 0.30), 0.80), dist=0.0, bank='elwynn_north_shore')
    if zone != HASH_ZONE_DUSKWOOD:
        return None

    eff_west_max = float(max_dist if west_max_dist is None else west_max_dist)
    eff_north_max = float(min(max_dist, north_max_dist) if north_max_dist is not None else max_dist)
    x, y = xy(state)
    candidates = []

    # Candidate 1: West River (runs N-S along x ~= 0.080, y in [0.240, 0.520]).
    if 0.2400 <= y <= 0.5300:
        if 0.3180 <= y <= 0.3620:
            # Clear Sven's Camp tents (0.070..0.096, 0.325..0.358) via WSW river opening
            # just south of the tents, never running parallel down the entire riverbank.
            sven_exits = (
                (0.0680, max(y + 0.032, 0.3680)),
            )
            best_sven = None
            for tgt in sven_exits:
                d_s = world_dist((x, y), tgt, DUSKWOOD_XY_RATIO)
                if not _segment_hits_hard_danger(state, (x, y), tgt, in_bounds, steps=5):
                    if best_sven is None or d_s < best_sven[0]:
                        best_sven = (d_s, tgt)
            if best_sven is not None and best_sven[0] <= eff_west_max + 0.025:
                d_s, tgt = best_sven
                candidates.append(dict(
                    heading=heading_to((x, y), tgt, xy_ratio=DUSKWOOD_XY_RATIO) % math.tau,
                    target=tgt,
                    dist=d_s,
                    bank='west_river',
                ))
        else:
            west_target = (min(x - 0.008, 0.0800), y)
            d_w = max(0.0, (x - 0.0840) / DUSKWOOD_XY_RATIO)
            if d_w <= eff_west_max and not _segment_hits_hard_danger(state, (x, y), west_target, in_bounds, steps=4):
                candidates.append(dict(
                    heading=math.pi / 2,  # Exact perpendicular due West into West River
                    target=west_target,
                    dist=d_w,
                    bank='west_river',
                ))

    # Candidate 2: North Nazferiti River (runs W-E/NE along DUSKWOOD_NORTH_RIVER_POLYLINE).
    if 0.0900 <= x <= 0.4320:
        best_n_pt = None
        best_n_dist = None
        pts = DUSKWOOD_NORTH_RIVER_POLYLINE
        for a, b in zip(pts, pts[1:]):
            cpt, cdist = _closest_point_on_segment_scaled((x, y), a, b, DUSKWOOD_XY_RATIO)
            if best_n_dist is None or cdist < best_n_dist:
                best_n_dist = cdist
                best_n_pt = cpt
        if best_n_pt is not None and best_n_dist <= eff_north_max:
            # Push target slightly into the water north of the bank edge so heading is strictly perpendicular into river.
            if best_n_dist < 1e-4:
                n_heading = 0.0
                water_target = (x, y - 0.015)
            else:
                n_heading = heading_to((x, y), best_n_pt, xy_ratio=DUSKWOOD_XY_RATIO) % math.tau
                vx_n, vy_n = forward_vector(n_heading, DUSKWOOD_XY_RATIO)
                water_target = (best_n_pt[0] + vx_n * 0.010, best_n_pt[1] + vy_n * 0.010)
            if not _segment_hits_hard_danger(state, (x, y), water_target, in_bounds, steps=4):
                candidates.append(dict(
                    heading=n_heading,
                    target=water_target,
                    dist=best_n_dist,
                    bank='north_nazferiti_river',
                ))

    if not candidates:
        return None
    candidates.sort(key=lambda c: c['dist'])
    return candidates[0]


def choose_safe_retreat_decision(state, *, cleared_trail=None, in_bounds=None,
                                 fallback_heading_fn=None, attempt=0,
                                 prev_heading=None, avoid_forward_facing=None,
                                 max_turn=None, retreat_config=None):
    """Choose safe retreat direction strictly between Option A (cleared trail) and Option B (perpendicular river jump).

    Never runs forward into mobs along `state['facing']` (when `avoid_forward_facing=True` and a
    safe away-direction exists) and never runs parallel along a riverbank into unknown territory.
    All candidates are validated against `in_bounds` hard-danger redlines (Raven Hill, Black Widows,
    Forlorn Rowe, Lupos, Sven's Camp, Twilight Grove).
    """
    rc = retreat_config or RetreatPolicyConfig()
    eff_avoid_fwd = rc.avoid_forward_facing if avoid_forward_facing is None else bool(avoid_forward_facing)
    eff_max_turn = rc.max_turn_rad if max_turn is None else float(max_turn)
    facing = float(state.get('facing', 0.0) or 0.0) % math.tau
    xy_ratio = zone_xy_ratio(state.get('zone_hash'))
    avoid_f = facing if (eff_avoid_fwd and prev_heading is None) else None

    trail_obj = cleared_trail if (rc.prefer_cleared_trail and hasattr(cleared_trail, 'backtrack_candidate')) else None
    opt_a = None
    if trail_obj is not None:
        opt_a = trail_obj.backtrack_candidate(
            state,
            in_bounds=in_bounds,
            min_dist=rc.trail_min_dist,
            max_dist=rc.trail_max_dist,
            avoid_facing=avoid_f,
            min_away_rad=rc.min_away_rad,
        )

    opt_b = nearest_river_escape(state, in_bounds=in_bounds, max_dist=rc.river_escape_max_dist)
    if opt_b is not None and avoid_f is not None:
        opt_b = dict(opt_b, away_rad=abs(angle_error(opt_b['heading'], avoid_f)))
    elif opt_b is not None:
        opt_b = dict(opt_b, away_rad=math.pi)

    def _finalize(heading, mode, reason, *, anchor=None, river_bank=None, dist=None):
        h = clamp_escape_heading(heading % math.tau, prev_heading, max_turn=eff_max_turn)
        return dict(
            heading=h % math.tau,
            mode=mode,
            reason=reason,
            anchor=anchor,
            river_bank=river_bank,
            dist=dist,
        )

    # Arbitrate strictly between Option A (cleared_trail backtrack) and Option B (perpendicular river jump).
    if opt_a is not None and opt_b is not None:
        b_into_mob = (avoid_f is not None and opt_b['away_rad'] < 0.85)
        if b_into_mob:
            return _finalize(
                opt_a['heading'],
                'cleared_trail_backtrack',
                'river_blocked_by_mob_use_trail',
                anchor=opt_a['anchor'],
                dist=opt_a['dist'],
            )
        # Close to riverbank (<= prefer_river_jump_max_dist ~ 45yd) and river is closer/comparable: jump straight into river!
        river_preferred = (opt_b['dist'] <= rc.prefer_river_jump_max_dist and opt_b['dist'] <= opt_a['dist'] * 1.20)
        if river_preferred:
            if attempt % 2 == 0:
                return _finalize(
                    opt_b['heading'],
                    'river_perpendicular_jump',
                    f"near_{opt_b['bank']}_perpendicular_jump",
                    anchor=opt_b['target'],
                    river_bank=opt_b['bank'],
                    dist=opt_b['dist'],
                )
            return _finalize(
                opt_a['heading'],
                'cleared_trail_backtrack',
                'alternate_cleared_trail',
                anchor=opt_a['anchor'],
                dist=opt_a['dist'],
            )
        # Otherwise prefer backtracking along our recently cleared trail (with river as alternate).
        if attempt % 2 == 0:
            return _finalize(
                opt_a['heading'],
                'cleared_trail_backtrack',
                'cleared_trail_safer_than_river',
                anchor=opt_a['anchor'],
                dist=opt_a['dist'],
            )
        return _finalize(
            opt_b['heading'],
            'river_perpendicular_jump',
            f"alternate_{opt_b['bank']}_jump",
            anchor=opt_b['target'],
            river_bank=opt_b['bank'],
            dist=opt_b['dist'],
        )

    if opt_b is not None and not (avoid_f is not None and opt_b['away_rad'] < 0.75):
        return _finalize(
            opt_b['heading'],
            'river_perpendicular_jump',
            f"direct_{opt_b['bank']}_perpendicular_jump",
            anchor=opt_b['target'],
            river_bank=opt_b['bank'],
            dist=opt_b['dist'],
        )

    if opt_a is not None:
        return _finalize(
            opt_a['heading'],
            'cleared_trail_backtrack',
            'cleared_trail_only',
            anchor=opt_a['anchor'],
            dist=opt_a['dist'],
        )

    # Even if river is slightly ahead of facing, if there is no cleared trail and we're right on the bank,
    # still prefer perpendicular river jump over running parallel down the unknown shore.
    if opt_b is not None and opt_b['dist'] <= 0.0350:
        return _finalize(
            opt_b['heading'],
            'river_perpendicular_jump',
            f"bank_fallback_{opt_b['bank']}_jump",
            anchor=opt_b['target'],
            river_bank=opt_b['bank'],
            dist=opt_b['dist'],
        )

    # Safe fallback (e.g. inland with no trail history): call fallback_heading_fn, then guard against
    # running forward into mobs along `avoid_f`!
    fb_h = None
    if fallback_heading_fn is not None:
        try:
            fb_h = fallback_heading_fn(state, attempt=attempt, prev_heading=prev_heading)
        except TypeError:
            fb_h = fallback_heading_fn(state)
    if fb_h is None:
        fb_h = (facing + math.pi) % math.tau
    fb_h = fb_h % math.tau

    if (not getattr(rc, 'prefer_explicit_escape_anchor', False)
            and avoid_f is not None
            and abs(angle_error(fb_h, avoid_f)) < rc.min_away_rad):
        # Fallback pointed straight ahead into the mob! Turn explicitly to the safest rear/flank
        # direction that clears all hard-danger redlines.
        opp = (avoid_f + math.pi) % math.tau
        for delta in (0.0, 0.45, -0.45, 0.90, -0.90, 1.35, -1.35):
            cand_h = (opp + delta) % math.tau
            if not _ray_hits_hard_danger(state, cand_h, in_bounds, xy_ratio=xy_ratio):
                return _finalize(cand_h, 'safe_rear_turn', 'avoid_forward_into_mob')

    # Unconditional hard-danger ray check on `safe_fallback` (P0-1): never run straight into
    # strategic exclusion camps/ruins even when `fallback_heading_fn` points through them.
    final_fb_h = clamp_escape_heading(fb_h, prev_heading, max_turn=eff_max_turn) % math.tau
    if (_ray_hits_hard_danger(state, fb_h, in_bounds, xy_ratio=xy_ratio)
            or _ray_hits_hard_danger(state, final_fb_h, in_bounds, xy_ratio=xy_ratio)):
        fan_deltas = (0.45, -0.45, 0.90, -0.90, 1.35, -1.35, math.pi)
        best_any_clear = None
        for delta in fan_deltas:
            cand_h = (fb_h + delta) % math.tau
            if _ray_hits_hard_danger(state, cand_h, in_bounds, xy_ratio=xy_ratio):
                continue
            away_rad = abs(angle_error(cand_h, avoid_f)) if avoid_f is not None else math.pi
            clamped_h = clamp_escape_heading(cand_h, prev_heading, max_turn=eff_max_turn) % math.tau
            clamped_safe = not _ray_hits_hard_danger(state, clamped_h, in_bounds, xy_ratio=xy_ratio)
            if avoid_f is None or away_rad >= rc.min_away_rad:
                if clamped_safe:
                    return _finalize(cand_h, 'safe_fallback_avoid_danger', 'fallback_hit_hard_danger')
                return dict(
                    heading=cand_h % math.tau,
                    mode='safe_fallback_avoid_danger',
                    reason='fallback_hit_hard_danger_unclamped',
                    anchor=None,
                    river_bank=None,
                    dist=None,
                )
            if best_any_clear is None or away_rad > best_any_clear[0]:
                best_any_clear = (away_rad, cand_h, clamped_safe)
        if best_any_clear is not None:
            _away, cand_h, clamped_safe = best_any_clear
            if clamped_safe:
                return _finalize(cand_h, 'safe_fallback_avoid_danger', 'fallback_hit_hard_danger')
            return dict(
                heading=cand_h % math.tau,
                mode='safe_fallback_avoid_danger',
                reason='fallback_hit_hard_danger_unclamped',
                anchor=None,
                river_bank=None,
                dist=None,
            )

    return _finalize(fb_h, 'safe_fallback', 'fallback_heading')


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
    (Expanded `duskwood_north_escape_bounds` additionally enables Northern Nazferiti River jumps.)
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
        return x <= 0.1550 and y >= 0.2450 and not _duskwood_nw_hard_danger(state)
    return False


def _duskwood_north_river_escape_ok(state, heading):
    """True when jumping perpendicularly North into the Nazferiti River or crossing to Elwynn."""
    if state.get('map_id') != 0:
        return False
    vx, vy = forward_vector(heading % math.tau, DUSKWOOD_XY_RATIO)
    if vy > -0.35:
        return False
    zone = state.get('zone_hash')
    if zone == HASH_ZONE_ELWYNN_FOREST:
        return True
    if zone == HASH_ZONE_DUSKWOOD:
        x, y = state['pos_x'], state['pos_y']
        return (
            0.0920 <= x <= 0.4320
            and y <= duskwood_north_river_y(x) + 0.0650
            and not _duskwood_north_hard_danger(state)
        )
    return False


def _duskwood_nw_corridor_escape_ok(state, heading):
    """Approve perpendicular West River or North Nazferiti River escape corridors in Duskwood NW."""
    if _duskwood_nw_west_river_escape_ok(state, heading):
        return True
    if state.get('map_id') == 0 and state.get('zone_hash') == HASH_ZONE_DUSKWOOD:
        x, y = state['pos_x'], state['pos_y']
        if x <= 0.2050 and y <= duskwood_north_river_y(x) + 0.0550 and not _duskwood_nw_hard_danger(state):
            _vx, vy = forward_vector(heading % math.tau, DUSKWOOD_XY_RATIO)
            return vy < -0.35
    return state.get('zone_hash') == HASH_ZONE_ELWYNN_FOREST


def _duskwood_north_corridor_escape_ok(state, heading):
    """Approve perpendicular West River or North Nazferiti River escape corridors in Duskwood North."""
    return bool(
        _duskwood_nw_west_river_escape_ok(state, heading)
        or _duskwood_north_river_escape_ok(state, heading)
    )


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
    """Fatal hard-danger zones in Duskwood North escape: Elites/Hatchlings/exclusions, east border.

    Strictly forbids Raven Hill Cemetery, Forlorn Rowe, Morbent Fel, Mor'Ladim, Abercrombie shack,
    Black Widow Hatchlings (`y > 0.305` for `x > 0.140`), Sven's Camp tents, and Twilight Grove (`x > 0.432`).
    West River and Northern Nazferiti River water corridors (and Westfall/Elwynn) are ALLOWED for
    perpendicular river-jump disengagement.
    """
    if state.get('map_id') != 0:
        return True
    zone = state.get('zone_hash')
    if zone in (HASH_ZONE_WESTFALL, HASH_ZONE_ELWYNN_FOREST):
        return False
    if zone != HASH_ZONE_DUSKWOOD:
        return True
    x, y = state['pos_x'], state['pos_y']
    if x > 0.4320:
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
duskwood_north_escape_bounds.corridor_escape_fn = _duskwood_north_corridor_escape_ok


def duskwood_north_safe_start_corridor(state):
    """Safe start corridor for expanded Duskwood North patrol entry."""
    return bool(duskwood_north_escape_bounds(state))


def _duskwood_north_inland_fallback(state, *, attempt=0, prev_heading=None):
    """Inland safe fallback for Duskwood North when neither cleared_trail nor near-river applies."""
    if state.get('zone_hash') == HASH_ZONE_WESTFALL:
        return duskwood_nw_escape_heading(state, attempt=attempt, prev_heading=prev_heading)
    x, y = xy(state)
    if x > 0.320:
        east_targets = (
            (0.2650, max(y, 0.2620)),
            (0.2450, max(y, 0.2720)),
            (0.2850, max(y, 0.2580)),
            (0.2200, max(y, 0.2780)),
        )
        h = heading_to((x, y), east_targets[attempt % len(east_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
        return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)
    if x > 0.205:
        mid_targets = (
            (0.1650, max(y, 0.2820)),
            (0.1400, max(y, 0.2860)),
            (0.1140, max(y, 0.2920)),
            (0.1750, max(y, 0.2860)),
        )
        h = heading_to((x, y), mid_targets[attempt % len(mid_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
        return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)
    return _duskwood_nw_inland_fallback(state, attempt=attempt, prev_heading=prev_heading)


def duskwood_north_escape_heading(state, *, attempt=0, prev_heading=None,
                                  cleared_trail=None, avoid_forward_facing=False,
                                  retreat_config=None):
    """Safe retreat heading for Duskwood North: strictly Option A (cleared trail) or Option B (perpendicular river jump).

    Never runs parallel along the riverbank into unknown territory and strictly respects all
    map redlines (Raven Hill, Forlorn Rowe, Abercrombie, Black Widows, Sven's Camp, Twilight Grove).
    """
    dec = choose_safe_retreat_decision(
        state,
        cleared_trail=cleared_trail,
        in_bounds=duskwood_north_escape_bounds,
        fallback_heading_fn=_duskwood_north_inland_fallback,
        attempt=attempt,
        prev_heading=prev_heading,
        avoid_forward_facing=avoid_forward_facing,
        retreat_config=retreat_config,
    )
    return dec['heading']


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


def _duskwood_nw_inland_fallback(state, *, attempt=0, prev_heading=None):
    """Inland safe fallback for Duskwood NW when neither cleared_trail nor near-river applies."""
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
            (max(0.1800, x - 0.025), 0.2920),
            (max(0.1650, x - 0.045), 0.2940),
            (0.1040, 0.2920),
            (max(0.1950, x - 0.018), 0.2920),
        )
        h = heading_to((x, y), lupos_bypass[attempt % len(lupos_bypass)], xy_ratio=DUSKWOOD_XY_RATIO)
    elif x > 0.175 and y <= 0.298:
        safe_y = max(y, 0.2860)
        north_targets = (
            (0.1040, safe_y),
            (0.1040, max(y, 0.3150)),
            (0.1140, max(y, 0.3450)),
            (0.1060, max(y, 0.2950)),
        )
        h = heading_to((x, y), north_targets[attempt % len(north_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
    elif x <= 0.145 and y >= 0.285:
        # West arm: perpendicular West jump into West River (never running parallel down the bank!).
        if 0.3180 <= y <= 0.3620:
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
            (0.0850, max(y + 0.015, 0.2950)),
            (0.1100, 0.3750),
            (0.1040, max(y, 0.3150)),
            (0.1040, max(y, 0.2920)),
        )
        h = heading_to((x, y), elbow_targets[attempt % len(elbow_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
    else:
        fallback_targets = (
            (0.0720, max(y + 0.012, 0.2920)),
            (0.0720, max(y + 0.025, 0.3050)),
            (0.0850, max(y + 0.020, 0.2950)),
            (0.0720, max(y + 0.035, 0.3150)),
        )
        h = heading_to((x, y), fallback_targets[attempt % len(fallback_targets)], xy_ratio=DUSKWOOD_XY_RATIO)
    return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)


def duskwood_nw_escape_heading(state, *, attempt=0, prev_heading=None,
                               cleared_trail=None, avoid_forward_facing=False,
                               retreat_config=None):
    """Emergency escape heading for Duskwood NW: strictly Option A (cleared trail) or Option B (perpendicular river jump).

    Never runs parallel along the west/north riverbank into unknown mobs; jumps perpendicularly
    into the nearest safe river bank (West River or North Nazferiti River) or backtracks along
    `cleared_trail`, strictly clearing Sven's Camp tents, Lupos, Forlorn Rowe, and Raven Hill.
    """
    dec = choose_safe_retreat_decision(
        state,
        cleared_trail=cleared_trail,
        in_bounds=duskwood_nw_escape_bounds,
        fallback_heading_fn=_duskwood_nw_inland_fallback,
        attempt=attempt,
        prev_heading=prev_heading,
        avoid_forward_facing=avoid_forward_facing,
        retreat_config=retreat_config,
    )
    return dec['heading']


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

# ---------------------------------------------------------------------------
# Wetlands: Menethil Harbor town bounds/routes & East Greenbelt escape bounds
# ---------------------------------------------------------------------------
# Menethil Harbor NPCs verified from acore_world.creature + WorldMapArea.dbc:
#   - Shellei Brondir (Gryphon Master, entry 1571): world (-3793.2, -782.052, 9.098) -> map (0.0949, 0.5969)
#   - Innkeeper Helbrek (Deepwater Tavern, entry 1464): world (-3827.93, -831.901, 10.091) -> map (0.1070, 0.6095)
#   - Bethaine Flinthammer (Stable Master outside tavern door): world (-3794.3, -824.9, 9.8) -> map (0.1053, 0.5973)
# Town footprint: x in [0.074, 0.132], y in [0.530, 0.628] (strictly avoids south shore Bluegill Raiders y>=0.635
# and Sludginn Lv30 Rare at (0.126, 0.675), plus east swamp water x>=0.133).

MENETHIL_PLAZA_TO_FLIGHT_MASTER = (
    (0.1010, 0.5962),
    (0.0982, 0.5960),
    (0.0958, 0.5960),
)

MENETHIL_FLIGHT_MASTER_TO_PLAZA = (
    (0.0982, 0.5960),
    (0.1010, 0.5962),
)

MENETHIL_PLAZA_TO_INN_DOOR = (
    (0.1010, 0.5962),
    (0.1045, 0.5960),
    (0.1072, 0.5952),
    (0.1078, 0.5962),
)

MENETHIL_INN_DOOR_TO_HELBREK = (
    (0.1080, 0.5990),
    (0.1080, 0.6012),
    (0.1056, 0.6012),
    (0.1064, 0.6025),
    (0.1064, 0.6058),
    (0.1067, 0.6082),
)

MENETHIL_INN_HELBREK_TO_PLAZA = (
    (0.1064, 0.6058),
    (0.1064, 0.6025),
    (0.1056, 0.6012),
    (0.1080, 0.6012),
    (0.1080, 0.5990),
    (0.1078, 0.5962),
    (0.1072, 0.5952),
    (0.1045, 0.5960),
    (0.1010, 0.5962),
)

# Live-verified dry-land transit from Menethil Harbor Plaza across the NE stone bridge
# (Menethil Sentry path 95530) and north highway (Z>=7.5, clear of crocolisk water Z<0)
# directly into wetlands-greenbelt (P14 / P13).
MENETHIL_PLAZA_TO_WETLANDS_GREENBELT = (
    (0.1045, 0.5955),
    (0.1075, 0.5920),
    (0.1095, 0.5780),
    (0.1105, 0.5620),
    (0.1095, 0.5470),
    (0.1149, 0.5291),
    (0.1196, 0.5154),
    (0.1233, 0.5046),
    (0.1270, 0.5015),
    (0.1420, 0.4840),
    (0.1620, 0.4850),
    (0.1860, 0.4900),
    (0.2060, 0.4960),
    (0.2210, 0.5160),
    (0.2340, 0.4860),
)


MENETHIL_FLIGHT_MASTER_TO_GREENBELT = (
    (0.0952, 0.5967),
    *MENETHIL_FLIGHT_MASTER_TO_PLAZA,
    *MENETHIL_PLAZA_TO_WETLANDS_GREENBELT,
)


def wetlands_greenbelt_transit_bounds(state, *, route=MENETHIL_FLIGHT_MASTER_TO_GREENBELT):
    if state.get('map_id') != 0 or state.get('zone_hash') != HASH_ZONE_WETLANDS:
        return False
    point = state['pos_x'], state['pos_y']
    for a, b in zip(route, route[1:]):
        along, cross, length = project_segment(point, a, b)
        if math.hypot(cross, max(0.0, -along, along - length)) <= 0.002:
            return True
    return False


def wetlands_menethil_bounds(state):
    """Safe town bounds inside Menethil Harbor (Wetlands, map 0)."""
    if state.get('map_id') != 0 or state.get('zone_hash') != HASH_ZONE_WETLANDS:
        return False
    x, y = state['pos_x'], state['pos_y']
    return 0.0740 <= x <= 0.1320 and 0.5300 <= y <= 0.6280


# Wetlands East-of-Menethil Dry-Land Greenbelt (Z >= 8.0, Lv21-25 pure melee raptors/oozes/crocs).
# Strict exclusion boxes protecting against:
#   - Western shallow/deep crocolisk pond (x < 0.214, Z down to -31.6)
#   - NW Fen Dweller shallow pond at (0.2275, 0.4511), Z=3.0
#   - Northern Bluegill Murloc Marsh & Mirelow Lv25 Rare (y < 0.415)
#   - Eastern Mottled Scytheclaw (Lv25-26, x>=0.3058), Razormaw (Lv26-27, x>=0.322),
#     Sarltooth (Lv29), Dragonmaw camp (x>=0.38), and SE Grim Batol (Lv57-62 Elites)
#   - Southern cliffs & Sludginn Lv30 Rare (y > 0.606)
_WETLANDS_GREENBELT_EXCLUSIONS = (
    (0.2180, 0.2360, 0.4400, 0.4640),  # NW Fen Dweller shallow pond (0.2275, 0.4511, Z=3.0)
    (0.3030, 0.4500, 0.4100, 0.6200),  # East ridge: Mottled Scytheclaw Lv25-26 / Razormaw Lv26-27 / Dragonmaw
    (0.1300, 0.2140, 0.4100, 0.6200),  # West crocolisk water pond (Z < 8.0)
    (0.1500, 0.3600, 0.3400, 0.4160),  # North Bluegill Murloc marsh & Mirelow Lv25 Rare
)

_WETLANDS_GREENBELT_ESCAPE_POLYGON = (
    (0.2180, 0.5940),  # V0: SW dry bench (east of water croc at 0.2127,0.5811)
    (0.2420, 0.6050),  # V1: South dry turnaround (north of southern cliffs)
    (0.2440, 0.5580),  # V2: SE-lower raptor bench
    (0.2520, 0.5140),  # V3: Central-east mid bench
    (0.2740, 0.4940),  # V4: East-mid transition (west of Scytheclaw cliff)
    (0.3020, 0.4640),  # V5: NE-south limit (strictly west of Scytheclaw 0.3058)
    (0.3020, 0.4300),  # V6: Far NE corner (strictly west of x>=0.3058 & south of Mirelow)
    (0.2840, 0.4180),  # V7: North-east margin (strictly south of north swamp y<=0.400)
    (0.2580, 0.4260),  # V8: North-mid margin
    (0.2420, 0.4620),  # V9: Inner elbow (strictly east/south of Fen Dweller pond 0.2275,0.4511)
    (0.2240, 0.4840),  # V10: West-mid dry land
    (0.2160, 0.5160),  # V11: West dry edge (east of west crocolisk pond)
    (0.2170, 0.5540),  # V12: SW-west dry edge
)


def wetlands_greenbelt_escape_bounds(state):
    """Dry-land escape bounds for Wetlands Greenbelt (east of Menethil Harbor, Z>=8.0)."""
    if state.get('map_id') != 0 or state.get('zone_hash') != HASH_ZONE_WETLANDS:
        return False
    x, y = state['pos_x'], state['pos_y']
    if not (0.2150 <= x <= 0.3030 and 0.4170 <= y <= 0.6060):
        return False
    for ex0, ex1, ey0, ey1 in _WETLANDS_GREENBELT_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return False
    return _nav_point_in_polygon((x, y), _WETLANDS_GREENBELT_ESCAPE_POLYGON)


def _wetlands_greenbelt_hard_danger(state):
    """Hard redlines in Wetlands Greenbelt: west water croc pond, north murlocs, east Lv26+/Dragonmaw/Grim Batol."""
    if state.get('map_id') != 0 or state.get('zone_hash') != HASH_ZONE_WETLANDS:
        return True
    x, y = state['pos_x'], state['pos_y']
    if x < 0.2140 or x > 0.3030 or y < 0.4160 or y > 0.6060:
        return True
    for ex0, ex1, ey0, ey1 in _WETLANDS_GREENBELT_EXCLUSIONS:
        if ex0 <= x <= ex1 and ey0 <= y <= ey1:
            return True
    return False


wetlands_greenbelt_escape_bounds.bounds_box = (0.2150, 0.3030, 0.4170, 0.6060)
wetlands_greenbelt_escape_bounds.exclusion_boxes = _WETLANDS_GREENBELT_EXCLUSIONS
wetlands_greenbelt_escape_bounds.hard_danger_fn = _wetlands_greenbelt_hard_danger


def wetlands_greenbelt_safe_start_corridor(state):
    """Safe start corridor for Wetlands Greenbelt patrol entry."""
    return bool(wetlands_greenbelt_escape_bounds(state))


def _wetlands_greenbelt_inland_fallback(state, *, attempt=0, prev_heading=None):
    """Inland dry-land retreat fallback inside Wetlands Greenbelt toward central spine."""
    x, y = xy(state)
    if x > 0.2700 or y < 0.4600:
        targets = (
            (0.2520, 0.4840),
            (0.2420, 0.5040),
            (0.2640, 0.4700),
            (0.2360, 0.5220),
        )
    elif y > 0.5550:
        targets = (
            (0.2340, 0.5320),
            (0.2380, 0.5140),
            (0.2280, 0.5480),
            (0.2420, 0.5020),
        )
    else:
        targets = (
            (0.2440, 0.4980),
            (0.2340, 0.5280),
            (0.2560, 0.4820),
            (0.2320, 0.5560),
        )
    h = heading_to((x, y), targets[attempt % len(targets)], xy_ratio=WETLANDS_XY_RATIO)
    return clamp_escape_heading(h, prev_heading, max_turn=math.pi / 2)


def wetlands_greenbelt_escape_heading(state, *, attempt=0, prev_heading=None,
                                      cleared_trail=None, avoid_forward_facing=False,
                                      retreat_config=None):
    """Safe retreat heading for Wetlands Greenbelt (cleared trail first, inland spine fallback)."""
    dec = choose_safe_retreat_decision(
        state,
        cleared_trail=cleared_trail,
        in_bounds=wetlands_greenbelt_escape_bounds,
        fallback_heading_fn=_wetlands_greenbelt_inland_fallback,
        attempt=attempt,
        prev_heading=prev_heading,
        avoid_forward_facing=avoid_forward_facing,
        retreat_config=retreat_config,
    )
    return dec['heading']


# Ironforge, 2026-12-10: one-way, living character, confirmed on screen.
# Start at the northwest dead end on the lower grate. The turn at the lower
# landing is required: do not trim by nearest XY or reverse from the plaza.
IRONFORGE_NW_GRATE_ASCENT = (
    (0.23879, 0.34894),  # lower grate, dead end
    (0.23928, 0.37568),
    (0.23479, 0.42232),
    (0.23416, 0.43247),
    (0.23653, 0.43700),  # low metal landing
    (0.23874, 0.42348),  # on the slope
    (0.23784, 0.40606),
    (0.24128, 0.38479),  # near upper lip
    (0.24474, 0.36330),
    (0.24816, 0.34205),  # level plaza beyond the rim
)

# Conservative exclusion for ordinary street shortcuts in this surveyed area.
# It includes the ramp itself; the ascent is a separate, ordered route.
# This box is not a survey of every trench around the city.
IRONFORGE_NW_GRATE_EXCLUSION = (0.225, 0.246, 0.347, 0.445)

IRONFORGE_XY_RATIO = 1 / 1.4985
IRONFORGE_FM_TO_TRAINER = (
    (.56063,.47948), (.565,.478), (.573,.466), (.570,.455), (.574,.438), (.582,.436),
    (.5856,.4224), (.5893,.4044), (.5748,.3821), (.572,.378), (.575,.371),
    (.5696,.3608), (.560,.3521), (.5421,.3716), (.525,.400), (.5044,.4202),
    (.4905,.4392), (.4874,.4504), (.4842,.4589), (.46775,.47735), (.44445,.46271),
    (.42704,.45177), (.40696,.46744), (.40066,.48124), (.38979,.47816),
    (.3913,.4714), (.396,.4335), (.3917,.3988), (.3795,.3814), (.3652,.3889),
    (.3576,.3735), (.34246,.33603), (.3482,.2991), (.36214,.28966), (.35558,.26438),
    (.34272,.244), (.33039,.22229), (.3144,.2269), (.29326,.23175),
    (.26893,.22269), (.26183,.19670), (.25069,.18085), (.23825,.16818),
    (.253,.169), (.263,.176), (.274,.167), (.2883,.1525), (.283,.130),
    (.2775,.108), (.2735,.092), (.2728,.0865), (.269,.082), (.266,.0745), (.2645,.0705),
)
# Candidate reverse replay; the merchant is a separate stop at the plaza.
IRONFORGE_TRAINER_TO_FM = tuple(reversed(IRONFORGE_FM_TO_TRAINER))


def ironforge_street_leg_avoids_nw_grate(state, destination):
    """Reject wrong-zone legs and any segment touching the surveyed trench box."""
    if state.get('map_id') != 0 or state.get('zone_hash') != HASH_ZONE_IRONFORGE:
        return False
    start = xy(state)
    end = tuple(destination)
    if len(end) != 2 or not all(math.isfinite(v) and 0 <= v <= 1 for v in (*start, *end)):
        return False
    x0, x1, y0, y1 = IRONFORGE_NW_GRATE_EXCLUSION
    enter, leave = 0.0, 1.0
    for origin, target, lo, hi in zip(start, end, (x0, y0), (x1, y1)):
        delta = target - origin
        if delta == 0:
            if not lo <= origin <= hi:
                return True
            continue
        near, far = sorted(((lo - origin) / delta, (hi - origin) / delta))
        enter, leave = max(enter, near), min(leave, far)
        if enter > leave:
            return True
    return False
