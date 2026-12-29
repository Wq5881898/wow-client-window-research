"""Layered bounded Detour obstacle-avoidance state machine for WoW 3.3.5a client navigation.

Designed under the read-only telemetry probe + external-input boundary (no memory reading,
no in-game navmesh API), combining the bounded/checkpointed principles from offline Detour
navigation with real-displacement verification on normalized 2D map coordinates:

  Layer 1 (Small ledge / stump / low fence):
    - Single bounded `jump_forward` (`VK_W` + `VK_SPACE`), verified by real `world_dist`
      displacement (`>= min_progress`). Fast recovery without extra turning.

  Layer 2 (True obstacle: tree trunk, building wall, fence corner, steep slope):
    - Triggered automatically when Layer 1 displacement `< min_progress` (or `skip_jump=True`).
    - Computes left/right tangent headings (`+-65..90 deg`, default `78 deg`) perpendicular to
      the original heading toward `goal`, scoring candidate sides against `in_bounds` and
      `exclusion_boxes` so the safer in-bounds side farther from exclusion zones is tried first.
    - Executes a bounded arc detour on the preferred side:
        1) Brief backoff (`VK_S`, default `0.25s`) to unstick from collision geometry;
        2) Closed-loop turn to the tangent heading;
        3) Lateral advance (`VK_W`, default `1.5s`, clamped to `1.2..2.0s`) with real
           displacement check (`>= detour_min_progress`);
        4) Turn back toward the original goal/heading and advance (`1.2..2.0s`) to rejoin.
    - If the preferred side is blocked (displacement below threshold), automatically switches
      once to the opposite eligible side (`left -> right` or `right -> left`). Never wall-grinds
      or loops indefinitely.
    - Strictly respects `in_bounds`, `exclusion_boxes`, and aborts immediately on combat,
      death, UI menus, or runtime stop.

  Layer 3 (Wide / Reverse Detour — steep cliff, terrace wall, cul-de-sac, massive obstacle):
    - Optional (`wide_detour=True`) escalation when Layer 2 fails (`layer2_failed` or
      `rejoin_blocked` on both sides).
    - Instead of grinding against a cliff base or wide barrier, executes a bounded
      reverse-and-flank arc on each eligible side:
        1) Reverse pullback along `(base_heading + pi +- 25 deg)` for `wide_retreat_s`
           (default `3.0s`, clamped `2.0..5.0s`) to exit the cliff pocket / dead-end;
        2) Wide lateral sweep perpendicular to `base_heading` for `wide_flank_s`
           (default `3.5s`, clamped `2.0..6.0s`) to clear the barrier width and find a ramp;
        3) Turn back toward `goal` and advance (`wide_rejoin_s`, default `2.0s`) with real
           displacement verification.
    - Strictly bounded, respects `in_bounds` / `exclusion_boxes` / `_safe`, never loops.
"""
import math
import time

from client_timed_key import TimedKey

from .constants import (
    DEFAULT_WALK_Y_RATE,
    ELWYNN_XY_RATIO,
    VK_A,
    VK_D,
    VK_S,
    VK_SPACE,
    VK_W,
)
from .navigation import forward_vector, heading_to, turn_to, world_dist, xy

DEFAULT_DETOUR_TANGENT_RAD = math.radians(78.0)
MIN_DETOUR_TANGENT_RAD = math.radians(65.0)
MAX_DETOUR_TANGENT_RAD = math.radians(90.0)
DEFAULT_BACKOFF_S = 0.25
DEFAULT_LATERAL_S = 1.5
DEFAULT_REJOIN_S = 1.5
MIN_DETOUR_LEG_S = 1.2
MAX_DETOUR_LEG_S = 2.0
DEFAULT_WIDE_RETREAT_S = 3.0
MIN_WIDE_RETREAT_S = 2.0
MAX_WIDE_RETREAT_S = 5.0
DEFAULT_WIDE_FLANK_S = 3.5
MIN_WIDE_FLANK_S = 2.0
MAX_WIDE_FLANK_S = 6.0
DEFAULT_WIDE_REJOIN_S = 2.0
DEFAULT_WIDE_REVERSE_ANGLE_RAD = math.radians(150.0)


def _resolve_exclusion_boxes(in_bounds=None, exclusion_boxes=()):
    """Collect explicit exclusion boxes plus any attached to `in_bounds`."""
    merged = []
    seen = set()
    for src in (exclusion_boxes or (), getattr(in_bounds, 'exclusion_boxes', ()) or ()):
        for box in src:
            key = tuple(float(v) for v in box)
            if len(key) == 4 and key not in seen:
                seen.add(key)
                merged.append(key)
    return tuple(merged)


def _point_in_exclusion_boxes(pt, exclusion_boxes):
    """Return True if normalized map point `pt=(x, y)` lies inside any exclusion box."""
    px, py = pt
    for ex0, ex1, ey0, ey1 in exclusion_boxes:
        if ex0 <= px <= ex1 and ey0 <= py <= ey1:
            return True
    return False


def _min_exclusion_clearance(pt, exclusion_boxes, xy_ratio=ELWYNN_XY_RATIO):
    """Minimum aspect-corrected distance from `pt` to any exclusion box (0.0 if inside)."""
    if not exclusion_boxes:
        return 1e9
    px, py = pt
    best = 1e9
    for ex0, ex1, ey0, ey1 in exclusion_boxes:
        cx = min(max(px, ex0), ex1)
        cy = min(max(py, ey0), ey1)
        dist = world_dist((px, py), (cx, cy), xy_ratio)
        if dist < best:
            best = dist
    return best


def _probe_point(origin, heading, dist, xy_ratio=ELWYNN_XY_RATIO):
    """Project `origin` along `heading` by aspect-corrected `world_dist == dist`."""
    fx, fy = forward_vector(heading, xy_ratio)
    return (origin[0] + fx * dist, origin[1] + fy * dist)


