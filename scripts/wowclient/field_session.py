"""Versioned field-route orchestration; UI and combat stay in shared primitives."""

import json
import math
from pathlib import Path

from .cast_timer import CastTimer
from .combat import BlinkTracker, NovaTracker, _normalize_escape_paths_world
from .config import BotPolicyConfig, CombatKiteConfig, RetreatPolicyConfig
from .constants import (
    HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS, HASH_ZONE_WESTERN_PLAGUELANDS, load_live_action_bar_config,
    world_to_zone_norm, yards_to_norm_radius, zone_map_id, zone_norm_to_world, zone_xy_ratio,
)
from .nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator, path_exclusion_hits, validate_execution_path
from .navigation import ClearedTrail, heading_to, world_dist, xy
from .patrol import (
    PatrolConfig, _segment_hits_exclusion_boxes, dynamic_hazards_to_nav3d_exclusions,
    load_strategic_exclusion_boxes, make_box_bounds, point_in_any_hazard, prune_dynamic_hazards, run_patrol,
)
from .recovery import ensure_safe_finish, guard_standby, is_under_attack, recover_corpse_and_revive, release_spirit_servo
from .route_library import library_data_to_escape_paths
from .targeting import TargetPolicy


ROUTES = Path(__file__).with_name('routes')
FIELD_PROFILES = ('dustwallow-quagmire', 'tanaris-40-43', 'tanaris-43-46', 'tanaris-47-49',
                  'wpl-sorrowhill2', 'wpl-sorrowhill3', 'wpl-sorrowhill-road')
MAX_SLOPE = 44.0
MAX_APPROACH_HAZARD_WAITS = 3
ROUTE_STALL_SAME_SPOT_YD = 2.5
ROUTE_STALL_EXCLUSION_TTL_S = 45.0
MAX_SAME_SPOT_ROUTE_STALLS = 3
UNSAFE_LEG_SAME_SPOT_YD = 2.5
MAX_SAME_SPOT_UNSAFE_LEGS = 3


def executable_waypoints(plan):
    """Strip the planner's start point only after both readiness flags pass."""
    if plan.get('ok') is not True or plan.get('slope_ok') is not True:
        return ()
    points = plan.get('waypoints_norm') or ()
    if len(points) < 2 or any(len(p) != 2 or not all(map(math.isfinite, p)) for p in points):
        return ()
    return tuple(map(tuple, points[1:]))


def _json(name):
    return json.loads((ROUTES / name).read_text(encoding='utf-8'))


def load_field_profile(name):
    manifest = _json('field_sessions_v1.json')
    if manifest['schema_version'] != 1:
        raise ValueError('unsupported field session schema')
    profile = manifest['profiles'][name]
    if 'inherits' in profile:
        profile = dict(manifest['profiles'][profile['inherits']], **profile)
    tanaris = profile['zone'] == 'tanaris'
    wpl = profile['zone'] == 'western-plaguelands'
    zone = HASH_ZONE_WESTERN_PLAGUELANDS if wpl else HASH_ZONE_TANARIS if tanaris else HASH_ZONE_DUSTWALLOW
    route = _json(profile['route'])
    table = 'tanaris_vmap_exclusions.json' if tanaris else 'nav3d_exclusions.json'
    if wpl:
        from audit_wpl_vmap import WPL_VMAP_BOX, nearby_obstacles
        exclusions = list(nearby_obstacles(DEFAULT_MMAPS_DIR.with_name('vmaps'), WPL_VMAP_BOX))
    else:
        exclusions = _json(table)['exclusions']
    boxes = list(load_strategic_exclusion_boxes(ROUTES / table, zone)) if tanaris else []
    for raw_box in profile.get('danger_exclusion_boxes_world') or ():
        if len(raw_box) == 4:
            x0, x1, y0, y1 = map(float, raw_box)
            p_a = world_to_zone_norm(x0, y0, zone)
            p_b = world_to_zone_norm(x1, y1, zone)
            boxes.append((min(p_a[0], p_b[0]), max(p_a[0], p_b[0]), min(p_a[1], p_b[1]), max(p_a[1], p_b[1])))
    boxes = tuple(boxes)
    if not exclusions or (tanaris and not boxes) or route['map_id'] != zone_map_id(zone):
        raise ValueError('route map or exclusion data unavailable')
    skip_points = {int(i) for i in (profile.get('skip_points') or ())}
    world = []
    for i, p in enumerate(route['waypoints_world']):
        if i in skip_points:
            continue
        world.append(profile.get('replace_points', {}).get(str(i), p))
        if str(i) in profile.get('insert_after', {}):
            world.append(profile['insert_after'][str(i)])
    validation = validate_execution_path(world + world[:1], route['map_id'], exclusions, MAX_SLOPE)
    norm = [world_to_zone_norm(*p[:2], zone) for p in world]
    if not validation['ok'] or any(_segment_hits_exclusion_boxes(a, b, boxes)
                                   for a, b in zip(norm, norm[1:] + norm[:1])):
        raise ValueError(f'unsafe route {name}: {validation}')
    anchor = profile.get('escape_world_xy') or route['safe_escape_anchor']['world_xyz'][:2]
    continue_xy = profile.get('escape_continue_world_xy')
    if profile.get('withheld_route'):
        withheld = _json(profile['withheld_route'])['waypoints_world']
        profile = dict(profile, withheld_validation=validate_execution_path(
            withheld + withheld[:1], route['map_id'], exclusions, MAX_SLOPE))
    approaches = [world_to_zone_norm(*p[:2], zone) for p in route.get('approach_anchors_world', ())]
    midpoints = []
    if profile.get('road_midpoint'):
        midpoints.append(profile['road_midpoint'])
    for extra in profile.get('road_corridor_anchors') or ():
        midpoints.append(extra)
    if midpoints:
        approaches[1:1] = [world_to_zone_norm(*p[:2], zone) for p in midpoints]
    raw_escape_paths = (
        profile.get('escape_paths')
        if profile.get('escape_paths') is not None
        else route.get('escape_paths')
    )
    escape_paths = tuple(library_data_to_escape_paths(raw_escape_paths))
    return dict(profile, name=name, zone_hash=zone, points=tuple(norm), world=world, exclusions=exclusions,
                boxes=boxes, escape=world_to_zone_norm(*anchor, zone),
                escape_continue=world_to_zone_norm(*continue_xy, zone) if continue_xy else None,
                escape_paths=escape_paths,
                validation=validation,
                approach_anchors=tuple(approaches))


def _box(points, margin):
    xs, ys = zip(*points)
    return min(xs) - margin, max(xs) + margin, min(ys) - margin, max(ys) + margin


def march_escape_heading(state, passed, fallback, zone, *, retreat_cursor=None):
    ratio = zone_xy_ratio(zone)
    pos = xy(state)
    if not passed:
        return heading_to(pos, fallback, ratio)
    min_dist = yards_to_norm_radius(5, zone)
    min_seg = yards_to_norm_radius(1.0, zone)
    origin = passed[0]
    d_pos_origin = world_dist(pos, origin, ratio)
    max_idx = len(passed) - 1
    if retreat_cursor is not None and retreat_cursor[0] is not None:
        max_idx = min(max_idx, int(retreat_cursor[0]))

    def _prev_distinct(idx):
        for j in range(idx - 1, -1, -1):
            if world_dist(passed[j], passed[idx], ratio) > min_seg:
                return passed[j]
        return None

    def _next_distinct(idx):
        for j in range(idx + 1, len(passed)):
            if world_dist(passed[idx], passed[j], ratio) > min_seg:
                return passed[j]
        return None

    first_after_origin = _next_distinct(0)
    for idx in range(max_idx, -1, -1):
        point = passed[idx]
        if world_dist(pos, point, ratio) <= min_dist:
            if retreat_cursor is not None and first_after_origin is not None:
                retreat_cursor[0] = idx - 1
            continue
        if first_after_origin is not None:
            if idx > 0 and world_dist(point, origin, ratio) >= d_pos_origin:
                if retreat_cursor is not None:
                    retreat_cursor[0] = idx - 1
                continue
            if idx > 0:
                prev_pt = _prev_distinct(idx)
                if prev_pt is not None:
                    vx = (point[0] - prev_pt[0]) / ratio
                    vy = point[1] - prev_pt[1]
                    rx = (pos[0] - point[0]) / ratio
                    ry = pos[1] - point[1]
                    if rx * vx + ry * vy <= 0.0:
                        if retreat_cursor is not None:
                            retreat_cursor[0] = idx - 1
                        continue
            else:
                vx = (first_after_origin[0] - point[0]) / ratio
                vy = first_after_origin[1] - point[1]
                rx = (pos[0] - point[0]) / ratio
                ry = pos[1] - point[1]
                if rx * vx + ry * vy <= 0.0:
                    if retreat_cursor is not None:
                        retreat_cursor[0] = -1
                    continue
        if retreat_cursor is not None and first_after_origin is not None:
            retreat_cursor[0] = idx
        return heading_to(pos, point, ratio)
    if first_after_origin is not None:
        return heading_to(first_after_origin, origin, ratio)
    return (float(state.get('facing') or 0) + math.pi) % math.tau


class PointRetreatTrail(ClearedTrail):
    """Record travel, but in the graveyard prefer the dedicated exit to respawned grounds."""

    prefer_point = False

    def backtrack_candidate(self, *args, **kwargs):
        return None if self.prefer_point else super().backtrack_candidate(*args, **kwargs)


def plan_anchored_path(start, targets, plan_leg):
    merged = []
    for target in targets:
        points, why = plan_leg(start, target)
        if not points:
            return (), why
        merged.extend(points)
        start = points[-1]
    return tuple(merged), 'ok'


def field_exit_code(report):
    if not report['safe_terminal']:
        return 2
    return 0 if report['task_result'] in ('time_budget_complete', 'target_level_reached', 'max_laps_complete', 'recovery_completed') else 1


def run_field_session(runtime, profile, *, budget_s, stop_at_level=None, max_laps=0,
                      after='logout', selection_reference=None, guard_duration_s=120.0,
                      navigator=None, recovery_only=False, start_at_origin=False,
                      three_add_nova_kill_one_then_retreat=None):
    """Bounded same-map connector, patrol, at most one corpse recovery and safe finish."""
    zone = profile['zone_hash']
    map_id = zone_map_id(zone)
    ratio = zone_xy_ratio(zone)
    route = profile['points']
    boxes = profile['boxes']
    forbidden_boxes_world = tuple(
        (min(wa[0], wb[0]), max(wa[0], wb[0]), min(wa[1], wb[1]), max(wa[1], wb[1]))
        for bx0, bx1, by0, by1 in boxes
        for wa, wb in ((zone_norm_to_world(bx0, by0, zone), zone_norm_to_world(bx1, by1, zone)),)
    )
    nav = navigator if navigator is not None else Detour3DNavigator(
        exclusions=profile['exclusions'], bypass_cache_path=None)
    bar = load_live_action_bar_config()
    trail = PointRetreatTrail() if profile.get('point_retreat') else ClearedTrail()
    hazards = []
    stall_exclusions = []
    shared = dict(cleared_trail=trail, nova_tracker=NovaTracker(bar.nova_cooldown_s),
                  blink_tracker=BlinkTracker(bar.blink_cooldown_s))
    timer = CastTimer(bar.spell_timing_profile, clock=runtime.clock)
    deadline = runtime.clock() + budget_s
    anchors = profile.get('approach_anchors', ())
    escape_anchor = profile['escape']
    escape_continue = profile.get('escape_continue')
    escape_paths = profile.get('escape_paths') or None
    escape_path_norm_pts = tuple(
        world_to_zone_norm(pt[0], pt[1], zone)
        for ep in (escape_paths or ())
        for pt in (ep.get('waypoints_world') or ())
        if isinstance(pt, (list, tuple)) and len(pt) >= 2
    )
    box_pts = route + (anchors[-1:] if anchors else ()) + ((escape_continue,) if escape_continue else ()) + escape_path_norm_pts
    field_box = _box(box_pts, yards_to_norm_radius(65.0 if anchors else 90.0, zone))
    active_bounds = make_box_bounds(field_box, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
    escape_via = profile.get('escape_via')
    escape_via_norm = (
        world_to_zone_norm(*escape_via['world_xy'], zone)
        if isinstance(escape_via, dict) and escape_via.get('world_xy')
        else None
    )
    three_add_enabled = (
        bool(three_add_nova_kill_one_then_retreat)
        if three_add_nova_kill_one_then_retreat is not None
        else bool(profile.get('three_add_nova_kill_one_then_retreat', False))
    )
    marched = []
    report = dict(profile=profile['name'], route=profile['route'], task_result='not_started',
                  three_add_nova_kill_one_then_retreat=three_add_enabled,
                  approach=[], patrol=[], recovery=None, safety=None, safe_terminal=False)
    if profile.get('withheld_route'):
        report.update(withheld_route=profile['withheld_route'], withheld_validation=profile['withheld_validation'])
    if isinstance(getattr(runtime, 'report', None), dict):
        runtime.report['field_session'] = report

    prefer_explicit_escape = bool(profile.get('prefer_explicit_escape_anchor', False))
    escape_continue_latched = [False]
    escape_continue_passed = [False]
    march_retreat_idx = [None]

    def escape(state):
        # Within the graveyard, including the last approach leg, use the
        # dedicated exit direction rather than turning back into the grave lanes.
        pos = xy(state)
        in_combat = bool(state.get('combat'))
        if not in_combat:
            escape_continue_latched[0] = False
            escape_continue_passed[0] = False
            march_retreat_idx[0] = None
        near_loop = isinstance(trail, PointRetreatTrail) and min(
            world_dist(pos, pt, ratio) for pt in route) <= yards_to_norm_radius(12, zone)
        target_anchor = escape_anchor
        if escape_via_norm is not None:
            wx, wy = zone_norm_to_world(*pos, zone)
            via_match = (
                ('when_wx_lt' not in escape_via or wx < float(escape_via['when_wx_lt']))
                and ('when_wx_gt' not in escape_via or wx > float(escape_via['when_wx_gt']))
                and ('when_wy_gt' not in escape_via or wy > float(escape_via['when_wy_gt']))
                and ('when_wy_lt' not in escape_via or wy < float(escape_via['when_wy_lt']))
            )
            if via_match and world_dist(pos, escape_via_norm, ratio) > yards_to_norm_radius(8, zone):
                target_anchor = escape_via_norm
        if escape_continue is not None:
            near_escape_anchor = world_dist(pos, escape_anchor, ratio) <= yards_to_norm_radius(8, zone)
            dx_seg = (escape_continue[0] - escape_anchor[0]) / ratio
            dy_seg = escape_continue[1] - escape_anchor[1]
            seg_len2 = dx_seg * dx_seg + dy_seg * dy_seg
            dx_from_anchor = (pos[0] - escape_anchor[0]) / ratio
            dy_from_anchor = pos[1] - escape_anchor[1]
            beyond_escape_anchor = (
                seg_len2 > 1e-12
                and (dx_from_anchor * dx_seg + dy_from_anchor * dy_seg) >= 0.0
            )
            use_explicit_continue = (
                prefer_explicit_escape and (near_escape_anchor or beyond_escape_anchor)
            )
            if near_escape_anchor or use_explicit_continue or escape_continue_latched[0]:
                if in_combat:
                    escape_continue_latched[0] = True
                dx_rel = (pos[0] - escape_continue[0]) / ratio
                dy_rel = pos[1] - escape_continue[1]
                passed_by_proj = seg_len2 > 1e-12 and (dx_rel * dx_seg + dy_rel * dy_seg) >= 0.0
                at_or_past_continue = (
                    escape_continue_passed[0]
                    or world_dist(pos, escape_continue, ratio) <= yards_to_norm_radius(6.0, zone)
                    or passed_by_proj
                )
                if at_or_past_continue:
                    if in_combat:
                        escape_continue_passed[0] = True
                    return heading_to(escape_anchor, escape_continue, ratio)
                if prefer_explicit_escape:
                    return heading_to(pos, escape_continue, ratio)
                target_anchor = escape_continue
        return march_escape_heading(
            state,
            () if near_loop else marched,
            target_anchor,
            zone,
            retreat_cursor=None if near_loop else march_retreat_idx,
        )

    escape.escape_continue_latched_ref = escape_continue_latched
    escape.escape_continue_passed_ref = escape_continue_passed
    escape.march_retreat_idx_ref = march_retreat_idx

    escape_world_goal = (
        tuple(map(float, profile['escape_world_xy'][:2]))
        if profile.get('escape_world_xy')
        else tuple(zone_norm_to_world(*escape_anchor, zone))
    )
    escape_continue_world_goal = (
        tuple(map(float, profile['escape_continue_world_xy'][:2]))
        if profile.get('escape_continue_world_xy')
        else (tuple(zone_norm_to_world(*escape_continue, zone)) if escape_continue is not None else None)
    )

    escape_via_world_goal = (
        tuple(map(float, escape_via['world_xy'][:2]))
        if isinstance(escape_via, dict) and escape_via.get('world_xy')
        else None
    )

    def retreat_goal_world(state):
        pos = xy(state)
        if escape_continue is not None and escape_continue_world_goal is not None:
            near_escape_anchor = world_dist(pos, escape_anchor, ratio) <= yards_to_norm_radius(10.0, zone)
            dx_seg = (escape_continue[0] - escape_anchor[0]) / ratio
            dy_seg = escape_continue[1] - escape_anchor[1]
            seg_len2 = dx_seg * dx_seg + dy_seg * dy_seg
            dx_from_anchor = (pos[0] - escape_anchor[0]) / ratio
            dy_from_anchor = pos[1] - escape_anchor[1]
            beyond_escape_anchor = (
                seg_len2 > 1e-12
                and (dx_from_anchor * dx_seg + dy_from_anchor * dy_seg) >= 0.0
            )
            if escape_continue_latched[0] or near_escape_anchor or (prefer_explicit_escape and beyond_escape_anchor):
                return escape_continue_world_goal
        if escape_via_norm is not None and escape_via_world_goal is not None:
            wx, wy = zone_norm_to_world(*pos, zone)
            via_match = (
                ('when_wx_lt' not in escape_via or wx < float(escape_via['when_wx_lt']))
                and ('when_wx_gt' not in escape_via or wx > float(escape_via['when_wx_gt']))
                and ('when_wy_gt' not in escape_via or wy > float(escape_via['when_wy_gt']))
                and ('when_wy_lt' not in escape_via or wy < float(escape_via['when_wy_lt']))
            )
            if via_match and world_dist(pos, escape_via_norm, ratio) > yards_to_norm_radius(8, zone):
                return escape_via_world_goal
        return escape_world_goal

    retreat_cfg = RetreatPolicyConfig(
        prefer_explicit_escape_anchor=prefer_explicit_escape,
    )
    combat_kite_cfg = CombatKiteConfig(
        max_target_level_delta=profile['pull_delta'],
        ambush_max_target_level_delta=profile['ambush_delta'],
        counterattack_max_hp=profile['ambush_hp'], max_adds_to_fight=2,
        enable_two_mob_kite=True, dense_mob_mode=profile.get('dense_mob_mode', False),
        three_add_nova_kill_one_then_retreat=three_add_enabled,
        three_add_max_attackers=profile.get('three_add_max_attackers', 3),
        three_add_min_hp_pct=profile.get('three_add_min_hp_pct', 40),
        three_add_min_mana=profile.get('three_add_min_mana', 180),
        second_mob_engage_min_hp_pct=60,
        second_mob_engage_min_mana_pct=25,
    )

    def finish(kind, *, transition=False):
        return ensure_safe_finish(
            runtime, after=kind, action_bar=bar,
            selection_reference=None if transition else selection_reference,
            guard_duration_s=0.5 if transition else guard_duration_s,
            escape_heading_fn=escape, escape_bounds_fn=active_bounds,
            combat_config=combat_kite_cfg,
            retreat_config=retreat_cfg,
            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
            nav3d=nav, retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths, **shared,
        )

    def _active_stall_exclusions(now=None):
        t = runtime.clock() if now is None else now
        stall_exclusions[:] = [e for e in stall_exclusions if e['expires_at'] > t]
        return [
            dict(id=e['id'], map_id=e['map_id'], wx=e['wx'], wy=e['wy'], radius_yd=e['radius_yd'])
            for e in stall_exclusions
        ]

    def segment_allowed(a, b, *, ghost=False):
        now = runtime.clock()
        prune_dynamic_hazards(hazards, now)
        exclusions = (
            profile['exclusions']
            + ([] if ghost else dynamic_hazards_to_nav3d_exclusions(hazards, zone))
            + _active_stall_exclusions(now)
        )
        points = [zone_norm_to_world(*p, zone) for p in (a, b)]
        return not (_segment_hits_exclusion_boxes(a, b, boxes) or path_exclusion_hits(points, map_id, exclusions))

    def planned_leg(start, target, *, ghost=False, bypass=False):
        now = runtime.clock()
        prune_dynamic_hazards(hazards, now)
        stall_ex = _active_stall_exclusions(now)
        extra_ex = ([] if ghost else dynamic_hazards_to_nav3d_exclusions(hazards, zone)) + stall_ex
        result = nav.plan_path_norm(start, target, zone, max_slope_deg=MAX_SLOPE,
                                    epsilon_yd=0.55 if anchors else 2.0,
                                    allow_lateral_bypass=bypass or ghost or not anchors or bool(stall_ex),
                                    extra_exclusions=extra_ex)
        points = executable_waypoints(result)
        # Verify actual endpoint connectors too, including Detour's initial snap.
        tol = yards_to_norm_radius(2.0, zone)
        if (not points or world_dist(result['waypoints_norm'][0], start, ratio) > tol
                or world_dist(points[-1], target, ratio) > tol
                or not all(segment_allowed(a, b, ghost=ghost) for a, b in zip((start,) + points, points + (target,)))):
            return (), result.get('reason') if not result.get('ok') else 'unsafe_path_connector'
        return points, 'ok'

    def _multihop_rejoin_fallback(start, goal, *, corpse=False, require_origin=False, prefer_goal=False, fallback_why='no_path'):
        plan_mh = getattr(nav, 'plan_multihop_rejoin_world', None)
        if not callable(plan_mh):
            return (), fallback_why
        now = runtime.clock()
        prune_dynamic_hazards(hazards, now)
        extra_ex = ([] if corpse else dynamic_hazards_to_nav3d_exclusions(hazards, zone)) + _active_stall_exclusions(now)
        start_w = zone_norm_to_world(*start, zone)
        route_world = profile.get('world') or ()
        if prefer_goal and not corpse:
            goal_r_idx = min(range(len(route)), key=lambda i: world_dist(goal, route[i], ratio)) if route else None
            if goal_r_idx is not None and world_dist(goal, route[goal_r_idx], ratio) <= yards_to_norm_radius(2.0, zone):
                goal_w_pt = route_world[goal_r_idx] if goal_r_idx < len(route_world) else zone_norm_to_world(*goal, zone)
            else:
                goal_w_pt = zone_norm_to_world(*goal, zone)
            wx_g, wy_g = float(goal_w_pt[0]), float(goal_w_pt[1])
            if math.isfinite(wx_g) and math.isfinite(wy_g):
                goal_cand = (
                    (wx_g, wy_g, float(goal_w_pt[2]))
                    if len(goal_w_pt) >= 3 and goal_w_pt[2] is not None and math.isfinite(float(goal_w_pt[2]))
                    else (wx_g, wy_g)
                )
                mh_goal = plan_mh(
                    start_w,
                    [goal_cand],
                    map_id=map_id,
                    max_slope_deg=MAX_SLOPE,
                    epsilon_yd=0.55 if anchors else 2.0,
                    extra_exclusions=extra_ex,
                    forbidden_boxes_world=forbidden_boxes_world,
                )
                if isinstance(mh_goal, dict) and mh_goal.get('ok') is True and mh_goal.get('slope_ok') is True:
                    wps_w_g = mh_goal.get('waypoints_world') or ()
                    if (
                        len(wps_w_g) >= 2
                        and not any(
                            not isinstance(p, (tuple, list)) or len(p) < 2 or not all(map(math.isfinite, p[:2]))
                            for p in wps_w_g
                        )
                    ):
                        wps_n_g = tuple(world_to_zone_norm(float(p[0]), float(p[1]), zone) for p in wps_w_g)
                        if world_dist(wps_n_g[0], start, ratio) <= yards_to_norm_radius(2.5, zone):
                            pts_g = wps_n_g[1:]
                            if pts_g and all(segment_allowed(a, b, ghost=False) for a, b in zip((start,) + pts_g[:-1], pts_g)):
                                report.setdefault('multihop_rejoins', []).append(dict(
                                    corpse=False,
                                    start_world=[round(start_w[0], 2), round(start_w[1], 2)],
                                    goal_world=[round(float(v), 2) for v in (mh_goal.get('goal_world') or wps_w_g[-1])[:3]],
                                    landed_kind='resume_goal',
                                    hops=mh_goal.get('hops'),
                                    expansions=mh_goal.get('expansions'),
                                    length_yd=mh_goal.get('length_yd'),
                                    max_slope_deg=mh_goal.get('max_slope_deg'),
                                    elapsed_s=mh_goal.get('elapsed_s'),
                                    waypoints_count=len(pts_g),
                                ))
                                return pts_g, 'ok'
        cand_entries = []

        def _add_candidate(world_pt, kind, ref_idx):
            wx, wy = float(world_pt[0]), float(world_pt[1])
            if not (math.isfinite(wx) and math.isfinite(wy)):
                return
            for existing_pt, _, _ in cand_entries:
                if math.hypot(wx - existing_pt[0], wy - existing_pt[1]) <= 1.5:
                    return
            if len(world_pt) >= 3 and world_pt[2] is not None and math.isfinite(float(world_pt[2])):
                pt = (wx, wy, float(world_pt[2]))
            else:
                pt = (wx, wy)
            cand_entries.append((pt, kind, ref_idx))

        if corpse:
            _add_candidate(zone_norm_to_world(*goal, zone), 'corpse_goal', None)
            near_corpse_r = yards_to_norm_radius(25.0, zone)
            for r_idx in sorted(range(len(route)), key=lambda i: world_dist(goal, route[i], ratio)):
                if world_dist(goal, route[r_idx], ratio) > near_corpse_r:
                    break
                r_pt = route_world[r_idx] if r_idx < len(route_world) else zone_norm_to_world(*route[r_idx], zone)
                _add_candidate(r_pt, 'corpse_near_route', r_idx)
        else:
            near_route_indices = sorted(
                range(len(route)),
                key=lambda i: world_dist(start, route[i], ratio),
            )[:5]
            for r_idx in near_route_indices:
                r_pt = route_world[r_idx] if r_idx < len(route_world) else zone_norm_to_world(*route[r_idx], zone)
                _add_candidate(r_pt, 'route', r_idx)
            if route:
                r0_pt = route_world[0] if route_world else zone_norm_to_world(*route[0], zone)
                _add_candidate(r0_pt, 'route', 0)
            _add_candidate(zone_norm_to_world(*goal, zone), 'goal', None)
            if (
                escape_world_goal is not None
                and math.hypot(
                    float(escape_world_goal[0]) - start_w[0],
                    float(escape_world_goal[1]) - start_w[1],
                ) > 25.0
            ):
                _add_candidate(escape_world_goal, 'escape', None)
            for a_idx, anc in enumerate(anchors):
                _add_candidate(zone_norm_to_world(*anc, zone), 'anchor', a_idx)
            cand_entries.sort(
                key=lambda item: math.hypot(item[0][0] - start_w[0], item[0][1] - start_w[1])
            )

        if not cand_entries:
            return (), fallback_why

        mh = plan_mh(
            start_w,
            [c[0] for c in cand_entries],
            map_id=map_id,
            max_slope_deg=MAX_SLOPE,
            epsilon_yd=0.55 if anchors else 2.0,
            extra_exclusions=extra_ex,
            forbidden_boxes_world=forbidden_boxes_world,
        )
        if not isinstance(mh, dict) or mh.get('ok') is not True or mh.get('slope_ok') is not True:
            return (), fallback_why
        wps_w = mh.get('waypoints_world') or ()
        if (
            len(wps_w) < 2
            or any(not isinstance(p, (tuple, list)) or len(p) < 2 or not all(map(math.isfinite, p[:2])) for p in wps_w)
        ):
            return (), fallback_why
        wps_n = tuple(world_to_zone_norm(float(p[0]), float(p[1]), zone) for p in wps_w)
        if world_dist(wps_n[0], start, ratio) > yards_to_norm_radius(2.5, zone):
            return (), fallback_why
        pts = wps_n[1:]
        if not pts or not all(segment_allowed(a, b, ghost=corpse) for a, b in zip((start,) + pts[:-1], pts)):
            return (), fallback_why

        tol_norm = yards_to_norm_radius(2.0, zone)
        g_idx = mh.get('goal_index')
        landed_kind = None
        if not corpse and isinstance(g_idx, int) and 0 <= g_idx < len(cand_entries):
            landed_kind, ref_idx = cand_entries[g_idx][1], cand_entries[g_idx][2]
            if landed_kind == 'anchor':
                raw_tail = anchors[ref_idx + 1:] + (goal,)
                tail_targets = []
                prev_pt = pts[-1]
                for t_pt in raw_tail:
                    if world_dist(prev_pt, t_pt, ratio) > tol_norm:
                        tail_targets.append(t_pt)
                        prev_pt = t_pt
                if tail_targets:
                    tail_pts, _ = plan_anchored_path(pts[-1], tail_targets, planned_leg)
                    if not tail_pts:
                        return (), fallback_why
                    pts = pts + tail_pts
            elif landed_kind == 'escape':
                if world_dist(pts[-1], goal, ratio) > yards_to_norm_radius(4.0, zone):
                    tail_pts, _ = planned_leg(pts[-1], goal)
                    if not tail_pts:
                        return (), fallback_why
                    pts = pts + tail_pts
            elif (
                landed_kind == 'route'
                and require_origin
                and ref_idx is not None
                and ref_idx != 0
                and len(route) >= 4
                and world_dist(goal, route[0], ratio) <= yards_to_norm_radius(4.0, zone)
            ):
                arc = (
                    route[ref_idx + 1:] + (route[0],)
                    if ref_idx >= len(route) // 2
                    else tuple(reversed(route[:ref_idx]))
                )
                if arc and all(segment_allowed(a, b) for a, b in zip((pts[-1],) + arc[:-1], arc)):
                    pts = pts + arc

        report.setdefault('multihop_rejoins', []).append(dict(
            corpse=bool(corpse),
            start_world=[round(start_w[0], 2), round(start_w[1], 2)],
            goal_world=[round(float(v), 2) for v in (mh.get('goal_world') or wps_w[-1])[:3]],
            landed_kind=landed_kind,
            hops=mh.get('hops'),
            expansions=mh.get('expansions'),
            length_yd=mh.get('length_yd'),
            max_slope_deg=mh.get('max_slope_deg'),
            elapsed_s=mh.get('elapsed_s'),
            waypoints_count=len(pts),
        ))
        return pts, 'ok'

    def connector(start, goal, *, corpse=False, require_origin=False, prefer_goal=False, bypass=False):
        if not anchors:
            pts, why = planned_leg(start, goal, ghost=corpse, bypass=bypass)
            if pts:
                return pts, why
            if not corpse and prefer_goal and hazards and not bypass:
                pts, why = planned_leg(start, goal, bypass=True)
                if pts:
                    return pts, why
            return _multihop_rejoin_fallback(
                start, goal, corpse=corpse, require_origin=require_origin,
                prefer_goal=prefer_goal, fallback_why=why,
            )
        road = profile.get('road_recovery')
        join = profile.get('road_join')
        tol = yards_to_norm_radius(2.0, zone)

        def _dedup_targets(raw_targets):
            unique_pts = []
            for pt in raw_targets:
                if world_dist(unique_pts[-1] if unique_pts else start, pt, ratio) > tol:
                    unique_pts.append(pt)
            return unique_pts

        # Prefer verified west-road `road_join` corridor whenever starting inside its capture radius
        # (e.g. after retreating to the west road) before attempting any direct diagonal cut.
        if not corpse and join and world_dist(start, world_to_zone_norm(*join['near_world_xy'], zone), ratio) <= yards_to_norm_radius(join['radius_yd'], zone):
            join_via = tuple(world_to_zone_norm(*pt, zone) for pt in join['via_world_xy'])
            if join_via:
                nearest_via = min(range(len(join_via)), key=lambda i: world_dist(start, join_via[i], ratio))
                candidates = []
                if prefer_goal:
                    nearest_goal_via = min(range(len(join_via)), key=lambda i: world_dist(goal, join_via[i], ratio))
                    if nearest_via <= nearest_goal_via < len(join_via) - 1:
                        candidates.append(join_via[nearest_via:nearest_goal_via + 1])
                        if nearest_goal_via > nearest_via:
                            candidates.append(join_via[nearest_via:nearest_goal_via])
                candidates.append(join_via[nearest_via:])
                if nearest_via > 0:
                    candidates.append(join_via)
                for cand_via in candidates:
                    cand_targets = _dedup_targets(cand_via + (goal,))
                    if cand_targets:
                        pts, why = plan_anchored_path(start, cand_targets, planned_leg)
                        if pts:
                            return pts, why
                        if prefer_goal:
                            pts, why = plan_anchored_path(start, cand_targets, lambda a, b: planned_leg(a, b, bypass=True))
                            if pts:
                                return pts, why
        if not corpse and prefer_goal:
            direct, why = planned_leg(start, goal, bypass=bypass)
            if direct:
                return direct, why
            if hazards and not bypass:
                direct, why = planned_leg(start, goal, bypass=True)
                if direct:
                    return direct, why
            mh_pts, mh_why = _multihop_rejoin_fallback(
                start, goal, corpse=False, require_origin=False, prefer_goal=True, fallback_why=why,
            )
            if mh_pts:
                return mh_pts, mh_why
        # From Chillwind/ghost start use Road then Point 15. Near the site try the
        # local connector first; if rejected, reattach via the known road anchors.
        if not corpse and world_dist(start, goal, ratio) < yards_to_norm_radius(95, zone):
            direct, why = planned_leg(start, goal, bypass=bypass)
            if direct:
                return direct, why
        if not corpse and len(route) >= 4 and world_dist(goal, route[0], ratio) <= yards_to_norm_radius(4, zone):
            nearest_idx = min(range(len(route)), key=lambda i: world_dist(start, route[i], ratio))
            if nearest_idx != 0 and world_dist(start, route[nearest_idx], ratio) <= yards_to_norm_radius(28, zone):
                arc = (
                    route[nearest_idx + 1:] + (route[0],)
                    if nearest_idx >= len(route) // 2
                    else tuple(reversed(route[:nearest_idx]))
                )
                lead = ()
                if world_dist(start, route[nearest_idx], ratio) > yards_to_norm_radius(2.0, zone):
                    lead, _ = planned_leg(start, route[nearest_idx], bypass=True)
                    if not lead and segment_allowed(start, route[nearest_idx]):
                        lead = (route[nearest_idx],)
                candidate_arc = lead + arc
                if candidate_arc and all(segment_allowed(a, b) for a, b in zip((start,) + candidate_arc[:-1], candidate_arc)):
                    return candidate_arc, 'ok'
        targets = anchors if world_dist(start, anchors[0], ratio) < world_dist(start, anchors[-1], ratio) else anchors[-1:]
        if road and world_dist(start, world_to_zone_norm(*road['near_world_xy'], zone), ratio) <= yards_to_norm_radius(road['radius_yd'], zone):
            targets = (world_to_zone_norm(*road['via_world_xy'], zone),) + anchors[road.get('skip_anchors', 0):]
        corpse_reattach = profile.get('corpse_reattach')
        if corpse and corpse_reattach and world_dist(goal, world_to_zone_norm(*corpse_reattach['near_world_xy'], zone), ratio) <= yards_to_norm_radius(corpse_reattach['radius_yd'], zone):
            targets = anchors[:-1] + tuple(world_to_zone_norm(*pt, zone) for pt in corpse_reattach['via_world_xy'])
            return plan_anchored_path(start, targets, lambda a, b: planned_leg(a, b, ghost=True))
        if corpse:
            idx = min(range(len(route)), key=lambda i: world_dist(goal, route[i], ratio))
            arc = route[:idx + 1] if idx <= len(route) // 2 else (route[0],) + tuple(reversed(route[idx:]))
            nearest_arc = min(range(len(arc)), key=lambda i: world_dist(start, arc[i], ratio))
            if world_dist(start, arc[nearest_arc], ratio) <= yards_to_norm_radius(28, zone):
                targets = tuple(arc[nearest_arc:])
            else:
                targets = targets + tuple(arc)
        appended_corpse_goal = False
        corpse_dist = world_dist(targets[-1], goal, ratio) if corpse else None
        corpse_in_box = bool(corpse and _segment_hits_exclusion_boxes(goal, goal, boxes))
        if not corpse or (
            corpse_dist > yards_to_norm_radius(20, zone)
            and not (corpse_in_box and corpse_dist <= yards_to_norm_radius(33, zone))
        ):
            targets = targets + (goal,)
            appended_corpse_goal = bool(corpse)
        unique = _dedup_targets(targets)
        pts, why = plan_anchored_path(start, unique, lambda a, b: planned_leg(a, b, ghost=corpse))
        if (not pts and appended_corpse_goal and len(unique) >= 2
                and world_dist(unique[-2], goal, ratio) <= yards_to_norm_radius(33, zone)):
            pts, why = plan_anchored_path(start, unique[:-1], lambda a, b: planned_leg(a, b, ghost=True))
        if not pts:
            return _multihop_rejoin_fallback(
                start, goal, corpse=corpse, require_origin=require_origin, fallback_why=why,
            )
        return pts, why

    def config(points, bounds, *, laps, approach=False):
        slow_push = bool(
            profile.get('slow_push_approach', False)
            if approach
            else profile.get('slow_push_patrol', False)
        )
        slow_step_s = float(
            profile.get('slow_push_approach_step_s', 1.05)
            if approach
            else profile.get('slow_push_step_s', 1.25)
        )
        return PatrolConfig(
            waypoints=points, zone_hash=zone, bounds_box=bounds, bounds_exclusions=boxes,
            allowed_subzones=None, time_budget_s=max(0.01, deadline - runtime.clock()),
            no_gain_limit_s=420, return_to_field_radius=0.0, max_laps=laps,
            stop_at_level=stop_at_level, nav3d=nav, route_leg_allowed=segment_allowed,
            route_leg_replan=lambda a, b: planned_leg(a, b, bypass=True)[0],
            arrival_radius=yards_to_norm_radius(1.25 if approach and anchors else 4, zone),
            walk_y_rate=7 * yards_to_norm_radius(1, zone), action_bar=bar,
            enable_loot=True, loot_budget_s=profile['loot_budget_s'], skip_loot_when_bags_full=True,
            use_consumables=True, enable_nameplate_scan=True,
            nameplate_scan_interval_s=0.25 if slow_push else PatrolConfig.nameplate_scan_interval_s,
            tab_interval_s=0.45 if slow_push else PatrolConfig.tab_interval_s,
            enable_chase_rng0=not (profile.get('disable_chase') or (approach and anchors)),
            chase_rng0_budget_s=2.5, enable_cautious_scan=False,
            slow_push_clear=slow_push,
            slow_push_step_s=slow_step_s,
            slow_push_close_in_s=float(profile.get('slow_push_close_in_s', PatrolConfig.slow_push_close_in_s)),
            fight_budget_s=profile.get('fight_budget_s', PatrolConfig.fight_budget_s),
            hazard_avoid_s=profile.get('hazard_durations_s', (PatrolConfig.hazard_avoid_s,))[0],
            hazard_avoid_durations_s=tuple(profile.get('hazard_durations_s', PatrolConfig.hazard_avoid_durations_s)),
            hazard_avoid_radii_yd=tuple(profile.get('hazard_radii_yd', PatrolConfig.hazard_avoid_radii_yd)),
            severe_hazard_durations_s=tuple(profile.get('severe_hazard_durations_s') or ()),
            severe_hazard_radii_yd=tuple(profile.get('severe_hazard_radii_yd') or ()),
            retreat_reattach_dist_yd=float(
                profile.get('retreat_reattach_dist_yd', 30.0 if profile.get('road_join') else 0.0)
            ),
            mana_gem_sync=profile.get('sync_mana_gem', False),
            policy_config=BotPolicyConfig(combat=combat_kite_cfg, retreat=retreat_cfg),
            target_policy=TargetPolicy(
                min_level=profile['target_levels'][0], max_level=profile['target_levels'][1],
                max_health=profile['target_hp'], require_ordinary=True, allow_rare=True,
                min_player_hp_pct=profile.get('rest_hp_pct', 75), min_player_mana_pct=profile.get('rest_mana_pct', 48),
                rest_sync_mode='decoupled',
                max_target_level_delta=profile['pull_delta']),
        )

    def patrol(points, bounds, laps, *, approach=False):
        try:
            result = run_patrol(runtime, config(points, bounds, laps=laps, approach=approach), escape_heading_fn=escape,
                                escape_bounds_fn=active_bounds, dynamic_hazards=hazards,
                                shared_cast_timer=timer, retreat_goal_world=retreat_goal_world,
                                escape_paths=escape_paths, **shared)
        except RuntimeError as exc:
            if 'waiting for advancing game frames' not in str(exc):
                raise
            # The patrol has released its input leases and persisted its partial
            # receipt. Only retry after live observation is restored.
            result = dict(runtime.report.get('patrol', {}), result='observation_retry', error=str(exc))
        report['approach' if approach else 'patrol'].append(result)
        if isinstance(getattr(runtime, 'report', None), dict):
            runtime.persist(force=True)
        return result

    def task():
        nonlocal active_bounds, marched
        entry_info = (runtime.report.get('enter') if isinstance(getattr(runtime, 'report', None), dict) else None)
        entry_state = entry_info.get('state') if isinstance(entry_info, dict) else None
        initial_prev_hp = entry_state.get('health') if isinstance(entry_state, dict) else None
        initial_state = None
        # HR-005: First-frame combat self-defense BEFORE any 3D path planning, nav check, conjuring, or rest.
        if runtime.running and runtime.clock() < deadline:
            initial_state = runtime.wait_ready(allow_ui_open=True)
            if not initial_state.get('dead') and is_under_attack(initial_state, prev_hp=initial_prev_hp):
                guard_rec = finish('guard', transition=True)
                report['initial_combat_guard'] = guard_rec
                report['transition_guard'] = guard_rec
                initial_state = None
                if guard_rec.get('result') not in ('guard_completed', 'player_dead'):
                    return 'approach_combat_unresolved'
        if not nav.available():
            return 'navigation_unavailable'
        # C1-8: Pre-warm Detour3DNavigator._z_cache for retreat anchors while OOC so the
        # first in-combat 3D retreat hits the warm cache instead of cold-starting past timeout.
        if (runtime.running and runtime.clock() < deadline
                and not (isinstance(initial_state, dict) and initial_state.get('combat'))
                and hasattr(nav, 'estimate_ground_z')):
            seen_warm = set()
            for pt in (escape_world_goal, escape_continue_world_goal, escape_via_world_goal):
                if pt is None or len(pt) < 2:
                    continue
                wx, wy = float(pt[0]), float(pt[1])
                key = (round(wx, 2), round(wy, 2))
                if key in seen_warm:
                    continue
                seen_warm.add(key)
                try:
                    nav.estimate_ground_z(wx, wy, map_id=map_id, thorough=True)
                except Exception:
                    pass
        origin_reached = not start_at_origin
        resume_route_idx = None
        force_bypass_approach = False
        last_unsafe_leg_pos = None
        same_spot_unsafe_legs = 0
        approach_hazard_waits = 0

        def _try_wait_for_approach_hazards(cur_state, *, trigger, plan_reason=None):
            nonlocal approach_hazard_waits
            now_hz = runtime.clock()
            prune_dynamic_hazards(hazards, now_hz)
            player_dead = bool(cur_state and cur_state.get('dead'))
            remaining_budget = max(0.0, deadline - now_hz - 30.0)
            if not (runtime.running and not player_dead and hazards
                    and remaining_budget > 0.0
                    and approach_hazard_waits < MAX_APPROACH_HAZARD_WAITS):
                return None
            min_remaining_ttl = min(max(0.0, h.expires_at - now_hz) for h in hazards)
            wait_s = min(65.0, min_remaining_ttl + 1.0, remaining_budget)
            if wait_s <= 0.0:
                return None
            approach_hazard_waits += 1
            guard_rec = guard_standby(
                runtime,
                duration_s=wait_s,
                action_bar=bar,
                escape_heading_fn=escape,
                escape_bounds_fn=active_bounds,
                logout_on_exit=False,
                selection_reference=None,
                enable_loot=True,
                combat_config=combat_kite_cfg,
                retreat_config=retreat_cfg,
                recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
                nav3d=nav,
                retreat_goal_world=retreat_goal_world,
                escape_paths=escape_paths,
                **shared,
            )
            entry = dict(
                attempt=approach_hazard_waits,
                trigger=trigger,
                wait_s=round(wait_s, 2),
                min_remaining_ttl_s=round(min_remaining_ttl, 2),
                hazards_before=len(hazards),
                guard_result=guard_rec.get('result') if isinstance(guard_rec, dict) else None,
            )
            if plan_reason is not None:
                entry['plan_reason'] = plan_reason
            report.setdefault('approach_hazard_waits', []).append(entry)
            prune_dynamic_hazards(hazards, runtime.clock())
            if isinstance(getattr(runtime, 'report', None), dict):
                runtime.persist(force=True)
            if isinstance(guard_rec, dict) and guard_rec.get('result') == 'stopped_by_command':
                return 'stopped_by_command'
            return 'retry'

        last_route_stall_pos = None
        same_spot_route_stalls = 0
        stall_ex_seq = 0

        def _clear_route_stall_state():
            nonlocal last_route_stall_pos, same_spot_route_stalls
            last_route_stall_pos = None
            same_spot_route_stalls = 0

        def _handle_route_stalled_replan(outcome, fallback_state, *, fallback_goal=None, phase='approach'):
            nonlocal last_route_stall_pos, same_spot_route_stalls, stall_ex_seq
            stall_pos = None
            stall_goal = fallback_goal
            for inc in reversed(outcome.get('incidents') or ()):
                if isinstance(inc, dict) and inc.get('kind') == 'route_stalled':
                    st_pt = inc.get('start')
                    if st_pt and len(st_pt) == 2:
                        stall_pos = (float(st_pt[0]), float(st_pt[1]))
                    gl_pt = inc.get('goal')
                    if gl_pt and len(gl_pt) == 2:
                        stall_goal = (float(gl_pt[0]), float(gl_pt[1]))
                    break
            fin_st = outcome.get('final') if isinstance(outcome.get('final'), dict) else None
            if stall_pos is None:
                if fin_st and 'pos_x' in fin_st and 'pos_y' in fin_st:
                    stall_pos = xy(fin_st)
                elif isinstance(fallback_state, dict) and 'pos_x' in fallback_state and 'pos_y' in fallback_state:
                    stall_pos = xy(fallback_state)
            if stall_pos is None:
                return 'retry'
            same_spot_r = yards_to_norm_radius(ROUTE_STALL_SAME_SPOT_YD, zone)
            if last_route_stall_pos is not None and world_dist(stall_pos, last_route_stall_pos, ratio) < same_spot_r:
                same_spot_route_stalls += 1
            else:
                last_route_stall_pos = stall_pos
                same_spot_route_stalls = 1
            if same_spot_route_stalls < 2:
                return 'retry'
            if same_spot_route_stalls > MAX_SAME_SPOT_ROUTE_STALLS:
                report['route_stall_abort'] = dict(
                    phase=phase,
                    same_spot_stalls=same_spot_route_stalls,
                    pos_world=[round(v, 3) for v in zone_norm_to_world(*stall_pos, zone)],
                    goal_world=(
                        [round(v, 3) for v in zone_norm_to_world(*stall_goal, zone)]
                        if stall_goal is not None else None
                    ),
                )
                return 'abort'
            now_st = runtime.clock()
            _active_stall_exclusions(now_st)
            sx, sy = zone_norm_to_world(*stall_pos, zone)
            ux, uy, dist_yd = None, None, 0.0
            if stall_goal is not None:
                gx, gy = zone_norm_to_world(*stall_goal, zone)
                dx, dy = gx - sx, gy - sy
                dist_yd = math.hypot(dx, dy)
                if dist_yd > 0.35:
                    ux, uy = dx / dist_yd, dy / dist_yd
            if ux is None:
                ref_st = fin_st or fallback_state or {}
                facing = float(ref_st.get('facing') or 0.0)
                ux, uy = math.cos(facing), math.sin(facing)
                dist_yd = 4.0
            lead_yd = min(2.0, max(1.0, dist_yd * 0.45)) if dist_yd >= 2.0 else max(0.8, dist_yd * 0.5)
            extra_step = 0.45 * max(0, same_spot_route_stalls - 2)
            eff_lead = min(2.6, lead_yd + extra_step) if dist_yd >= 2.5 else lead_yd
            radius_yd = min(2.6, max(1.1, eff_lead - 0.25))
            ex, ey = sx + ux * eff_lead, sy + uy * eff_lead
            merged = False
            for existing in stall_exclusions:
                if math.hypot(existing['wx'] - ex, existing['wy'] - ey) <= 1.5:
                    existing['wx'] = round((existing['wx'] + ex) * 0.5, 3)
                    existing['wy'] = round((existing['wy'] + ey) * 0.5, 3)
                    existing['radius_yd'] = round(max(existing['radius_yd'], radius_yd), 3)
                    existing['expires_at'] = max(existing['expires_at'], now_st + ROUTE_STALL_EXCLUSION_TTL_S)
                    entry = existing
                    merged = True
                    break
            if not merged:
                stall_ex_seq += 1
                entry = dict(
                    id=f'route_stall_{stall_ex_seq}',
                    map_id=map_id,
                    wx=round(ex, 3),
                    wy=round(ey, 3),
                    radius_yd=round(radius_yd, 3),
                    expires_at=now_st + ROUTE_STALL_EXCLUSION_TTL_S,
                )
                stall_exclusions.append(entry)
                if len(stall_exclusions) > 8:
                    del stall_exclusions[:-8]
            report.setdefault('route_stall_exclusions', []).append(dict(
                phase=phase,
                strike=same_spot_route_stalls,
                pos_world=[round(sx, 3), round(sy, 3)],
                goal_world=(
                    [round(v, 3) for v in zone_norm_to_world(*stall_goal, zone)]
                    if stall_goal is not None else None
                ),
                exclusion=dict(id=entry['id'], wx=entry['wx'], wy=entry['wy'], radius_yd=entry['radius_yd']),
            ))
            return 'retry'

        max_transitions = max(16, int(budget_s // 150) + 12)
        for _ in range(max_transitions):  # initial pass plus bounded recovery/reattach/retreat resumptions
            if not runtime.running or runtime.clock() >= deadline:
                return 'stopped_by_command' if not runtime.running else 'time_budget_complete'
            if initial_state is not None:
                state = initial_state
                initial_state = None
            else:
                state = runtime.wait_ready(allow_ui_open=True)
            # Legacy clients report zero when GetPlayerMapID is unavailable. Zone remains mandatory.
            if state.get('zone_hash') != zone or state.get('map_id') not in (0, map_id):
                return 'unexpected_zone'
            if (last_route_stall_pos is not None
                    and world_dist(xy(state), last_route_stall_pos, ratio) >= yards_to_norm_radius(ROUTE_STALL_SAME_SPOT_YD, zone)):
                _clear_route_stall_state()
            if (last_unsafe_leg_pos is not None
                    and world_dist(xy(state), last_unsafe_leg_pos, ratio) >= yards_to_norm_radius(UNSAFE_LEG_SAME_SPOT_YD, zone)):
                last_unsafe_leg_pos = None
                same_spot_unsafe_legs = 0
            if state.get('dead'):
                if report['recovery'] is not None:
                    return 'recovery_limit'
                report['recovery'] = {}
                if not state.get('corpse_exists'):
                    released = release_spirit_servo(runtime)
                    report['recovery']['release'] = released
                    if released.get('result') != 'released_to_graveyard':
                        return 'release_failed'
                    state = runtime.wait_ready(allow_ui_open=True)
                if state.get('zone_hash') != zone or not state.get('corpse_exists'):
                    return 'corpse_not_in_route_zone'
                points = ()
                if state.get('corpse_popup_state') not in (1, 2):
                    points, why = connector(xy(state), (state['corpse_x'], state['corpse_y']), corpse=True)
                    if not points:
                        report['recovery']['plan_reason'] = why
                        return 'corpse_path_unavailable'
                if isinstance(trail, PointRetreatTrail):
                    trail.prefer_point = True
                special = profile.get('corpse_reattach') or {}
                live_exit = ()
                live_exit_from_escape_path = False
                if special.get('reverse_exit') and world_dist(
                        (state['corpse_x'], state['corpse_y']),
                        world_to_zone_norm(*special['near_world_xy'], zone), ratio
                ) <= yards_to_norm_radius(special['radius_yd'], zone):
                    if points:
                        live_exit = tuple(reversed(points))
                    else:
                        exit_targets = (tuple(world_to_zone_norm(*pt, zone)
                                              for pt in reversed(special['via_world_xy'][:-1]))
                                        + tuple(reversed(anchors[:-1])))
                        idx = min(range(len(exit_targets)), key=lambda i: world_dist(xy(state), exit_targets[i], ratio))
                        live_exit, why = plan_anchored_path(xy(state), exit_targets[idx:], planned_leg)
                        if not live_exit:
                            report['recovery']['plan_reason'] = why
                            return 'live_exit_path_unavailable'
                if not live_exit and escape_paths:
                    revive_ref = (
                        xy(state)
                        if state.get('corpse_popup_state') in (1, 2)
                        else (points[-1] if points else (state['corpse_x'], state['corpse_y']))
                    )
                    norm_eps = _normalize_escape_paths_world(escape_paths)
                    ref_wx, ref_wy = zone_norm_to_world(*revive_ref, zone)
                    max_ep_entry_yd = float(getattr(retreat_cfg, 'escape_path_max_entry_dist_yd', 95.0))
                    ep_cands = []
                    ep_cand_map = {}
                    ep_per_path = {}
                    for p_idx, (p_name, p_pts) in enumerate(norm_eps):
                        for k, pt in enumerate(p_pts):
                            d_k = math.hypot(pt[0] - ref_wx, pt[1] - ref_wy)
                            if d_k > max_ep_entry_yd:
                                continue
                            pt_n = world_to_zone_norm(pt[0], pt[1], zone)
                            if _segment_hits_exclusion_boxes(pt_n, pt_n, boxes):
                                continue
                            item = (d_k, p_idx, k)
                            ep_cands.append(item)
                            ep_cand_map[(p_idx, k)] = item
                            if p_idx not in ep_per_path or d_k < ep_per_path[p_idx][0]:
                                ep_per_path[p_idx] = item
                    if ep_cands:
                        ep_cands.sort(key=lambda it: (it[0], it[1], -it[2]))
                        ordered_ep = []
                        seen_ep = set()
                        def _push_ep(pi, ki):
                            pair = (pi, ki)
                            if pair in ep_cand_map and pair not in seen_ep:
                                seen_ep.add(pair)
                                ordered_ep.append(ep_cand_map[pair])
                        _, p0, k0 = ep_cands[0]
                        _push_ep(p0, k0)
                        _push_ep(p0, k0 + 1)
                        for oth in sorted((it for pid, it in ep_per_path.items() if pid != p0), key=lambda it: it[0]):
                            _push_ep(oth[1], oth[2])
                            _push_ep(oth[1], oth[2] + 1)
                        for it in ep_cands:
                            _push_ep(it[1], it[2])
                            if len(ordered_ep) >= 6:
                                break
                        dedup_tol = yards_to_norm_radius(1.0, zone)
                        for d_k, p_idx, k in ordered_ep:
                            p_name, p_pts = norm_eps[p_idx]
                            rail_tail_norm = tuple(world_to_zone_norm(pt[0], pt[1], zone) for pt in p_pts[k:])
                            if any(_segment_hits_exclusion_boxes(a, b, boxes) for a, b in zip(rail_tail_norm[:-1], rail_tail_norm[1:])):
                                continue
                            if d_k <= 5.0:
                                live_exit = rail_tail_norm[1:] if len(rail_tail_norm) > 1 else rail_tail_norm
                                live_exit_from_escape_path = True
                                report['recovery']['live_exit_escape_path'] = dict(
                                    name=p_name, entry_index=int(k), entry_mode='on_rail',
                                    lead_in_3d=False, entry_dist_yd=round(d_k, 2),
                                    waypoint_count=len(live_exit),
                                    endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                                )
                                break
                            # Plan 3D obstacle-avoiding lead-in to the escape_path entry using static
                            # exclusions (ghost=True skips stale death-spot dynamic hazards while still
                            # avoiding VMAP obstacles & strategic exclusion boxes).
                            lead_pts, _lead_why = planned_leg(revive_ref, rail_tail_norm[0], ghost=True, bypass=True)
                            if lead_pts:
                                merged_exit = list(lead_pts)
                                for pt_n in rail_tail_norm[1:]:
                                    if world_dist(merged_exit[-1], pt_n, ratio) > dedup_tol:
                                        merged_exit.append(pt_n)
                                live_exit = tuple(merged_exit)
                                live_exit_from_escape_path = True
                                report['recovery']['live_exit_escape_path'] = dict(
                                    name=p_name, entry_index=int(k), entry_mode='nav3d_lead_in',
                                    lead_in_3d=True, entry_dist_yd=round(d_k, 2),
                                    waypoint_count=len(live_exit),
                                    endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                                )
                                break
                        if not live_exit:
                            # Never fall back to reversing the ghost path when a nearby escape_path exists.
                            for d_k, p_idx, k in ordered_ep:
                                p_name, p_pts = norm_eps[p_idx]
                                rail_tail_norm = tuple(world_to_zone_norm(pt[0], pt[1], zone) for pt in p_pts[k:])
                                if (_segment_hits_exclusion_boxes(revive_ref, rail_tail_norm[0], boxes)
                                        or any(_segment_hits_exclusion_boxes(a, b, boxes) for a, b in zip(rail_tail_norm[:-1], rail_tail_norm[1:]))):
                                    continue
                                live_exit = rail_tail_norm
                                live_exit_from_escape_path = True
                                report['recovery']['live_exit_escape_path'] = dict(
                                    name=p_name, entry_index=int(k), entry_mode='2d_rail_fallback',
                                    lead_in_3d=False, entry_dist_yd=round(d_k, 2),
                                    waypoint_count=len(live_exit),
                                    endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                                )
                                break
                if not live_exit and profile.get('point_retreat') and anchors:
                    corpse_pt = (state['corpse_x'], state['corpse_y'])
                    if world_dist(corpse_pt, escape_anchor, ratio) <= world_dist(corpse_pt, anchors[-1], ratio):
                        esc_idx = min(range(len(route)), key=lambda i: world_dist(escape_anchor, route[i], ratio))
                        c_idx = min(range(len(route)), key=lambda i: world_dist(corpse_pt, route[i], ratio))
                        if esc_idx == 0:
                            arc_exit = (
                                tuple(reversed(route[:c_idx + 1]))
                                if c_idx <= len(route) // 2
                                else route[c_idx:] + (route[0],)
                            )
                        else:
                            use_forward_arc = (c_idx < esc_idx) or (c_idx == esc_idx and c_idx <= len(route) // 2)
                            arc_exit = route[:esc_idx + 1] if use_forward_arc else tuple(reversed(route[esc_idx:]))
                        live_exit = arc_exit if world_dist(arc_exit[-1], escape_anchor, ratio) <= yards_to_norm_radius(4, zone) else arc_exit + (escape_anchor,)
                    elif points:
                        live_exit = tuple(reversed(points))
                    else:
                        live_exit, _ = plan_anchored_path(xy(state), (anchors[-1],), planned_leg)
                revived = recover_corpse_and_revive(
                    runtime, waypoints=points, exit_waypoints=live_exit, direct_corpse_approach=False,
                    expected_zone_hash=zone, expected_corpse=(state['corpse_x'], state['corpse_y']),
                    exit_heading_fn=escape, in_bounds=active_bounds, action_bar=bar,
                    ghost_detour_strafe=True, ghost_xy_ratio=ratio,
                    live_exit_segment_allowed=(None if live_exit_from_escape_path else (segment_allowed if live_exit else None)),
                    ghost_timeout=min(110.0, max(0.0, deadline - runtime.clock())),
                    escape_paths=escape_paths, nav3d=nav,
                    retreat_goal_world=retreat_goal_world,
                    retreat_config=retreat_cfg, combat_config=combat_kite_cfg,
                    cleared_trail=trail,
                    nova_tracker=shared['nova_tracker'],
                    blink_tracker=shared['blink_tracker'])
                report['recovery']['revive'] = revived
                if revived.get('result') != 'revived_safe':
                    return 'recovery_failed'
                resume_route_idx = None
                force_bypass_approach = False
                last_unsafe_leg_pos = None
                same_spot_unsafe_legs = 0
                if recovery_only:
                    return 'recovery_completed'
                continue
            if recovery_only:
                return 'recovery_completed'
            if is_under_attack(state):
                report['transition_guard'] = finish('guard', transition=True)
                if report['transition_guard'].get('result') == 'player_dead':
                    continue
                if report['transition_guard'].get('result') != 'guard_completed':
                    return 'approach_combat_unresolved'
                state = runtime.wait_ready(allow_ui_open=True)
                if state.get('dead') or is_under_attack(state):
                    continue
                if state.get('zone_hash') != zone or state.get('map_id') not in (0, map_id):
                    return 'unexpected_zone'
            if resume_route_idx is not None:
                prune_dynamic_hazards(hazards, runtime.clock())
                idx = resume_route_idx % len(route)
                if hazards:
                    for k in range(len(route)):
                        cand = (resume_route_idx + k) % len(route)
                        if not point_in_any_hazard(route[cand], hazards, ratio):
                            idx = cand
                            break
                reattach_via = ()
            else:
                idx = min(range(len(route)), key=lambda i: world_dist(xy(state), route[i], ratio))
                reattach = profile.get('reattach')
                bank = profile.get('bank_reattach')
                if bank and world_dist(xy(state), world_to_zone_norm(*bank['near_world_xy'], zone), ratio) <= yards_to_norm_radius(bank['radius_yd'], zone):
                    reattach = bank
                reattach_via = ()
                last = profile.get('last_reattach')
                at_last = last and world_dist(xy(state), world_to_zone_norm(*last['near_world_xy'], zone), ratio) <= yards_to_norm_radius(last['radius_yd'], zone)
                if at_last:
                    reattach = last
                if anchors and (at_last or world_dist(xy(state), route[idx], ratio) > yards_to_norm_radius(95, zone)):
                    idx = 0
                    if reattach and world_dist(xy(state), world_to_zone_norm(*reattach['near_world_xy'], zone), ratio) <= yards_to_norm_radius(reattach['radius_yd'], zone):
                        idx = reattach['route_index']
                        reattach_via = tuple(world_to_zone_norm(*p, zone) for p in reattach['via_world_xy'])
                        nearest_via = min(range(len(reattach_via)), key=lambda i: world_dist(xy(state), reattach_via[i], ratio))
                        reattach_via = reattach_via[nearest_via:]
                        if world_dist(xy(state), reattach_via[0], ratio) <= yards_to_norm_radius(1.25, zone):
                            reattach_via = reattach_via[1:]
                if not origin_reached:
                    idx = 0
                    reattach_via = ()
            goal = route[idx]
            if force_bypass_approach or world_dist(xy(state), goal, ratio) > yards_to_norm_radius(4, zone):
                if isinstance(trail, PointRetreatTrail):
                    trail.prefer_point = False
                marched = [xy(state)]
                march_retreat_idx[0] = None
                if resume_route_idx is not None:
                    if force_bypass_approach:
                        points, why = planned_leg(xy(state), goal, bypass=True)
                        if not points:
                            points, why = connector(xy(state), goal, require_origin=False, prefer_goal=True, bypass=True)
                    else:
                        points, why = connector(xy(state), goal, require_origin=False, prefer_goal=True)
                    if not points and why in ('unsafe_path', 'unsafe_path_connector', 'no_path', 'no_low_slope_3d_path', 'hazard_corridor_blocked'):
                        for step_fwd in range(1, min(len(route), 4)):
                            cand_idx = (idx + step_fwd) % len(route)
                            if hazards and point_in_any_hazard(route[cand_idx], hazards, ratio):
                                continue
                            if force_bypass_approach:
                                cand_pts, cand_why = planned_leg(xy(state), route[cand_idx], bypass=True)
                                if not cand_pts:
                                    cand_pts, cand_why = connector(
                                        xy(state), route[cand_idx], require_origin=False, prefer_goal=True, bypass=True,
                                    )
                            else:
                                cand_pts, cand_why = connector(xy(state), route[cand_idx], require_origin=False, prefer_goal=True)
                            if cand_pts:
                                idx = cand_idx
                                goal = route[cand_idx]
                                points, why = cand_pts, cand_why
                                break
                    if not points:
                        reattach = profile.get('reattach')
                        bank = profile.get('bank_reattach')
                        if bank and world_dist(xy(state), world_to_zone_norm(*bank['near_world_xy'], zone), ratio) <= yards_to_norm_radius(bank['radius_yd'], zone):
                            reattach = bank
                        last = profile.get('last_reattach')
                        if last and world_dist(xy(state), world_to_zone_norm(*last['near_world_xy'], zone), ratio) <= yards_to_norm_radius(last['radius_yd'], zone):
                            reattach = last
                        if reattach and world_dist(xy(state), world_to_zone_norm(*reattach['near_world_xy'], zone), ratio) <= yards_to_norm_radius(reattach['radius_yd'], zone):
                            fb_idx = reattach['route_index']
                            fb_goal = route[fb_idx]
                            fb_via = tuple(world_to_zone_norm(*p, zone) for p in reattach['via_world_xy'])
                            if fb_via:
                                nearest_via = min(range(len(fb_via)), key=lambda i: world_dist(xy(state), fb_via[i], ratio))
                                fb_via = fb_via[nearest_via:]
                                if fb_via and world_dist(xy(state), fb_via[0], ratio) <= yards_to_norm_radius(1.25, zone):
                                    fb_via = fb_via[1:]
                            fb_pts, fb_why = plan_anchored_path(xy(state), fb_via + (fb_goal,), planned_leg)
                            if not fb_pts:
                                fb_pts, fb_why = plan_anchored_path(xy(state), fb_via + (fb_goal,), lambda a, b: planned_leg(a, b, bypass=True))
                            if fb_pts:
                                idx = fb_idx
                                goal = fb_goal
                                points, why = fb_pts, fb_why
                elif reattach_via:
                    points, why = plan_anchored_path(xy(state), reattach_via + (goal,), planned_leg)
                else:
                    points, why = (), 'no_local_candidate'
                    if origin_reached and world_dist(xy(state), goal, ratio) <= yards_to_norm_radius(95, zone):
                        near_radius = yards_to_norm_radius(95, zone)
                        for cand_idx in sorted(range(len(route)), key=lambda i: world_dist(xy(state), route[i], ratio)):
                            if world_dist(xy(state), route[cand_idx], ratio) > near_radius:
                                break
                            cand_pts, cand_why = planned_leg(xy(state), route[cand_idx])
                            if cand_pts:
                                idx = cand_idx
                                goal = route[cand_idx]
                                points, why = cand_pts, cand_why
                                break
                    if not points:
                        points, why = connector(xy(state), goal, require_origin=not origin_reached)
                if not points:
                    if why in ('unsafe_path', 'unsafe_path_connector', 'no_path', 'no_low_slope_3d_path', 'hazard_corridor_blocked'):
                        wait_action = _try_wait_for_approach_hazards(
                            state,
                            trigger='connector_hazard_blocked',
                            plan_reason=why,
                        )
                        if wait_action == 'stopped_by_command':
                            return 'stopped_by_command'
                        if wait_action == 'retry':
                            continue
                    report['plan_reason'] = why
                    return 'approach_path_unavailable'
                corridor = _box((xy(state),) + points, yards_to_norm_radius(50, zone))
                active_bounds = make_box_bounds(corridor, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
                for point in points:
                    if not runtime.running or runtime.clock() >= deadline:
                        return 'approach_interrupted'
                    leg = patrol((point,), corridor, 1, approach=True)
                    if leg['result'] == 'target_level_reached':
                        return leg['result']
                    if leg['result'] != 'max_laps_complete':
                        break
                    marched.append(point)
                else:
                    leg = None
                if leg is not None:
                    if leg['result'] == 'route_stalled_replan_required':
                        if _handle_route_stalled_replan(leg, state, fallback_goal=point, phase='approach') == 'abort':
                            return 'approach_route_stalled'
                        continue
                    if leg['result'] == 'unsafe_route_leg' and force_bypass_approach:
                        fin_leg = leg.get('final') if isinstance(leg.get('final'), dict) else None
                        cur_leg_pos = (
                            xy(fin_leg)
                            if (fin_leg and 'pos_x' in fin_leg and 'pos_y' in fin_leg)
                            else xy(state)
                        )
                        same_spot_r = yards_to_norm_radius(UNSAFE_LEG_SAME_SPOT_YD, zone)
                        if last_unsafe_leg_pos is not None and world_dist(cur_leg_pos, last_unsafe_leg_pos, ratio) < same_spot_r:
                            same_spot_unsafe_legs += 1
                        else:
                            last_unsafe_leg_pos = cur_leg_pos
                            same_spot_unsafe_legs = 1
                        if same_spot_unsafe_legs > MAX_SAME_SPOT_UNSAFE_LEGS:
                            report['unsafe_route_leg_abort'] = dict(
                                phase='approach',
                                same_spot_count=same_spot_unsafe_legs,
                                rejected_route_idx=idx,
                                pos_world=[round(v, 3) for v in zone_norm_to_world(*cur_leg_pos, zone)],
                            )
                            return 'patrol_unsafe_route_leg'
                        resume_route_idx = (idx + 1) % len(route)
                        continue
                    if leg['result'] == 'retreat_reattach_required':
                        force_bypass_approach = False
                        continue
                    if leg['result'] in ('player_dead', 'combat_pause', 'unsafe_route_leg',
                                         'observation_retry'):
                        continue
                    if leg['result'] == 'hazard_corridor_blocked':
                        cur_state = leg.get('final') if isinstance(leg.get('final'), dict) else None
                        if cur_state is None:
                            latest = getattr(runtime, 'latest', None)
                            if isinstance(latest, dict):
                                cur_state = latest
                        wait_action = _try_wait_for_approach_hazards(
                            cur_state,
                            trigger='hazard_corridor_blocked',
                        )
                        if wait_action == 'stopped_by_command':
                            return 'stopped_by_command'
                        if wait_action == 'retry':
                            continue
                    return 'approach_' + leg['result']
                _clear_route_stall_state()
                if points and world_dist(points[-1], route[idx], ratio) > yards_to_norm_radius(4, zone):
                    landed_idx = min(range(len(route)), key=lambda i: world_dist(points[-1], route[i], ratio))
                    if world_dist(points[-1], route[landed_idx], ratio) <= yards_to_norm_radius(4, zone):
                        idx = landed_idx
            origin_reached = True
            resume_route_idx = None
            force_bypass_approach = False
            approach_hazard_waits = 0
            marched = []
            march_retreat_idx[0] = None
            if isinstance(trail, PointRetreatTrail):
                trail.prefer_point = True
            active_bounds = make_box_bounds(field_box, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
            result = patrol(route[idx:] + route[:idx], field_box, max_laps)
            if result['result'] == 'retreat_reattach_required':
                _clear_route_stall_state()
                force_bypass_approach = False
                last_corner = result.get('last_corner_idx')
                if isinstance(last_corner, (int, float)) and not isinstance(last_corner, bool):
                    resume_route_idx = (idx + int(last_corner)) % len(route)
                else:
                    ref_pos = None
                    origin_pos = result.get('retreat_origin_pos')
                    if (isinstance(origin_pos, (list, tuple)) and len(origin_pos) >= 2
                            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in origin_pos[:2])):
                        ref_pos = (float(origin_pos[0]), float(origin_pos[1]))
                    elif isinstance(result.get('legs'), list) and result['legs']:
                        last_leg = result['legs'][-1]
                        sp = last_leg.get('start_pos') if isinstance(last_leg, dict) else None
                        if (isinstance(sp, (list, tuple)) and len(sp) >= 2
                                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in sp[:2])):
                            ref_pos = (float(sp[0]), float(sp[1]))
                    if ref_pos is not None:
                        resume_route_idx = min(range(len(route)), key=lambda i: world_dist(ref_pos, route[i], ratio))
                    else:
                        resume_route_idx = idx
                continue
            if result['result'] == 'unsafe_route_leg':
                _clear_route_stall_state()
                fin_st = result.get('final') if isinstance(result.get('final'), dict) else None
                cur_pos = (
                    xy(fin_st)
                    if (fin_st and 'pos_x' in fin_st and 'pos_y' in fin_st)
                    else xy(state)
                )
                same_spot_r = yards_to_norm_radius(UNSAFE_LEG_SAME_SPOT_YD, zone)
                if last_unsafe_leg_pos is not None and world_dist(cur_pos, last_unsafe_leg_pos, ratio) < same_spot_r:
                    same_spot_unsafe_legs += 1
                else:
                    last_unsafe_leg_pos = cur_pos
                    same_spot_unsafe_legs = 1
                last_corner = result.get('last_corner_idx')
                has_corner = isinstance(last_corner, (int, float)) and not isinstance(last_corner, bool)
                rejected_idx = (idx + int(last_corner)) % len(route) if has_corner else idx
                if same_spot_unsafe_legs > MAX_SAME_SPOT_UNSAFE_LEGS:
                    report['unsafe_route_leg_abort'] = dict(
                        phase='patrol',
                        same_spot_count=same_spot_unsafe_legs,
                        rejected_route_idx=rejected_idx,
                        pos_world=[round(v, 3) for v in zone_norm_to_world(*cur_pos, zone)],
                    )
                    return 'patrol_unsafe_route_leg'
                if (same_spot_unsafe_legs == 1
                        and has_corner
                        and world_dist(cur_pos, route[rejected_idx], ratio) > yards_to_norm_radius(4, zone)):
                    target_idx = rejected_idx
                else:
                    target_idx = (rejected_idx + same_spot_unsafe_legs) % len(route)
                if world_dist(cur_pos, route[target_idx], ratio) <= yards_to_norm_radius(4, zone):
                    for extra in range(1, len(route)):
                        cand = (target_idx + extra) % len(route)
                        if world_dist(cur_pos, route[cand], ratio) > yards_to_norm_radius(4, zone):
                            target_idx = cand
                            break
                resume_route_idx = target_idx
                force_bypass_approach = True
                report.setdefault('unsafe_route_leg_recoveries', []).append(dict(
                    strike=same_spot_unsafe_legs,
                    rejected_route_idx=rejected_idx,
                    target_route_idx=target_idx,
                    pos_world=[round(v, 3) for v in zone_norm_to_world(*cur_pos, zone)],
                ))
                continue
            if result['result'] == 'route_stalled_replan_required':
                if _handle_route_stalled_replan(result, state, fallback_goal=route[idx], phase='patrol') == 'abort':
                    return 'patrol_route_stalled'
                continue
            if result['result'] in ('player_dead', 'combat_pause', 'outside_patrol_bounds', 'out_of_bounds',
                                    'observation_retry'):
                continue
            return result['result']
        return 'transition_limit'

    try:
        report['task_result'] = task()
    except (RuntimeError, ValueError) as exc:
        report.update(task_result='task_error', error=str(exc))
    finally:
        try:
            report['safety'] = finish(after)
        except (RuntimeError, ValueError) as exc:
            report['safety'] = dict(result='safe_finish_error', error=str(exc))
        safety = report['safety']
        final = safety.get('final') or {}
        report['safe_terminal'] = safety.get('result') in (
            'character_selection_confirmed', 'already_on_character_selection',
        ) or (safety.get('result') == 'guard_completed' and bool(final)
              and not final.get('combat') and not final.get('dead') and final.get('speed') == 0)
    return report