def _state_with_xy(state, pt):
    """Build a synthetic telemetry dict at `pt=(x, y)` for `in_bounds` probing."""
    out = dict(state or {})
    out['pos_x'] = float(pt[0])
    out['pos_y'] = float(pt[1])
    return out


def pick_detour_side_order(
    origin,
    target_heading,
    *,
    state=None,
    in_bounds=None,
    exclusion_boxes=(),
    probe_dist=None,
    tangent_angle_rad=DEFAULT_DETOUR_TANGENT_RAD,
    xy_ratio=ELWYNN_XY_RATIO,
    preferred_side=None,
    nav3d=None,
    zone_hash=None,
    max_drop_yd=2.5,
):
    """Rank `'left'` vs `'right'` tangent detour sides by `in_bounds` & exclusion clearance.

    Returns `(ordered_sides, diagnostics)` where `ordered_sides` contains at most two
    eligible sides (`'left'`, `'right'`) in priority order, excluding any side whose
    lateral probe immediately violates `in_bounds` or enters an exclusion box when the
    origin itself is currently inside bounds.
    """
    angle = max(MIN_DETOUR_TANGENT_RAD, min(MAX_DETOUR_TANGENT_RAD, float(tangent_angle_rad)))
    dist = float(probe_dist) if probe_dist is not None else (DEFAULT_LATERAL_S * DEFAULT_WALK_Y_RATE)
    excl = _resolve_exclusion_boxes(in_bounds, exclusion_boxes)
    origin_in_bounds = True if in_bounds is None else bool(in_bounds(_state_with_xy(state, origin)))

    diagnostics = {}
    scored = []
    for side in ('left', 'right'):
        sign = 1.0 if side == 'left' else -1.0
        side_heading = (target_heading + sign * angle) % math.tau
        mid_lat = _probe_point(origin, side_heading, 0.5 * dist, xy_ratio)
        end_lat = _probe_point(origin, side_heading, dist, xy_ratio)
        end_rejoin = _probe_point(end_lat, target_heading, dist, xy_ratio)

        lat_excluded = (
            _point_in_exclusion_boxes(mid_lat, excl)
            or _point_in_exclusion_boxes(end_lat, excl)
        )
        rejoin_excluded = _point_in_exclusion_boxes(end_rejoin, excl)

        if in_bounds is None:
            lat_in_bounds = not lat_excluded
            rejoin_in_bounds = not rejoin_excluded
            any_in_bounds = lat_in_bounds or rejoin_in_bounds
        else:
            mid_ok = bool(in_bounds(_state_with_xy(state, mid_lat))) and not _point_in_exclusion_boxes(mid_lat, excl)
            end_ok = bool(in_bounds(_state_with_xy(state, end_lat))) and not _point_in_exclusion_boxes(end_lat, excl)
            rej_ok = bool(in_bounds(_state_with_xy(state, end_rejoin))) and not rejoin_excluded
            lat_in_bounds = mid_ok and end_ok
            rejoin_in_bounds = rej_ok
            any_in_bounds = mid_ok or end_ok or rej_ok

        clearance = min(
            _min_exclusion_clearance(mid_lat, excl, xy_ratio),
            _min_exclusion_clearance(end_lat, excl, xy_ratio),
            _min_exclusion_clearance(end_rejoin, excl, xy_ratio),
        )
        lat_clearance = min(
            _min_exclusion_clearance(mid_lat, excl, xy_ratio),
            _min_exclusion_clearance(end_lat, excl, xy_ratio),
        )

        # 3D bridge/cliff drop-off guard (HR-031): veto any lateral strafe side whose
        # 3D navmesh probe falls off an unrailed bridge, pier, ramp, or cliff ledge.
        lat_3d_unsafe = False
        lat_3d_reason = 'unchecked'
        eff_zone = zone_hash if zone_hash is not None else (state.get('zone_hash') if isinstance(state, dict) else None)
        if nav3d is not None and eff_zone is not None and getattr(nav3d, 'available', lambda: False)() and hasattr(nav3d, 'probe_lateral_safety_norm'):
            for probe_pt in (mid_lat, end_lat):
                try:
                    p3d = nav3d.probe_lateral_safety_norm(
                        origin, probe_pt, eff_zone, max_drop_yd=max_drop_yd,
                    )
                except Exception:
                    p3d = dict(safe=True, reason='probe_exception')
                if isinstance(p3d, dict) and not p3d.get('safe', True):
                    lat_3d_unsafe = True
                    lat_3d_reason = str(p3d.get('reason') or '3d_unsafe')
                    break

        # Strict boundary respect: if currently inside bounds, never pick a side whose
        # lateral probe leaves `in_bounds`, enters an exclusion box, or drops off a 3D ledge.
        eligible = (not lat_excluded) and (not lat_3d_unsafe) and (lat_in_bounds if origin_in_bounds else True)
        diagnostics[side] = dict(
            tangent_heading=round(side_heading, 4),
            mid_lat=[round(mid_lat[0], 6), round(mid_lat[1], 6)],
            end_lat=[round(end_lat[0], 6), round(end_lat[1], 6)],
            end_rejoin=[round(end_rejoin[0], 6), round(end_rejoin[1], 6)],
            lat_in_bounds=bool(lat_in_bounds),
            rejoin_in_bounds=bool(rejoin_in_bounds),
            lat_excluded=bool(lat_excluded),
            rejoin_excluded=bool(rejoin_excluded),
            lat_3d_unsafe=bool(lat_3d_unsafe),
            lat_3d_reason=lat_3d_reason,
            clearance=round(clearance, 6) if clearance < 1e8 else None,
            eligible=bool(eligible),
        )
        if not eligible:
            continue

        pref_rank = 1 if (preferred_side is not None and side == preferred_side) else (1 if preferred_side is None and side == 'left' else 0)
        scored.append((
            1 if (lat_in_bounds and rejoin_in_bounds and not rejoin_excluded) else 0,
            1 if lat_in_bounds else 0,
            1 if any_in_bounds else 0,
            round(clearance, 6),
            round(lat_clearance, 6),
            pref_rank,
            side,
        ))

    scored.sort(reverse=True)
    ordered = [item[-1] for item in scored]
    return ordered, diagnostics


def _hold_key_bounded(
    vk,
    duration_s,
    *,
    read,
    send,
    safe_fn,
    area_ok_fn=None,
    stop_pos_fn=None,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Hold a single movement key under a bounded `TimedKey` lease with live safety/bounds gating."""
    stop_reason = 'completed'
    with lease_type(lambda down: send(vk, down), duration_s) as lease:
        while not lease.expired.wait(0.035):
            cur = read()
            if not safe_fn(cur):
                return cur, 'aborted_gate'
            if area_ok_fn is not None and not area_ok_fn(cur):
                stop_reason = 'bounds_stop'
                break
            if stop_pos_fn is not None and stop_pos_fn(cur):
                stop_reason = 'goal_reached'
                break
    sleep(0.06)
    after = read()
    if not safe_fn(after):
        return after, 'aborted_gate'
    return after, stop_reason


def attempt_detour_unstuck(
    state,
    *,
    goal=None,
    target_heading=None,
    read,
    send,
    running=lambda: True,
    allowed=None,
    stop_if=None,
    in_bounds=None,
    exclusion_boxes=(),
    xy_ratio=ELWYNN_XY_RATIO,
    min_progress=0.00020,
    detour_min_progress=0.00045,
    skip_jump=False,
    tangent_angle_rad=DEFAULT_DETOUR_TANGENT_RAD,
    backoff_s=DEFAULT_BACKOFF_S,
    lateral_s=DEFAULT_LATERAL_S,
    rejoin_s=DEFAULT_REJOIN_S,
    walk_rate=DEFAULT_WALK_Y_RATE,
    preferred_side=None,
    arrival_radius=0.00050,
    wide_detour=False,
    wide_retreat_s=DEFAULT_WIDE_RETREAT_S,
    wide_flank_s=DEFAULT_WIDE_FLANK_S,
    wide_rejoin_s=DEFAULT_WIDE_REJOIN_S,
    wide_reverse_angle_rad=DEFAULT_WIDE_REVERSE_ANGLE_RAD,
    nav3d=None,
    zone_hash=None,
    max_drop_yd=2.5,
    wall_follow_fallback=False,
    strafe_first=False,
    strafe_s=0.75,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
    turn_fn=None,
):
    """Execute layered obstacle avoidance (Layer 1 jump -> Layer 2 lateral arc -> optional Layer 3 wide reverse detour).

    Returns a structured dict containing:
      ok: bool (True if verified real displacement cleared the obstacle safely)
      stage: 'layer1_jump' | 'layer2_detour' | 'layer2_failed' | 'layer2_bounds_blocked'
             | 'layer3_wide_detour' | 'layer3_failed' | 'aborted_gate'
      method: 'jump_forward' | 'detour_left' | 'detour_right' | 'wide_detour_left'
              | 'wide_detour_right' | 'detour_blocked' | 'detour_bounds_blocked' | 'aborted_gate'
      side: None | 'left' | 'right'
      moved: total world_dist displacement from initial stall position
      jump_moved: Layer 1 displacement (0.0 if skipped)
      origin: [x, y]
      after_pos: [x, y]
      attempts: list of per-side detour diagnostics
      side_scores: boundary/exclusion scoring diagnostics for left & right
      state: latest telemetry frame
    """
    origin = xy(state)
    excl = _resolve_exclusion_boxes(in_bounds, exclusion_boxes)
    turn_impl = turn_fn or turn_to

    lat_s = max(MIN_DETOUR_LEG_S, min(MAX_DETOUR_LEG_S, float(lateral_s)))
    rej_s = max(MIN_DETOUR_LEG_S, min(MAX_DETOUR_LEG_S, float(rejoin_s)))
    back_s = max(0.10, min(0.50, float(backoff_s)))
    tangent_rad = max(MIN_DETOUR_TANGENT_RAD, min(MAX_DETOUR_TANGENT_RAD, float(tangent_angle_rad)))

    def _safe(st):
        if not running():
            return False
        if stop_if is not None and stop_if(st):
            return False
        if allowed is not None:
            return bool(allowed(st))
        return bool(
            not st.get('dead')
            and not st.get('combat')
            and not st.get('chat_open')
            and not st.get('game_menu')
        )

    def _in_safe_area(st):
        pt = xy(st)
        if _point_in_exclusion_boxes(pt, excl):
            return False
        if in_bounds is not None and not in_bounds(st):
            return False
        return True

    if not _safe(state):
        return dict(
            ok=False,
            stage='aborted_gate',
            method='aborted_gate',
            side=None,
            moved=0.0,
            jump_moved=0.0,
            origin=list(origin),
            after_pos=list(origin),
            attempts=[],
            side_scores={},
            state=state,
        )

    if target_heading is None:
        if goal is not None:
            base_heading = heading_to(origin, goal, xy_ratio)
        else:
            base_heading = float(state.get('facing', 0.0)) % math.tau
    else:
        base_heading = float(target_heading) % math.tau

    cur_state = state
    enforce_bounds = (in_bounds is not None or bool(excl)) and _in_safe_area(cur_state)
    area_guard = _in_safe_area if enforce_bounds else None
    goal_stop = (lambda s: world_dist(xy(s), goal, xy_ratio) <= arrival_radius) if goal is not None else None

    # ── Layer 1: Small ledge / stump -> quick forward jump ──────────────────
    jump_moved = 0.0
    if not skip_jump:
        aborted_in_jump = False
        with lease_type(lambda down: send(VK_W, down), 0.55) as lease:
            sleep(0.06)
            if running():
                with lease_type(lambda down: send(VK_SPACE, down), 0.08):
                    sleep(0.08)
            while not lease.expired.wait(0.035):
                cur = read()
                if not _safe(cur):
                    cur_state = cur
                    aborted_in_jump = True
                    break
                if area_guard is not None and not area_guard(cur):
                    break
                if goal_stop is not None and goal_stop(cur):
                    break
        # Wait for landing / slope slide-back settle before measuring real displacement.
        settle_deadline = clock() + 0.45
        sleep(0.22)
        if not aborted_in_jump:
            cur_state = read()
            while (
                _safe(cur_state)
                and float(cur_state.get('speed') or 0.0) > 0.05
                and clock() < settle_deadline
            ):
                sleep(0.06)
                cur_state = read()
        jump_moved = world_dist(origin, xy(cur_state), xy_ratio)
        jump_goal_ok = (
            True
            if goal is None
            else (world_dist(origin, goal, xy_ratio) - world_dist(xy(cur_state), goal, xy_ratio)) >= min_progress
        )
        if aborted_in_jump or not _safe(cur_state):
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=None,
                moved=round(jump_moved, 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=[],
                side_scores={},
                state=cur_state,
            )
        if jump_moved >= min_progress and jump_goal_ok:
            return dict(
                ok=True,
                stage='layer1_jump',
                method='jump_forward',
                side=None,
                moved=round(jump_moved, 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=[],
                side_scores={},
                state=cur_state,
            )

    # ── Layer 1.5: Fast lateral strafe (~5 yd via A/D) for tree trunks & slopes ─
    probe_dist = lat_s * float(walk_rate)
    side_order, side_scores = pick_detour_side_order(
        xy(cur_state),
        base_heading,
        state=cur_state,
        in_bounds=in_bounds,
        exclusion_boxes=excl,
        probe_dist=probe_dist,
        tangent_angle_rad=tangent_rad,
        xy_ratio=xy_ratio,
        preferred_side=preferred_side,
        nav3d=nav3d,
        zone_hash=zone_hash,
        max_drop_yd=max_drop_yd,
    )
    # 3D drop-off probes inside pick_detour_side_order can exceed FrameGuard.max_age (0.7s);
    # re-prime advancing telemetry frames before sending any movement key so send_key never
    # raises 'input prohibited without fresh foreground observation'.
    if nav3d is not None:
        for _refresh_i in range(12):
            try:
                cur_state = read()
                break
            except RuntimeError as _exc:
                if str(_exc) not in ('waiting for advancing game frames', 'capture interrupted'):
                    raise
                sleep(0.06)
        if not _safe(cur_state):
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=None,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=[],
                side_scores=side_scores,
                state=cur_state,
            )
    if strafe_first and side_order:
        s_dur = max(0.45, min(1.20, float(strafe_s)))
        for s_side in side_order:
            s_vk = VK_A if s_side == 'left' else VK_D
            s_start = xy(cur_state)
            aborted_s = False
            with lease_type(lambda down, k=s_vk: send(k, down), s_dur) as lease:
                while not lease.expired.wait(0.04):
                    cur = read()
                    cur_state = cur
                    if not _safe(cur) or (area_guard is not None and not area_guard(cur)):
                        aborted_s = not _safe(cur)
                        break
            if aborted_s or not _safe(cur_state):
                return dict(
                    ok=False,
                    stage='aborted_gate',
                    method='aborted_gate',
                    side=s_side,
                    moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                    jump_moved=round(jump_moved, 6),
                    origin=list(origin),
                    after_pos=list(xy(cur_state)),
                    attempts=[],
                    side_scores=side_scores,
                    state=cur_state,
                )
            lat_moved = world_dist(s_start, xy(cur_state), xy_ratio)
            if lat_moved >= min_progress:
                # Verify we can now advance forward cleanly past the tree trunk / slope.
                fwd_start = xy(cur_state)
                with lease_type(lambda down: send(VK_W, down), 0.45) as lease:
                    while not lease.expired.wait(0.04):
                        cur = read()
                        cur_state = cur
                        if not _safe(cur) or (area_guard is not None and not area_guard(cur)):
                            aborted_s = not _safe(cur)
                            break
                        if goal_stop is not None and goal_stop(cur):
                            break
                if aborted_s or not _safe(cur_state):
                    return dict(
                        ok=False,
                        stage='aborted_gate',
                        method='aborted_gate',
                        side=s_side,
                        moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                        jump_moved=round(jump_moved, 6),
                        origin=list(origin),
                        after_pos=list(xy(cur_state)),
                        attempts=[],
                        side_scores=side_scores,
                        state=cur_state,
                    )
                fwd_moved = world_dist(fwd_start, xy(cur_state), xy_ratio)
                total_moved = world_dist(origin, xy(cur_state), xy_ratio)
                if fwd_moved >= min_progress and total_moved >= min_progress:
                    return dict(
                        ok=True,
                        stage='layer1_strafe',
                        method='strafe_' + s_side,
                        side=s_side,
                        moved=round(total_moved, 6),
                        jump_moved=round(jump_moved, 6),
                        origin=list(origin),
                        after_pos=list(xy(cur_state)),
                        attempts=[dict(side=s_side, lat_moved=round(lat_moved, 6), fwd_moved=round(fwd_moved, 6))],
                        side_scores=side_scores,
                        state=cur_state,
                    )

    # ── Layer 2: True obstacle -> bounded lateral arc detour ────────────────
    if not side_order:
        return dict(
            ok=False,
            stage='layer2_bounds_blocked',
            method='detour_bounds_blocked',
            side=None,
            moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
            jump_moved=round(jump_moved, 6),
            origin=list(origin),
            after_pos=list(xy(cur_state)),
            attempts=[],
            side_scores=side_scores,
            state=cur_state,
        )

    attempts = []
    for side in side_order:
        if not _safe(cur_state):
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        sign = 1.0 if side == 'left' else -1.0
        tangent_heading = (base_heading + sign * tangent_rad) % math.tau
        attempt_rec = dict(
            side=side,
            tangent_heading=round(tangent_heading, 4),
            start_pos=list(xy(cur_state)),
            backoff_moved=0.0,
            lateral_moved=0.0,
            rejoin_moved=0.0,
            outcome='init',
        )

        # 2a. Brief backoff (0.25s) to separate from wall / trunk collision box.
        backoff_start = xy(cur_state)
        cur_state, back_reason = _hold_key_bounded(
            VK_S,
            back_s,
            read=read,
            send=send,
            safe_fn=_safe,
            area_ok_fn=area_guard,
            sleep=sleep,
            lease_type=lease_type,
        )
        attempt_rec['backoff_moved'] = round(world_dist(backoff_start, xy(cur_state), xy_ratio), 6)
        if back_reason == 'aborted_gate':
            attempt_rec['outcome'] = 'aborted_backoff'
            attempts.append(attempt_rec)
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        # 2b. Turn to tangent heading (+-65..90 deg).
        turn_impl(
            tangent_heading,
            cur_state,
            read=read,
            send=send,
            allowed=_safe,
            tolerance=0.16,
            timeout=2.0,
            clock=clock,
            lease_type=lease_type,
        )
        cur_state = read()
        if not _safe(cur_state):
            attempt_rec['outcome'] = 'aborted_tangent_turn'
            attempts.append(attempt_rec)
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        # 2c. Lateral advance (1.2-2.0s) and verify real displacement.
        lat_start = xy(cur_state)
        cur_state, lat_reason = _hold_key_bounded(
            VK_W,
            lat_s,
            read=read,
            send=send,
            safe_fn=_safe,
            area_ok_fn=area_guard,
            stop_pos_fn=goal_stop,
            sleep=sleep,
            lease_type=lease_type,
        )
        lat_moved = world_dist(lat_start, xy(cur_state), xy_ratio)
        attempt_rec['lateral_moved'] = round(lat_moved, 6)
        attempt_rec['lateral_stop_reason'] = lat_reason
        if lat_reason == 'aborted_gate':
            attempt_rec['outcome'] = 'aborted_lateral'
            attempts.append(attempt_rec)
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )
        if lat_reason == 'goal_reached':
            total_moved = world_dist(origin, xy(cur_state), xy_ratio)
            attempt_rec['outcome'] = 'cleared_on_lateral'
            attempt_rec['end_pos'] = list(xy(cur_state))
            attempts.append(attempt_rec)
            return dict(
                ok=True,
                stage='layer2_detour',
                method=f'detour_{side}',
                side=side,
                moved=round(total_moved, 6),
                jump_moved=round(jump_moved, 6),
                lateral_moved=round(lat_moved, 6),
                rejoin_moved=0.0,
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )
        if lat_moved < detour_min_progress:
            attempt_rec['outcome'] = 'lateral_blocked'
            attempt_rec['end_pos'] = list(xy(cur_state))
            attempts.append(attempt_rec)
            continue

        # 2d. Cut back toward original goal / heading (1.2-2.0s) and verify progress.
        rejoin_heading = heading_to(xy(cur_state), goal, xy_ratio) if goal is not None else base_heading
        attempt_rec['rejoin_heading'] = round(rejoin_heading, 4)
        turn_impl(
            rejoin_heading,
            cur_state,
            read=read,
            send=send,
            allowed=_safe,
            tolerance=0.16,
            timeout=2.0,
            clock=clock,
            lease_type=lease_type,
        )
        cur_state = read()
        if not _safe(cur_state):
            attempt_rec['outcome'] = 'aborted_rejoin_turn'
            attempts.append(attempt_rec)
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        rejoin_start = xy(cur_state)
        cur_state, rej_reason = _hold_key_bounded(
            VK_W,
            rej_s,
            read=read,
            send=send,
            safe_fn=_safe,
            area_ok_fn=area_guard,
            stop_pos_fn=goal_stop,
            sleep=sleep,
            lease_type=lease_type,
        )
        rejoin_moved = world_dist(rejoin_start, xy(cur_state), xy_ratio)
        total_moved = world_dist(origin, xy(cur_state), xy_ratio)
        attempt_rec['rejoin_moved'] = round(rejoin_moved, 6)
        attempt_rec['rejoin_stop_reason'] = rej_reason
        attempt_rec['end_pos'] = list(xy(cur_state))
        if rej_reason == 'aborted_gate':
            attempt_rec['outcome'] = 'aborted_rejoin'
            attempts.append(attempt_rec)
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(total_moved, 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        reached_goal = bool(goal is not None and world_dist(xy(cur_state), goal, xy_ratio) <= arrival_radius)
        if (rejoin_moved >= min_progress or reached_goal) and total_moved >= detour_min_progress:
            attempt_rec['outcome'] = 'cleared'
            attempts.append(attempt_rec)
            return dict(
                ok=True,
                stage='layer2_detour',
                method=f'detour_{side}',
                side=side,
                moved=round(total_moved, 6),
                jump_moved=round(jump_moved, 6),
                lateral_moved=round(lat_moved, 6),
                rejoin_moved=round(rejoin_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        attempt_rec['outcome'] = 'rejoin_blocked'
        attempts.append(attempt_rec)

    if not wide_detour:
        return dict(
            ok=False,
            stage='layer2_failed',
            method='detour_blocked',
            side=None,
            moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
            jump_moved=round(jump_moved, 6),
            origin=list(origin),
            after_pos=list(xy(cur_state)),
            attempts=attempts,
            side_scores=side_scores,
            state=cur_state,
        )

    # ── Layer 3: Wide / Reverse Detour (steep cliff, terrace wall, cul-de-sac) ──
    w_retreat_s = max(MIN_WIDE_RETREAT_S, min(MAX_WIDE_RETREAT_S, float(wide_retreat_s)))
    w_flank_s = max(MIN_WIDE_FLANK_S, min(MAX_WIDE_FLANK_S, float(wide_flank_s)))
    w_rejoin_s = max(MIN_DETOUR_LEG_S, min(MAX_WIDE_FLANK_S, float(wide_rejoin_s)))
    rev_angle = max(math.radians(120.0), min(math.pi, float(wide_reverse_angle_rad)))
    wide_attempts = []

    for side in side_order:
        if not _safe(cur_state):
            return dict(
                ok=False,
                stage='aborted_gate',
                method='aborted_gate',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                wide_attempts=wide_attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        sign = 1.0 if side == 'left' else -1.0
        retreat_heading = (base_heading + sign * rev_angle) % math.tau
        flank_heading = (base_heading + sign * (0.5 * math.pi)) % math.tau
        w_rec = dict(
            side=side,
            retreat_heading=round(retreat_heading, 4),
            flank_heading=round(flank_heading, 4),
            start_pos=list(xy(cur_state)),
            retreat_moved=0.0,
            flank_moved=0.0,
            rejoin_moved=0.0,
            outcome='init',
        )

        # 3a. Reverse-oblique pullback out of the cliff base / dead-end pocket.
        turn_impl(
            retreat_heading,
            cur_state,
            read=read,
            send=send,
            allowed=_safe,
            tolerance=0.18,
            timeout=2.2,
            clock=clock,
            lease_type=lease_type,
        )
        cur_state = read()
        if not _safe(cur_state):
            w_rec['outcome'] = 'aborted_retreat_turn'
            wide_attempts.append(w_rec)
            return dict(
                ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6), origin=list(origin),
                after_pos=list(xy(cur_state)), attempts=attempts,
                wide_attempts=wide_attempts, side_scores=side_scores, state=cur_state,
            )

        retreat_start = xy(cur_state)
        cur_state, ret_reason = _hold_key_bounded(
            VK_W, w_retreat_s, read=read, send=send,
            safe_fn=_safe, area_ok_fn=area_guard, stop_pos_fn=goal_stop,
            sleep=sleep, lease_type=lease_type,
        )
        ret_moved = world_dist(retreat_start, xy(cur_state), xy_ratio)
        w_rec['retreat_moved'] = round(ret_moved, 6)
        w_rec['retreat_stop_reason'] = ret_reason
        if ret_reason == 'aborted_gate':
            w_rec['outcome'] = 'aborted_retreat'
            wide_attempts.append(w_rec)
            return dict(
                ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6), origin=list(origin),
                after_pos=list(xy(cur_state)), attempts=attempts,
                wide_attempts=wide_attempts, side_scores=side_scores, state=cur_state,
            )

        # 3b. Wide perpendicular flank sweep to clear barrier width / reach ramp.
        turn_impl(
            flank_heading,
            cur_state,
            read=read,
            send=send,
            allowed=_safe,
            tolerance=0.18,
            timeout=2.2,
            clock=clock,
            lease_type=lease_type,
        )
        cur_state = read()
        if not _safe(cur_state):
            w_rec['outcome'] = 'aborted_flank_turn'
            wide_attempts.append(w_rec)
            return dict(
                ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6), origin=list(origin),
                after_pos=list(xy(cur_state)), attempts=attempts,
                wide_attempts=wide_attempts, side_scores=side_scores, state=cur_state,
            )

        flank_start = xy(cur_state)
        cur_state, flk_reason = _hold_key_bounded(
            VK_W, w_flank_s, read=read, send=send,
            safe_fn=_safe, area_ok_fn=area_guard, stop_pos_fn=goal_stop,
            sleep=sleep, lease_type=lease_type,
        )
        flk_moved = world_dist(flank_start, xy(cur_state), xy_ratio)
        w_rec['flank_moved'] = round(flk_moved, 6)
        w_rec['flank_stop_reason'] = flk_reason
        if flk_reason == 'aborted_gate':
            w_rec['outcome'] = 'aborted_flank'
            wide_attempts.append(w_rec)
            return dict(
                ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6), origin=list(origin),
                after_pos=list(xy(cur_state)), attempts=attempts,
                wide_attempts=wide_attempts, side_scores=side_scores, state=cur_state,
            )
        if flk_moved < detour_min_progress and ret_moved < detour_min_progress:
            w_rec['outcome'] = 'wide_flank_blocked'
            w_rec['end_pos'] = list(xy(cur_state))
            wide_attempts.append(w_rec)
            continue

        # 3c. Turn back toward goal and advance to verify we cleared the barrier.
        rejoin_heading = heading_to(xy(cur_state), goal, xy_ratio) if goal is not None else base_heading
        w_rec['rejoin_heading'] = round(rejoin_heading, 4)
        turn_impl(
            rejoin_heading,
            cur_state,
            read=read,
            send=send,
            allowed=_safe,
            tolerance=0.18,
            timeout=2.2,
            clock=clock,
            lease_type=lease_type,
        )
        cur_state = read()
        if not _safe(cur_state):
            w_rec['outcome'] = 'aborted_rejoin_turn'
            wide_attempts.append(w_rec)
            return dict(
                ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                jump_moved=round(jump_moved, 6), origin=list(origin),
                after_pos=list(xy(cur_state)), attempts=attempts,
                wide_attempts=wide_attempts, side_scores=side_scores, state=cur_state,
            )

        rejoin_start = xy(cur_state)
        cur_state, rej_reason = _hold_key_bounded(
            VK_W, w_rejoin_s, read=read, send=send,
            safe_fn=_safe, area_ok_fn=area_guard, stop_pos_fn=goal_stop,
            sleep=sleep, lease_type=lease_type,
        )
        rejoin_moved = world_dist(rejoin_start, xy(cur_state), xy_ratio)
        total_moved = world_dist(origin, xy(cur_state), xy_ratio)
        w_rec['rejoin_moved'] = round(rejoin_moved, 6)
        w_rec['rejoin_stop_reason'] = rej_reason
        w_rec['end_pos'] = list(xy(cur_state))
        if rej_reason == 'aborted_gate':
            w_rec['outcome'] = 'aborted_rejoin'
            wide_attempts.append(w_rec)
            return dict(
                ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                moved=round(total_moved, 6), jump_moved=round(jump_moved, 6),
                origin=list(origin), after_pos=list(xy(cur_state)),
                attempts=attempts, wide_attempts=wide_attempts,
                side_scores=side_scores, state=cur_state,
            )

        reached_goal = bool(goal is not None and world_dist(xy(cur_state), goal, xy_ratio) <= arrival_radius)
        if (rejoin_moved >= min_progress or reached_goal) and (
            total_moved >= detour_min_progress or flk_moved >= detour_min_progress
        ):
            w_rec['outcome'] = 'cleared'
            wide_attempts.append(w_rec)
            return dict(
                ok=True,
                stage='layer3_wide_detour',
                method=f'wide_detour_{side}',
                side=side,
                moved=round(total_moved, 6),
                jump_moved=round(jump_moved, 6),
                retreat_moved=round(ret_moved, 6),
                flank_moved=round(flk_moved, 6),
                rejoin_moved=round(rejoin_moved, 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                attempts=attempts,
                wide_attempts=wide_attempts,
                side_scores=side_scores,
                state=cur_state,
            )

        w_rec['outcome'] = 'wide_rejoin_blocked'
        wide_attempts.append(w_rec)

    if wall_follow_fallback:
        wf = attempt_wall_follow_detour(
            cur_state,
            goal=goal,
            target_heading=base_heading,
            read=read,
            send=send,
            running=running,
            allowed=allowed,
            stop_if=stop_if,
            in_bounds=in_bounds,
            exclusion_boxes=excl,
            xy_ratio=xy_ratio,
            min_progress=min_progress,
            arrival_radius=arrival_radius,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
            turn_fn=turn_impl,
        )
        wf['attempts'] = attempts
        wf['wide_attempts'] = wide_attempts
        wf['side_scores'] = side_scores
        wf['jump_moved'] = round(jump_moved, 6)
        return wf

    return dict(
        ok=False,
        stage='layer3_failed',
        method='detour_blocked',
        side=None,
        moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
        jump_moved=round(jump_moved, 6),
        origin=list(origin),
        after_pos=list(xy(cur_state)),
        attempts=attempts,
        wide_attempts=wide_attempts,
        side_scores=side_scores,
        state=cur_state,
    )


def attempt_wall_follow_detour(
    state,
    *,
    goal=None,
    target_heading=None,
    read,
    send,
    running=lambda: True,
    allowed=None,
    stop_if=None,
    in_bounds=None,
    exclusion_boxes=(),
    xy_ratio=ELWYNN_XY_RATIO,
    min_progress=0.00020,
    step_s=0.75,
    depth_s=1.10,
    max_wall_steps=6,
    max_depth_steps=3,
    arrival_radius=0.00050,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
    turn_fn=None,
):
    """Generic wall-following fallback detour (Layer 4).

    Algorithm (user-specified):
      1. Record `origin` and `base_heading` toward `goal`.
      2. Try Left (`+90 deg`) first; if immediately blocked along the wall, return to `origin`
         and switch to Right (`-90 deg`).
      3. Slide along the wall in ~5 yd (`step_s`) increments; after each step, turn 90 deg back
         to `base_heading` to probe whether forward movement is now clear.
      4. Once forward is clear, advance ~5-10 yd (`depth_s`) to clear the obstacle's thickness,
         then turn 90 deg inward (toward the original line) and probe:
         - If inward is clear, obstacle thickness is cleared -> re-align heading directly to
           `goal` and return `ok=True`.
         - If inward is still blocked, keep advancing along `base_heading` (`depth_s`) and
           re-probing inward (bounded by `max_depth_steps`).
    """
    origin = xy(state)
    excl = _resolve_exclusion_boxes(in_bounds, exclusion_boxes)
    turn_impl = turn_fn or turn_to

    def _safe(st):
        if not running():
            return False
        if stop_if is not None and stop_if(st):
            return False
        if allowed is not None:
            return bool(allowed(st))
        return bool(
            not st.get('dead')
            and not st.get('combat')
            and not st.get('chat_open')
            and not st.get('game_menu')
        )

    def _in_safe_area(st):
        pt = xy(st)
        if _point_in_exclusion_boxes(pt, excl):
            return False
        if in_bounds is not None and not in_bounds(st):
            return False
        return True

    if not _safe(state):
        return dict(
            ok=False, stage='aborted_gate', method='aborted_gate', side=None,
            moved=0.0, origin=list(origin), after_pos=list(origin),
            wall_attempts=[], state=state,
        )

    base_heading = (
        float(target_heading) % math.tau
        if target_heading is not None
        else (heading_to(origin, goal, xy_ratio) if goal is not None else float(state.get('facing', 0.0)))
    )
    cur_state = state
    area_guard = _in_safe_area if (in_bounds is not None or excl) else None
    goal_stop = (
        (lambda st: world_dist(xy(st), goal, xy_ratio) <= arrival_radius)
        if goal is not None
        else None
    )
    wall_attempts = []

    def _turn_and_step(heading, dur_s):
        nonlocal cur_state
        turn_impl(
            heading,
            cur_state,
            read=read,
            send=send,
            allowed=_safe,
            tolerance=0.18,
            timeout=2.0,
            clock=clock,
            lease_type=lease_type,
        )
        cur_state = read()
        if not _safe(cur_state):
            return 0.0, 'aborted_gate'
        p0 = xy(cur_state)
        cur_state, reason = _hold_key_bounded(
            VK_W, dur_s, read=read, send=send,
            safe_fn=_safe, area_ok_fn=area_guard, stop_pos_fn=goal_stop,
            sleep=sleep, lease_type=lease_type,
        )
        return world_dist(p0, xy(cur_state), xy_ratio), reason

    for side in ('left', 'right'):
        # Left = +pi/2, Right = -pi/2
        wall_sign = 1.0 if side == 'left' else -1.0
        wall_heading = (base_heading + wall_sign * (math.pi / 2.0)) % math.tau
        inward_heading = (base_heading - wall_sign * (math.pi / 2.0)) % math.tau
        s_rec = dict(side=side, wall_steps=0, depth_steps=0, outcome='init')

        # If switching to the second side after moving away from origin, try returning toward origin first.
        if side == 'right' and world_dist(xy(cur_state), origin, xy_ratio) > min_progress:
            back_hdg = heading_to(xy(cur_state), origin, xy_ratio)
            _turn_and_step(back_hdg, min(2.0, step_s * 2.0))
            if not _safe(cur_state):
                s_rec['outcome'] = 'aborted_return_origin'
                wall_attempts.append(s_rec)
                return dict(
                    ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                    moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                    origin=list(origin), after_pos=list(xy(cur_state)),
                    wall_attempts=wall_attempts, state=cur_state,
                )

        forward_cleared = False
        for _ in range(max(1, int(max_wall_steps))):
            s_rec['wall_steps'] += 1
            lat_moved, lat_reason = _turn_and_step(wall_heading, step_s)
            if lat_reason == 'aborted_gate':
                s_rec['outcome'] = 'aborted_wall_step'
                wall_attempts.append(s_rec)
                return dict(
                    ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                    moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                    origin=list(origin), after_pos=list(xy(cur_state)),
                    wall_attempts=wall_attempts, state=cur_state,
                )
            if lat_moved < min_progress:
                s_rec['outcome'] = 'wall_blocked'
                break
            # Probe 90 deg back toward base_heading (forward).
            fwd_moved, fwd_reason = _turn_and_step(base_heading, step_s)
            if fwd_reason == 'aborted_gate':
                s_rec['outcome'] = 'aborted_forward_probe'
                wall_attempts.append(s_rec)
                return dict(
                    ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                    moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                    origin=list(origin), after_pos=list(xy(cur_state)),
                    wall_attempts=wall_attempts, state=cur_state,
                )
            if fwd_moved >= min_progress or fwd_reason == 'goal_reached':
                forward_cleared = True
                break

        if not forward_cleared:
            if s_rec['outcome'] == 'init':
                s_rec['outcome'] = 'max_wall_steps_exhausted'
            wall_attempts.append(s_rec)
            continue

        # Forward is clear: advance past obstacle thickness (5-10 yd) and probe inward 90 deg.
        inward_cleared = False
        for _ in range(max(1, int(max_depth_steps))):
            s_rec['depth_steps'] += 1
            _, dep_reason = _turn_and_step(base_heading, depth_s)
            if dep_reason == 'aborted_gate':
                s_rec['outcome'] = 'aborted_depth_step'
                wall_attempts.append(s_rec)
                return dict(
                    ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                    moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                    origin=list(origin), after_pos=list(xy(cur_state)),
                    wall_attempts=wall_attempts, state=cur_state,
                )
            if dep_reason == 'goal_reached':
                inward_cleared = True
                break
            in_moved, in_reason = _turn_and_step(inward_heading, step_s)
            if in_reason == 'aborted_gate':
                s_rec['outcome'] = 'aborted_inward_probe'
                wall_attempts.append(s_rec)
                return dict(
                    ok=False, stage='aborted_gate', method='aborted_gate', side=side,
                    moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                    origin=list(origin), after_pos=list(xy(cur_state)),
                    wall_attempts=wall_attempts, state=cur_state,
                )
            if in_moved >= min_progress or in_reason == 'goal_reached':
                inward_cleared = True
                break

        if inward_cleared:
            # Re-align directly to goal so subsequent navigation walks straight toward target.
            realign_hdg = heading_to(xy(cur_state), goal, xy_ratio) if goal is not None else base_heading
            turn_impl(
                realign_hdg,
                cur_state,
                read=read,
                send=send,
                allowed=_safe,
                tolerance=0.18,
                timeout=2.0,
                clock=clock,
                lease_type=lease_type,
            )
            cur_state = read()
            s_rec['outcome'] = 'cleared'
            s_rec['realign_heading'] = round(realign_hdg, 4)
            wall_attempts.append(s_rec)
            return dict(
                ok=True,
                stage='layer4_wall_follow',
                method=f'wall_follow_{side}',
                side=side,
                moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
                origin=list(origin),
                after_pos=list(xy(cur_state)),
                wall_attempts=wall_attempts,
                state=cur_state,
            )

        s_rec['outcome'] = 'depth_exhausted'
        wall_attempts.append(s_rec)

    return dict(
        ok=False,
        stage='layer4_failed',
        method='wall_follow_blocked',
        side=None,
        moved=round(world_dist(origin, xy(cur_state), xy_ratio), 6),
        origin=list(origin),
        after_pos=list(xy(cur_state)),
        wall_attempts=wall_attempts,
        state=cur_state,
    )
