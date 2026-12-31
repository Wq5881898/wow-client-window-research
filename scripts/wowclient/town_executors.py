"""Phase 2A: Single-`ClientRuntime` Composable Town Executors.

Extracts reusable town-action executors out of `cli.py` so `campaign_runner`,
`town_service.run_town_visit`, and CLI commands can compose multiple town steps
within ONE already-open `ClientRuntime` session without logout/relogin.

Invariants:
  - NEVER calls `ClientRuntime.live()` inside any executor.
  - Strictly HR-004 compliant: zero chat `/run` injection in default execution paths.
  - Every executor returns a canonical dict containing:
      * `ok`: bool (`receipt.ok`, True for `'ok' | 'degraded'`, False for `'failed'`)
      * `receipt`: `ActionReceipt.to_dict()` (3-state `'ok' | 'degraded' | 'failed'`)
      * Raw underlying keys preserved for 100% CLI backward compatibility.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Mapping

from .constants import (
    DUSTWALLOW_XY_RATIO,
    HASH_ZONE_ALTERAC_MOUNTAINS,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_IRONFORGE,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
    TANARIS_XY_RATIO,
    WETLANDS_XY_RATIO,
    ZONE_WORLD_MAP_BOUNDS,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_norm_to_world,
    zone_xy_ratio,
)
from .consumable_sync import (
    DEFAULT_FOOD_SLOT,
    DEFAULT_WATER_SLOT,
    build_v22_consumable_audit,
    plan_consumable_slot_sync,
    sync_conjured_consumables,
)
from .field_session import plan_wpl_54_56_new2_return_to_chillwind
from .mana_gem import sync_mana_gem
from .narrow_route import (
    follow_indoor_route,
    get_indoor_route,
    resolve_step_constraints,
)
from .navigation import (
    GOLDSHIRE_BLACKSMITH_DOOR_IN,
    GOLDSHIRE_BLACKSMITH_TO_ROAD,
    GOLDSHIRE_INN_LANDING_TO_TRAINER,
    GOLDSHIRE_INN_STAIRS_UP,
    GOLDSHIRE_INN_TRAINER_TO_ROAD,
    GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH,
    GOLDSHIRE_ROAD_TO_INN_DOOR,
    IRONFORGE_FM_TO_TRAINER,
    IRONFORGE_XY_RATIO,
    elwynn_open_road_bounds,
    heading_to,
    ironforge_street_leg_avoids_nw_grate,
    westfall_open_bounds,
    westfall_plains_escape_heading,
    wetlands_menethil_bounds,
    xy,
)
from .receipts import ActionReceipt, SubcheckReceipt, TerminalState
from .recovery import walk_route_guarded
from .town import (
    CHILLWIND_CAMP_VENDOR_SPEC,
    GADGETZAN_FM_TO_KRINKLE,
    GADGETZAN_KRINKLE_NPC_XY,
    IRONFORGE_TRAINER,
    THERAMORE_FM_TO_PITER,
    THERAMORE_FM_TO_TOWER,
    THERAMORE_INN_JANENE_TO_PLAZA,
    THERAMORE_JANENE_NPC_XY,
    THERAMORE_PITER_NPC_XY,
    bind_hearthstone_at_innkeeper,
    build_town_nav3d,
    get_innkeeper_profile,
    get_mailbox_profile,
    is_inside_theramore_inn,
    maybe_exit_theramore_inn,
    plan_theramore_approach_to_baldruc,
    plan_wpl_to_chillwind_vendor_route,
    repair_and_audit_at_merchant,
    resolve_flight_master_profile,
    run_mailbox_equip_zero_chat,
    train_at_mage_trainer,
    unlock_flight_master,
    vendor_sell_junk,
)
from .town_registry import (
    TRAINER_PROFILES,
    get_town_hub,
    get_trainer_profile,
    resolve_merchant_preset,
)


# Optional riding milestones aligned with `campaign_stages_v1.json` (non-blocking, required=False).
RIDING_LV20_MIN_COPPER: int = 50_000   # 5g Apprentice Riding (skill 75)
RIDING_LV40_MIN_COPPER: int = 600_000  # 60g Journeyman Riding (skill 150)

_RIDING_MILESTONES: tuple[tuple[int, str, int, int], ...] = (
    (20, 'apprentice_riding', 75, RIDING_LV20_MIN_COPPER),
    (40, 'journeyman_riding', 150, RIDING_LV40_MIN_COPPER),
)

_VENDOR_OK_RESULTS: frozenset[str] = frozenset({'sold_junk', 'no_junk_found'})


# ---------------------------------------------------------------------------
# Shared zone bounds / escape heading & indoor helper functions
# ---------------------------------------------------------------------------

def resolve_zone_escape_context(
    zone_mode: str,
    *,
    escape_xy: tuple[float, float] | None = None,
    zone_hash: int | None = None,
) -> tuple[Callable[[dict], bool], Callable[[dict], float], float | None]:
    """Return `(bounds_fn, heading_fn, xy_ratio)` for a town zone context."""
    zm = str(zone_mode or '').strip().lower()
    if zm == 'westfall':
        return westfall_open_bounds, westfall_plains_escape_heading, None
    if zm == 'wetlands':
        anchor = escape_xy or (0.1010, 0.5962)
        return (
            wetlands_menethil_bounds,
            lambda s, _a=anchor: heading_to(xy(s), _a, xy_ratio=WETLANDS_XY_RATIO),
            WETLANDS_XY_RATIO,
        )
    if zm == 'dustwallow':
        anchor = escape_xy or (0.67476, 0.51301)
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW,
            lambda s, _a=anchor: heading_to(xy(s), _a, xy_ratio=DUSTWALLOW_XY_RATIO),
            DUSTWALLOW_XY_RATIO,
        )
    if zm == 'tanaris':
        anchor = escape_xy or GADGETZAN_KRINKLE_NPC_XY
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_TANARIS,
            lambda s, _a=anchor: heading_to(xy(s), _a, xy_ratio=TANARIS_XY_RATIO),
            TANARIS_XY_RATIO,
        )
    if zm in ('western-plaguelands', 'western_plaguelands', 'wpl'):
        wpl_ratio = zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS)
        anchor = escape_xy or CHILLWIND_CAMP_VENDOR_SPEC['stand_xy']
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_WESTERN_PLAGUELANDS,
            lambda s, _a=anchor, _r=wpl_ratio: heading_to(xy(s), _a, _r),
            wpl_ratio,
        )
    if zm == 'duskwood':
        dw_ratio = zone_xy_ratio(HASH_ZONE_DUSKWOOD)
        anchor = escape_xy or (0.7786, 0.4450)
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_DUSKWOOD,
            lambda s, _a=anchor, _r=dw_ratio: heading_to(xy(s), _a, xy_ratio=_r),
            dw_ratio,
        )
    if zm == 'stranglethorn':
        stv_ratio = zone_xy_ratio(HASH_ZONE_STRANGLETHORN)
        anchor = escape_xy or (0.3822, 0.0410)
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_STRANGLETHORN,
            lambda s, _a=anchor, _r=stv_ratio: heading_to(xy(s), _a, xy_ratio=_r),
            stv_ratio,
        )
    if zm == 'winterspring':
        ws_ratio = zone_xy_ratio(HASH_ZONE_WINTERSPRING)
        anchor = escape_xy or (0.6236, 0.3656)
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_WINTERSPRING,
            lambda s, _a=anchor, _r=ws_ratio: heading_to(xy(s), _a, xy_ratio=_r),
            ws_ratio,
        )
    if zm == 'ironforge':
        anchor = escape_xy or (0.5550, 0.4774)
        return (
            lambda s: s.get('zone_hash') == HASH_ZONE_IRONFORGE,
            lambda s, _a=anchor: heading_to(xy(s), _a, xy_ratio=IRONFORGE_XY_RATIO),
            IRONFORGE_XY_RATIO,
        )
    if zone_hash is not None:
        zh_int = int(zone_hash)
        ratio = zone_xy_ratio(zh_int) if zh_int in ZONE_WORLD_MAP_BOUNDS else None
        anchor = escape_xy or (0.430, 0.650)
        return (
            lambda s, _z=zh_int: s.get('zone_hash') == _z,
            lambda s, _a=anchor, _r=ratio: heading_to(xy(s), _a, xy_ratio=_r) if _r else heading_to(xy(s), _a),
            ratio,
        )
    anchor = escape_xy or (0.430, 0.650)
    return (
        elwynn_open_road_bounds,
        lambda s, _a=anchor: heading_to(xy(s), _a),
        None,
    )


def plan_theramore_tower_entry(cur_w, tower_route, tower_start_idx: int = 0) -> dict[str, Any]:
    """Resolve Theramore Mage Tower entry plan from current world XY and optional start index.

    When `tower_start_idx > 0`, the caller is explicitly resuming inside the tower, so
    outdoor `walk_to_tower` is unconditionally skipped and the start index is clamped to
    `[0, len(waypoints) - 1]`. When `tower_start_idx == 0`, checks proximity to any tower
    waypoint (<= 22 yd) or the tower base (<= 75 yd) so standing anywhere inside the tower
    never re-runs the outdoor flight-master approach.
    """
    wps = tower_route.waypoints_world
    start_idx = max(0, min(int(tower_start_idx or 0), len(wps) - 1))
    if start_idx > 0:
        skip_outdoor = True
    else:
        base_d = math.hypot(cur_w[0] - wps[0][0], cur_w[1] - wps[0][1])
        min_wp_d = min(math.hypot(cur_w[0] - wp[0], cur_w[1] - wp[1]) for wp in wps)
        skip_outdoor = base_d <= 75.0 or min_wp_d <= 22.0
    start_wp = wps[start_idx]
    arr_yd, detour_strafe = resolve_step_constraints(tower_route, start_wp)
    return dict(
        tower_start_idx=start_idx,
        skip_outdoor_walk=skip_outdoor,
        start_wp=start_wp,
        start_arrival_radius_yd=float(arr_yd),
        start_detour_strafe=bool(detour_strafe),
    )


def theramore_tower_step_params(
    start_xyz,
    end_xyz,
    *,
    arrival_radius_yd: float = 1.65,
    detour_strafe: bool = False,
) -> dict[str, Any]:
    """Compute tuned step parameters for Theramore Mage Tower climb & descent edges."""
    edge_d2 = math.hypot(end_xyz[0] - start_xyz[0], end_xyz[1] - start_xyz[1])
    z = end_xyz[2] if len(end_xyz) >= 3 else None
    eff_radius = float(arrival_radius_yd)
    eff_strafe = bool(detour_strafe)
    if z is not None and z >= 55.8:
        eff_radius = max(eff_radius, 1.9)
        eff_strafe = False
        max_step_s = 0.36
    elif z is not None and z > 31.8 and edge_d2 < 6.5:
        max_step_s = 0.28
    else:
        max_step_s = 0.36
    return dict(
        arrival_radius_yd=eff_radius,
        detour_strafe=eff_strafe,
        max_step_s=max_step_s,
    )


def _sanitize_indoor_res(res: Any) -> Any:
    if isinstance(res, dict) and isinstance(res.get('attempts_by_step'), dict):
        out = dict(res)
        out['attempts_by_step'] = {
            (f'{k[0]}->{k[1]}' if isinstance(k, tuple) else str(k)): v
            for k, v in res['attempts_by_step'].items()
        }
        return out
    return res


def _read_runtime_state(runtime: Any) -> dict[str, Any]:
    if hasattr(runtime, 'wait_ready') and callable(runtime.wait_ready):
        st = runtime.wait_ready()
        if isinstance(st, dict):
            return st
    if hasattr(runtime, 'read') and callable(runtime.read):
        st = runtime.read()
        if isinstance(st, dict):
            return st
    latest = getattr(runtime, 'latest', None)
    return dict(latest) if isinstance(latest, dict) else {}


def _maybe_capture(runtime: Any, filename: str) -> None:
    io_obj = getattr(runtime, 'io', None)
    tel_obj = getattr(runtime, 'telemetry', None)
    if io_obj is not None and hasattr(io_obj, 'capture') and tel_obj is not None and hasattr(tel_obj, 'capture'):
        try:
            io_obj.capture(tel_obj.capture, filename)
        except Exception:
            pass


def _convert_nested_subchecks(raw_receipt: Mapping[str, Any] | None) -> list[SubcheckReceipt]:
    if not isinstance(raw_receipt, Mapping):
        return []
    out: list[SubcheckReceipt] = []
    for raw_sc in raw_receipt.get('subchecks') or ():
        if isinstance(raw_sc, SubcheckReceipt):
            out.append(raw_sc)
        elif isinstance(raw_sc, Mapping):
            raw_detail = raw_sc.get('detail')
            raw_reason = str(raw_sc.get('reason') or '')
            detail_dict: dict[str, Any] = {}
            if isinstance(raw_detail, Mapping):
                detail_dict = dict(raw_detail)
            elif raw_detail:
                if not raw_reason:
                    raw_reason = str(raw_detail)
                detail_dict = {'note': str(raw_detail)}
            if isinstance(raw_sc.get('metrics'), Mapping) and raw_sc.get('metrics'):
                detail_dict['metrics'] = dict(raw_sc['metrics'])
            out.append(
                SubcheckReceipt(
                    name=str(raw_sc.get('name', 'subcheck')),
                    ok=bool(raw_sc.get('ok', False)),
                    required=bool(raw_sc.get('required', True)),
                    reason=raw_reason,
                    detail=detail_dict,
                )
            )
    return out


def walk_to_mailbox_if_needed(
    runtime: Any,
    spec: Any,
    *,
    walk_timeout: float = 90.0,
    walk_route_guarded_fn: Callable | None = None,
    build_town_nav3d_fn: Callable | None = None,
) -> dict[str, Any]:
    """Walk to `spec.stand_world_xy` when further than 3.5 yd away on an open `runtime`."""
    walk_fn = walk_route_guarded_fn or walk_route_guarded
    nav_fn = build_town_nav3d_fn or build_town_nav3d

    cur = _read_runtime_state(runtime)
    zone_hash = spec.zone_hash or cur.get('zone_hash')
    if not zone_hash or zone_hash not in ZONE_WORLD_MAP_BOUNDS:
        return dict(ok=True, result='skipped_unknown_zone_bounds', dist_yd=None)
    if spec.zone_hash and cur.get('zone_hash') != spec.zone_hash:
        return dict(
            ok=False,
            result='wrong_zone_for_mailbox',
            expected_zone_hash=spec.zone_hash,
            actual_zone_hash=cur.get('zone_hash'),
        )

    cur_w = zone_norm_to_world(*xy(cur), zone_hash)
    dist_yd = math.dist(cur_w, spec.stand_world_xy)
    if dist_yd <= 3.5:
        return dict(ok=True, result='already_near_mailbox', dist_yd=round(dist_yd, 2))

    bounds_fn = (
        elwynn_open_road_bounds
        if zone_hash == HASH_ZONE_ELWYNN_FOREST
        else (lambda s, _zh=zone_hash: s.get('zone_hash') == _zh)
    )
    xy_ratio = zone_xy_ratio(zone_hash)
    inn_exit_rec = None
    nav3d = nav_fn(zone_hash=zone_hash)

    # Inside Theramore Inn -> exit through verified doorway with nav3d=None.
    if (
        spec.key == 'theramore'
        and zone_hash == HASH_ZONE_DUSTWALLOW
        and -3632.0 <= cur_w[0] <= -3605.0
        and -4475.0 <= cur_w[1] <= -4446.5
    ):
        inn_exit_rec = walk_fn(
            runtime,
            THERAMORE_INN_JANENE_TO_PLAZA[:6],
            cast_armor=False,
            arrival_radius=yards_to_norm_radius(1.6, zone_hash),
            max_step_s=0.45,
            detour_strafe=False,
            trim_start=False,
            nav3d=None,
            timeout=min(float(walk_timeout), 60.0),
            in_bounds=bounds_fn,
            xy_ratio=xy_ratio,
        )
        if inn_exit_rec.get('result') != 'completed':
            return dict(
                ok=False,
                result='inn_exit_' + str(inn_exit_rec.get('result')),
                inn_exit=inn_exit_rec,
            )
        cur = inn_exit_rec.get('final') or _read_runtime_state(runtime)
        cur_w = zone_norm_to_world(*xy(cur), zone_hash)
        dist_yd = math.dist(cur_w, spec.stand_world_xy)
        if dist_yd <= 3.5:
            return dict(
                ok=True,
                result='reached_after_inn_exit',
                dist_yd=round(dist_yd, 2),
                inn_exit=inn_exit_rec,
            )

    # Inside Goldshire Lion's Pride Inn -> exit door first.
    if (
        spec.key == 'goldshire'
        and zone_hash == HASH_ZONE_ELWYNN_FOREST
        and 0.4322 <= cur['pos_x'] <= 0.4398
        and 0.6565 <= cur['pos_y'] <= 0.6650
    ):
        if cur['pos_y'] > 0.6610:
            exit_route = GOLDSHIRE_INN_TRAINER_TO_ROAD[:12]
            inn_trim = True
        else:
            door_chain = (
                (0.43270, 0.65977),
                (0.43216, 0.65953),
                (0.43154, 0.65758),
                (0.43008, 0.65667),
                (0.42899, 0.65600),
            )
            exit_route = ((0.4348, 0.6598),) + door_chain if cur['pos_x'] > 0.4345 else door_chain
            inn_trim = False
        inn_exit_rec = walk_fn(
            runtime,
            exit_route,
            cast_armor=False,
            arrival_radius=0.00042,
            max_step_s=0.42,
            detour_strafe=False,
            trim_start=inn_trim,
            nav3d=nav3d,
            timeout=min(float(walk_timeout), 60.0),
            in_bounds=bounds_fn,
            xy_ratio=xy_ratio,
        )
        if inn_exit_rec.get('result') != 'completed':
            return dict(
                ok=False,
                result='inn_exit_' + str(inn_exit_rec.get('result')),
                inn_exit=inn_exit_rec,
            )
        cur = inn_exit_rec.get('final') or _read_runtime_state(runtime)
        cur_w = zone_norm_to_world(*xy(cur), zone_hash)
        dist_yd = math.dist(cur_w, spec.stand_world_xy)
        if dist_yd <= 3.5:
            return dict(
                ok=True,
                result='reached_after_inn_exit',
                dist_yd=round(dist_yd, 2),
                inn_exit=inn_exit_rec,
            )

    stand_norm = world_to_zone_norm(spec.stand_world_xy[0], spec.stand_world_xy[1], zone_hash)
    waypoints = (stand_norm,)
    nav_plan = None
    if nav3d is not None:
        try:
            nav_plan = nav3d.plan_path_norm(xy(cur), stand_norm, zone_hash)
            if nav_plan.get('ok') and nav_plan.get('waypoints_norm'):
                waypoints = tuple(nav_plan['waypoints_norm']) + (stand_norm,)
        except Exception:
            nav_plan = None

    walk_rec = walk_fn(
        runtime,
        waypoints,
        cast_armor=False,
        arrival_radius=yards_to_norm_radius(1.8, zone_hash),
        max_step_s=0.55,
        detour_strafe=False,
        trim_start=True,
        timeout=float(walk_timeout),
        in_bounds=bounds_fn,
        xy_ratio=xy_ratio,
        nav3d=nav3d,
    )
    after_st = walk_rec.get('final') or _read_runtime_state(runtime)
    after_w = zone_norm_to_world(*xy(after_st), zone_hash)
    after_dist = math.dist(after_w, spec.stand_world_xy)
    ok = walk_rec.get('result') == 'completed' or after_dist <= 3.5
    return dict(
        ok=ok,
        result='completed' if ok else ('walk_' + str(walk_rec.get('result'))),
        dist_before_yd=round(dist_yd, 2),
        dist_after_yd=round(after_dist, 2),
        inn_exit=inn_exit_rec,
        nav3d_used=bool(nav_plan and nav_plan.get('ok')),
        walk=walk_rec,
    )


# ---------------------------------------------------------------------------
# Executor 1: Vendor Sell + Repair
# ---------------------------------------------------------------------------

def exec_vendor_sell_repair(
    runtime: Any,
    *,
    merchant_key: str = 'kurran',
    npc_name: str | None = None,
    zone: str | None = None,
    sell_profile: str | None = 'aggressive_leveling_full',
    open_containers: bool = True,
    max_open_containers: int = 32,
    auto_loot: bool = False,
    do_repair: bool = True,
    close_after: bool = True,
    max_sales: int = 64,
    budget_s: float = 300.0,
    max_quality: int = 0,
    max_sell_quality: int | None = None,
    scanner_mode: str = 'builtin_addon',
    walk_to_vendor: bool = False,
    return_via_entry: bool = False,
    already_open: bool = False,
    face_heading: float | None = None,
    # Injectable hooks for offline tests & CLI monkeypatch backward compatibility
    vendor_sell_junk_fn: Callable | None = None,
    walk_route_guarded_fn: Callable | None = None,
    build_town_nav3d_fn: Callable | None = None,
    plan_wpl_to_chillwind_fn: Callable | None = None,
    plan_wpl_54_56_new2_return_fn: Callable | None = None,
) -> dict[str, Any]:
    """Execute vendor container-open, sell-junk, and repair on an already-open `runtime`."""
    sell_fn = vendor_sell_junk_fn or vendor_sell_junk
    walk_fn = walk_route_guarded_fn or walk_route_guarded
    nav_fn = build_town_nav3d_fn or build_town_nav3d
    wpl_plan_fn = plan_wpl_to_chillwind_fn or plan_wpl_to_chillwind_vendor_route
    wpl_rev_fn = plan_wpl_54_56_new2_return_fn or plan_wpl_54_56_new2_return_to_chillwind

    preset = resolve_merchant_preset(
        merchant_key,
        npc_name=npc_name,
        face_heading=face_heading,
        zone=zone,
    )
    eff_merchant = str(merchant_key or preset.key).strip().lower()
    eff_npc = preset.npc_name
    eff_heading = preset.face_heading
    scan_pts = preset.scan_points
    zone_mode = preset.zone
    bounds_fn, heading_fn, _xy_ratio = resolve_zone_escape_context(
        zone_mode,
        zone_hash=preset.zone_hash,
    )

    walk_rec: dict[str, Any] | None = None
    subchecks: list[SubcheckReceipt] = []

    def _walk_failed(result_code: str, **extra: Any) -> dict[str, Any]:
        subchecks.append(
            SubcheckReceipt(
                name='walk_to_vendor',
                ok=False,
                required=True,
                reason=result_code,
            )
        )
        receipt = ActionReceipt.build(
            'vendor_sell_repair',
            subchecks,
            terminal_state=TerminalState.BLOCKED,
            reason=result_code,
            details={'merchant_key': eff_merchant, 'npc_name': eff_npc, 'zone': zone_mode},
        )
        out = dict(result=result_code, ok=False, **extra)
        out['receipt'] = receipt.to_dict()
        return out

    if walk_to_vendor and not already_open and eff_merchant in ('chillwind', 'leonard', 'chillwind_camp'):
        cur_st = _read_runtime_state(runtime)
        alterac_walk_rec = None
        if cur_st.get('zone_hash') == HASH_ZONE_ALTERAC_MOUNTAINS:
            alt_anchors = (
                (595.5, -1305.9),
                (618.7, -1344.0),
                (640.0, -1429.3),
                (682.7, -1450.7),
                (758.1, -1466.4),
                (810.7, -1479.1),
                (855.1, -1493.8),
                (955.0, -1500.0),
            )
            cur_alt_w = zone_norm_to_world(*xy(cur_st), HASH_ZONE_ALTERAC_MOUNTAINS)
            start_i = min(
                range(len(alt_anchors)),
                key=lambda i: (alt_anchors[i][0] - cur_alt_w[0]) ** 2 + (alt_anchors[i][1] - cur_alt_w[1]) ** 2,
            )
            alt_wps = [
                world_to_zone_norm(wx, wy, HASH_ZONE_ALTERAC_MOUNTAINS)
                for wx, wy in alt_anchors[start_i:]
            ]
            alt_ratio = zone_xy_ratio(HASH_ZONE_ALTERAC_MOUNTAINS)
            alt_north = world_to_zone_norm(955.0, -1500.0, HASH_ZONE_ALTERAC_MOUNTAINS)
            alterac_walk_rec = walk_fn(
                runtime,
                alt_wps,
                cast_armor=True,
                arrival_radius=yards_to_norm_radius(5.0, HASH_ZONE_ALTERAC_MOUNTAINS),
                timeout=max(60.0, float(budget_s) * 0.45),
                exit_heading_fn=lambda s: heading_to(xy(s), alt_north, alt_ratio),
                in_bounds=lambda s: s.get('zone_hash') in (HASH_ZONE_ALTERAC_MOUNTAINS, HASH_ZONE_WESTERN_PLAGUELANDS),
                stop_if=lambda s: s.get('zone_hash') == HASH_ZONE_WESTERN_PLAGUELANDS,
                nav3d=nav_fn(zone_hash=HASH_ZONE_ALTERAC_MOUNTAINS, zone='alterac-mountains'),
                xy_ratio=alt_ratio,
            )
            cur_st = alterac_walk_rec.get('final') or _read_runtime_state(runtime)
        if cur_st.get('zone_hash') != HASH_ZONE_WESTERN_PLAGUELANDS:
            return _walk_failed('wrong_zone_for_chillwind_walk', alterac_walk=alterac_walk_rec, final=cur_st)
        cur_w = zone_norm_to_world(*xy(cur_st), HASH_ZONE_WESTERN_PLAGUELANDS)
        use_reverse_entry = bool(return_via_entry) or (cur_w[0] >= 1450.0)
        plan = wpl_rev_fn(cur_w) if use_reverse_entry else wpl_plan_fn(cur_w)
        if not plan.get('ok'):
            return _walk_failed('walk_to_vendor_plan_failed', plan=plan, alterac_walk=alterac_walk_rec, final=cur_st)
        walk_rec = walk_fn(
            runtime,
            plan['waypoints_norm'],
            cast_armor=True,
            arrival_radius=yards_to_norm_radius(3.0, HASH_ZONE_WESTERN_PLAGUELANDS),
            timeout=max(120.0 if use_reverse_entry else 60.0, float(budget_s) * 0.75),
            exit_heading_fn=heading_fn,
            in_bounds=bounds_fn,
            allow_water_transit=bool(plan.get('allow_water_transit', False)),
            nav3d=nav_fn(zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, zone='western-plaguelands'),
            xy_ratio=zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS),
        )
        if alterac_walk_rec is not None:
            walk_rec['alterac_recovery_walk'] = alterac_walk_rec
        if walk_rec.get('result') != 'completed':
            return _walk_failed(
                'walk_to_vendor_' + str(walk_rec.get('result')),
                walk=walk_rec,
                final=walk_rec.get('final'),
            )
        subchecks.append(SubcheckReceipt(name='walk_to_vendor', ok=True, required=True, reason='completed'))

    elif walk_to_vendor and not already_open and eff_merchant in ('piter', 'theramore'):
        cur_st = _read_runtime_state(runtime)
        if cur_st.get('zone_hash') != HASH_ZONE_DUSTWALLOW:
            return _walk_failed('wrong_zone_for_theramore_vendor_walk', final=cur_st)
        piter_nav = nav_fn(zone_hash=HASH_ZONE_DUSTWALLOW, zone='dustwallow')
        inn_exit = maybe_exit_theramore_inn(
            runtime,
            state=cur_st,
            walk_fn=walk_fn,
            timeout=min(90.0, float(budget_s) * 0.5),
            exit_heading_fn=heading_fn,
            in_bounds=bounds_fn,
        )
        if not inn_exit.get('ok'):
            return _walk_failed(
                'walk_to_vendor_' + str(inn_exit.get('reason') or 'inn_exit_failed'),
                walk=inn_exit.get('walk'),
                final=inn_exit.get('final'),
            )
        if inn_exit.get('exited'):
            piter_w = zone_norm_to_world(*THERAMORE_FM_TO_PITER[-1], HASH_ZONE_DUSTWALLOW)
            plaza_plan = (
                piter_nav.plan_path_world((-3669.34, -4465.62, 12.04), (piter_w[0], piter_w[1], 12.1), map_id=1)
                if piter_nav is not None
                else None
            )
            piter_route = (
                tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in plaza_plan['waypoints_world'])
                if (plaza_plan and plaza_plan.get('ok') and plaza_plan.get('waypoints_world'))
                else THERAMORE_FM_TO_PITER
            )
        else:
            cur_w = zone_norm_to_world(*xy(cur_st), HASH_ZONE_DUSTWALLOW)
            min_fm_piter_d = min(
                math.dist(cur_w, zone_norm_to_world(wx, wy, HASH_ZONE_DUSTWALLOW))
                for wx, wy in THERAMORE_FM_TO_PITER
            )
            piter_w = zone_norm_to_world(*THERAMORE_FM_TO_PITER[-1], HASH_ZONE_DUSTWALLOW)
            direct_plan = (
                piter_nav.plan_path_world((cur_w[0], cur_w[1], 12.5), (piter_w[0], piter_w[1], 12.1), map_id=1, epsilon_yd=0.6)
                if (piter_nav is not None and min_fm_piter_d > 12.0)
                else None
            )
            piter_route = (
                tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in direct_plan['waypoints_world'])
                if (isinstance(direct_plan, dict) and direct_plan.get('ok') and direct_plan.get('waypoints_world'))
                else THERAMORE_FM_TO_PITER
            )
        walk_rec = walk_fn(
            runtime,
            piter_route,
            cast_armor=False,
            arrival_radius=0.00080,
            max_step_s=0.50,
            detour_strafe=True,
            trim_start=True,
            timeout=min(120.0, float(budget_s)),
            exit_heading_fn=heading_fn,
            in_bounds=bounds_fn,
            nav3d=piter_nav,
            xy_ratio=DUSTWALLOW_XY_RATIO,
        )
        if walk_rec.get('result') != 'completed':
            return _walk_failed(
                'walk_to_vendor_' + str(walk_rec.get('result')),
                walk=walk_rec,
                final=walk_rec.get('final'),
            )
        subchecks.append(SubcheckReceipt(name='walk_to_vendor', ok=True, required=True, reason='completed'))

    elif walk_to_vendor and not already_open and eff_merchant in ('krinkle', 'gadgetzan'):
        cur_st = _read_runtime_state(runtime)
        if cur_st.get('zone_hash') != HASH_ZONE_TANARIS:
            return _walk_failed('wrong_zone_for_gadgetzan_vendor_walk', final=cur_st)
        walk_rec = walk_fn(
            runtime,
            GADGETZAN_FM_TO_KRINKLE,
            cast_armor=False,
            arrival_radius=0.00080,
            max_step_s=0.50,
            detour_strafe=True,
            trim_start=True,
            timeout=min(120.0, float(budget_s)),
            exit_heading_fn=heading_fn,
            in_bounds=bounds_fn,
            nav3d=nav_fn(zone_hash=HASH_ZONE_TANARIS, zone='tanaris'),
            xy_ratio=TANARIS_XY_RATIO,
        )
        if walk_rec.get('result') != 'completed':
            return _walk_failed(
                'walk_to_vendor_' + str(walk_rec.get('result')),
                walk=walk_rec,
                final=walk_rec.get('final'),
            )
        subchecks.append(SubcheckReceipt(name='walk_to_vendor', ok=True, required=True, reason='completed'))

    # Dynamic facing heading for merchants whose stand-to-NPC bearing depends on current XY.
    if face_heading is None and eff_merchant in ('piter', 'theramore') and not already_open:
        st_face = _read_runtime_state(runtime)
        if st_face.get('zone_hash') == HASH_ZONE_DUSTWALLOW:
            eff_heading = heading_to(xy(st_face), THERAMORE_PITER_NPC_XY, xy_ratio=DUSTWALLOW_XY_RATIO)
    elif face_heading is None and eff_merchant in ('krinkle', 'gadgetzan') and not already_open:
        st_face = _read_runtime_state(runtime)
        if st_face.get('zone_hash') == HASH_ZONE_TANARIS:
            eff_heading = heading_to(xy(st_face), GADGETZAN_KRINKLE_NPC_XY, xy_ratio=TANARIS_XY_RATIO)
    elif face_heading is None and eff_merchant in ('chillwind', 'leonard', 'chillwind_camp') and not already_open:
        st_face = _read_runtime_state(runtime)
        if st_face.get('zone_hash') == HASH_ZONE_WESTERN_PLAGUELANDS:
            eff_heading = (
                heading_to(
                    xy(st_face),
                    CHILLWIND_CAMP_VENDOR_SPEC['npc_xy'],
                    zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS),
                )
                + 0.20
            ) % (2.0 * math.pi)

    raw = sell_fn(
        runtime,
        npc_name=eff_npc,
        face_heading=eff_heading,
        scan_points=scan_pts,
        already_open=already_open,
        do_repair=do_repair,
        close_after=close_after,
        max_sales=max_sales,
        budget_s=budget_s,
        max_quality=max_quality,
        max_sell_quality=max_sell_quality,
        sell_profile=sell_profile,
        scanner_mode=scanner_mode,
        open_containers=open_containers,
        max_open_containers=max_open_containers,
        auto_loot=auto_loot,
    )
    rec: dict[str, Any] = dict(raw) if isinstance(raw, Mapping) else {'result': str(raw)}
    if walk_rec is not None:
        rec['walk_to_vendor'] = walk_rec

    sell_result = str(rec.get('result') or '')
    sell_ok = sell_result in _VENDOR_OK_RESULTS

    nested_subchecks = _convert_nested_subchecks(
        rec.get('receipt') if isinstance(rec.get('receipt'), Mapping) else None
    )
    if nested_subchecks:
        subchecks.extend(nested_subchecks)
    else:
        subchecks.append(
            SubcheckReceipt(
                name='sell_junk',
                ok=sell_ok,
                required=True,
                reason=sell_result or ('ok' if sell_ok else 'failed'),
            )
        )
        if do_repair:
            repair_raw = rec.get('repair')
            repair_ok = True
            repair_reason = 'skipped_or_not_needed'
            if isinstance(repair_raw, Mapping):
                repair_ok = bool(repair_raw.get('ok', True))
                repair_reason = str(repair_raw.get('reason') or repair_raw.get('result') or ('ok' if repair_ok else 'repair_failed'))
            subchecks.append(
                SubcheckReceipt(
                    name='repair',
                    ok=repair_ok,
                    required=False,
                    reason=repair_reason,
                )
            )

    receipt = ActionReceipt.build(
        'vendor_sell_repair',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED if sell_ok else TerminalState.BLOCKED,
        reason=sell_result,
        details={'merchant_key': eff_merchant, 'npc_name': eff_npc, 'zone': zone_mode},
    )
    rec['ok'] = receipt.ok and sell_ok
    rec['receipt'] = receipt.to_dict()
    return rec


# ---------------------------------------------------------------------------
# Executor 2: Train Mage (Goldshire / Theramore / Ironforge / Generic Trainer)
# ---------------------------------------------------------------------------

def exec_train_mage(
    runtime: Any,
    *,
    trainer_key: str = 'goldshire',
    action: str = 'train-mage',
    max_trains: int = 12,
    skip_walk_in: bool = False,
    skip_walk_out: bool = False,
    walk_timeout: float = 120.0,
    tower_start_idx: int = 0,
    # Injectable hooks for offline tests & CLI monkeypatch backward compatibility
    walk_route_guarded_fn: Callable | None = None,
    build_town_nav3d_fn: Callable | None = None,
    follow_indoor_route_fn: Callable | None = None,
    train_at_mage_trainer_fn: Callable | None = None,
    repair_and_audit_fn: Callable | None = None,
    turn_to_fn: Callable | None = None,
) -> dict[str, Any]:
    """Execute Mage spell training (or Goldshire repair-audit / Theramore descend-tower) on an open `runtime`."""
    walk_fn = walk_route_guarded_fn or walk_route_guarded
    nav_fn = build_town_nav3d_fn or build_town_nav3d
    follow_fn = follow_indoor_route_fn or follow_indoor_route
    train_fn = train_at_mage_trainer_fn or train_at_mage_trainer
    repair_fn = repair_and_audit_fn or repair_and_audit_at_merchant
    if turn_to_fn is None:
        from .navigation import turn_to as eff_turn_to
    else:
        eff_turn_to = turn_to_fn

    norm_key = str(trainer_key or 'goldshire').strip().lower()
    subchecks: list[SubcheckReceipt] = []

    # --- Branch A: Theramore Mage Tower (Horace Alder) ---
    if norm_key in ('theramore', 'horace'):
        if action not in ('train-mage', 'descend-tower'):
            raise ValueError(
                f'theramore trainer supports action train-mage or descend-tower, got {action!r}'
            )
        tower_route = get_indoor_route('theramore_mage_tower')
        dw_bounds = lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW
        rec: dict[str, Any] = dict(
            hub='theramore',
            action=action,
            npc_name='Horace Alder',
            result='init',
            walk_to_tower=None,
            climb_tower=None,
            service=None,
            descend_tower=None,
        )
        cur = _read_runtime_state(runtime)
        if cur.get('zone_hash') != HASH_ZONE_DUSTWALLOW:
            rec['result'] = 'wrong_zone_for_theramore_training'
            rec['final'] = cur
            receipt = ActionReceipt.build(
                'train_mage',
                [SubcheckReceipt('zone_check', False, required=True, reason=rec['result'])],
                terminal_state=TerminalState.BLOCKED,
                reason=rec['result'],
            )
            rec['ok'] = False
            rec['receipt'] = receipt.to_dict()
            return rec

        theramore_nav3d = nav_fn(zone_hash=HASH_ZONE_DUSTWALLOW, zone='dustwallow')

        def _make_tower_step():
            def _tower_step(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd=1.5, detour_strafe=False):
                wp = end_xyz
                tuned = theramore_tower_step_params(
                    start_xyz,
                    end_xyz,
                    arrival_radius_yd=arrival_radius_yd,
                    detour_strafe=detour_strafe,
                )
                tgt_norm = world_to_zone_norm(wp[0], wp[1], HASH_ZONE_DUSTWALLOW)
                arr_norm = yards_to_norm_radius(tuned['arrival_radius_yd'], HASH_ZONE_DUSTWALLOW)
                step_nav3d = (
                    theramore_nav3d
                    if (float(start_xyz[2]) < 25.0 and float(end_xyz[2]) < 25.0)
                    else None
                )
                step_rec = walk_fn(
                    runtime,
                    (tgt_norm,),
                    cast_armor=False,
                    arrival_radius=arr_norm,
                    max_step_s=tuned['max_step_s'],
                    detour_strafe=tuned['detour_strafe'],
                    trim_start=False,
                    xy_ratio=DUSTWALLOW_XY_RATIO,
                    nav3d=step_nav3d,
                    timeout=min(25.0, float(walk_timeout)),
                    in_bounds=dw_bounds,
                )
                return {'ok': step_rec.get('result') == 'completed', 'detail': step_rec}
            return _tower_step

        if action == 'descend-tower':
            cur_w = zone_norm_to_world(*xy(cur), HASH_ZONE_DUSTWALLOW)
            start_i = int(tower_start_idx or 0)
            if start_i <= 0:
                start_i = min(
                    range(len(tower_route.waypoints_world)),
                    key=lambda i: math.dist(cur_w, tower_route.waypoints_world[i][:2]),
                )
            start_wp = tower_route.waypoints_world[start_i]
            start_norm = world_to_zone_norm(start_wp[0], start_wp[1], HASH_ZONE_DUSTWALLOW)
            walk_fn(
                runtime,
                (start_norm,),
                cast_armor=False,
                arrival_radius=yards_to_norm_radius(0.9, HASH_ZONE_DUSTWALLOW),
                max_step_s=0.25,
                detour_strafe=False,
                trim_start=False,
                xy_ratio=DUSTWALLOW_XY_RATIO,
                nav3d=None,
                timeout=12.0,
                in_bounds=dw_bounds,
            )
            rec['descend_tower'] = _sanitize_indoor_res(
                follow_fn(
                    tower_route,
                    _make_tower_step(),
                    direction='reverse',
                    start_idx=start_i,
                    max_retries_per_step=5,
                )
            )
            desc_ok = bool(rec['descend_tower'].get('ok'))
            rec['result'] = 'descended' if desc_ok else 'descend_tower_failed'
            receipt = ActionReceipt.build(
                'descend_tower',
                [SubcheckReceipt('descend_tower', desc_ok, required=True, reason=rec['result'])],
                terminal_state=TerminalState.TASK_COMPLETED if desc_ok else TerminalState.BLOCKED,
                reason=rec['result'],
            )
            rec['ok'] = receipt.ok
            rec['receipt'] = receipt.to_dict()
            return rec

        walk_ok = True
        if not skip_walk_in:
            cur_w = zone_norm_to_world(*xy(cur), HASH_ZONE_DUSTWALLOW)
            entry_plan = plan_theramore_tower_entry(cur_w, tower_route, tower_start_idx)
            tower_start = entry_plan['tower_start_idx']
            if not entry_plan['skip_outdoor_walk']:
                tower_outdoor_route = THERAMORE_FM_TO_TOWER
                tower_outdoor_trim = True
                inn_exit = maybe_exit_theramore_inn(
                    runtime,
                    state=cur,
                    walk_fn=walk_fn,
                    timeout=min(90.0, float(walk_timeout)),
                    in_bounds=dw_bounds,
                )
                if not inn_exit.get('ok'):
                    rec['walk_to_tower'] = inn_exit.get('walk')
                    rec['inn_exit'] = inn_exit
                    rec['result'] = 'walk_to_tower_' + str(inn_exit.get('reason') or 'inn_exit_failed')
                    walk_ok = False
                elif inn_exit.get('exited'):
                    rec['inn_exit'] = inn_exit
                    cur = inn_exit.get('final') or _read_runtime_state(runtime)
                    cur_w = zone_norm_to_world(*xy(cur), HASH_ZONE_DUSTWALLOW)
                if walk_ok and int(cur.get('subzone_hash') or 0) == 53274:
                    if math.dist(cur_w, (-3709.658, -4513.762)) <= 12.0 or theramore_nav3d is None:
                        citadel_exit = (
                            (0.67428, 0.47962),
                            (0.67641, 0.48175),
                            (0.67834, 0.47962),
                            (0.67719, 0.47610),
                            (0.67468, 0.47131),
                            (0.67168, 0.47352),
                        )
                    else:
                        cit_plan = theramore_nav3d.plan_path_world(
                            (cur_w[0], cur_w[1], 12.2),
                            (-3682.918, -4517.07, 11.16),
                            map_id=1,
                            epsilon_yd=0.5,
                        )
                        citadel_exit = (
                            tuple(
                                world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW)
                                for p in cit_plan['waypoints_world']
                            )
                            + ((0.67168, 0.47352),)
                            if (cit_plan and cit_plan.get('ok') and cit_plan.get('waypoints_world'))
                            else ((0.67834, 0.47962), (0.67719, 0.47610), (0.67468, 0.47131), (0.67168, 0.47352))
                        )
                    citadel_rec = walk_fn(
                        runtime,
                        citadel_exit,
                        cast_armor=False,
                        arrival_radius=yards_to_norm_radius(1.6, HASH_ZONE_DUSTWALLOW),
                        max_step_s=0.45,
                        detour_strafe=True,
                        trim_start=False,
                        xy_ratio=DUSTWALLOW_XY_RATIO,
                        nav3d=None,
                        timeout=min(60.0, float(walk_timeout)),
                        in_bounds=dw_bounds,
                    )
                    if citadel_rec.get('result') != 'completed':
                        rec['walk_to_tower'] = citadel_rec
                        rec['result'] = 'walk_to_tower_citadel_exit_' + str(citadel_rec.get('result'))
                        walk_ok = False
                    else:
                        cur = citadel_rec.get('final') or _read_runtime_state(runtime)
                        cur_w = zone_norm_to_world(*xy(cur), HASH_ZONE_DUSTWALLOW)
                if walk_ok and theramore_nav3d is not None and THERAMORE_FM_TO_TOWER:
                    best_i, best_d, best_w = min(
                        (
                            (
                                i,
                                math.dist(cur_w, zone_norm_to_world(wx, wy, HASH_ZONE_DUSTWALLOW)),
                                zone_norm_to_world(wx, wy, HASH_ZONE_DUSTWALLOW),
                            )
                            for i, (wx, wy) in enumerate(THERAMORE_FM_TO_TOWER)
                        ),
                        key=lambda item: item[1],
                    )
                    if best_d > 12.0:
                        lead_plan = theramore_nav3d.plan_path_world(
                            (cur_w[0], cur_w[1], 12.5),
                            (best_w[0], best_w[1], 12.5),
                            map_id=1,
                            epsilon_yd=0.5,
                        )
                        if lead_plan and lead_plan.get('ok') and lead_plan.get('waypoints_world'):
                            lead_norm = tuple(
                                world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW)
                                for p in lead_plan['waypoints_world']
                            )
                            tower_outdoor_route = lead_norm + tuple(THERAMORE_FM_TO_TOWER[best_i:])
                            tower_outdoor_trim = False
                if walk_ok:
                    rec['walk_to_tower'] = walk_fn(
                        runtime,
                        tower_outdoor_route,
                        cast_armor=False,
                        arrival_radius=0.0010,
                        max_step_s=0.55,
                        detour_strafe=True,
                        trim_start=tower_outdoor_trim,
                        xy_ratio=DUSTWALLOW_XY_RATIO,
                        nav3d=theramore_nav3d,
                        timeout=walk_timeout,
                        in_bounds=dw_bounds,
                    )
                    walk_ok = rec['walk_to_tower'].get('result') == 'completed'
                    if not walk_ok:
                        rec['result'] = 'walk_to_tower_' + str(rec['walk_to_tower'].get('result'))
            if walk_ok:
                start_wp = entry_plan['start_wp']
                base_norm = world_to_zone_norm(start_wp[0], start_wp[1], HASH_ZONE_DUSTWALLOW)
                base_rec = walk_fn(
                    runtime,
                    (base_norm,),
                    cast_armor=False,
                    arrival_radius=yards_to_norm_radius(
                        max(2.0, entry_plan['start_arrival_radius_yd']),
                        HASH_ZONE_DUSTWALLOW,
                    ),
                    max_step_s=0.36,
                    detour_strafe=entry_plan['start_detour_strafe'],
                    trim_start=False,
                    xy_ratio=DUSTWALLOW_XY_RATIO,
                    nav3d=(theramore_nav3d if float(start_wp[2]) < 25.0 else None),
                    timeout=min(30.0, float(walk_timeout)),
                    in_bounds=dw_bounds,
                )
                walk_ok = base_rec.get('result') == 'completed'
                if not walk_ok:
                    rec['result'] = 'walk_to_tower_base_' + str(base_rec.get('result'))
            if walk_ok:
                top_idx = min(30, len(tower_route.waypoints_world) - 1)
                rec['climb_tower'] = _sanitize_indoor_res(
                    follow_fn(
                        tower_route,
                        _make_tower_step(),
                        direction='forward',
                        start_idx=tower_start,
                        end_idx=top_idx,
                        max_retries_per_step=3,
                    )
                )
                walk_ok = bool(rec['climb_tower'].get('ok'))
                if not walk_ok:
                    rec['result'] = 'climb_tower_failed'
            subchecks.append(
                SubcheckReceipt(
                    name='walk_in',
                    ok=walk_ok,
                    required=True,
                    reason='completed' if walk_ok else rec['result'],
                )
            )

        if walk_ok:
            horace_spec = get_trainer_profile('horace')
            horace_w = horace_spec.world_xyz if (horace_spec and horace_spec.world_xyz) else (-3738.56, -4442.27, 56.36)
            horace_norm = world_to_zone_norm(horace_w[0], horace_w[1], HASH_ZONE_DUSTWALLOW)
            walk_fn(
                runtime,
                (horace_norm,),
                cast_armor=False,
                arrival_radius=yards_to_norm_radius(1.6, HASH_ZONE_DUSTWALLOW),
                max_step_s=0.30,
                detour_strafe=False,
                trim_start=False,
                xy_ratio=DUSTWALLOW_XY_RATIO,
                timeout=15.0,
                in_bounds=dw_bounds,
            )
            look_wp = tower_route.waypoints_world[min(29, len(tower_route.waypoints_world) - 1)]
            look_norm = world_to_zone_norm(look_wp[0], look_wp[1], HASH_ZONE_DUSTWALLOW)
            cur_top = _read_runtime_state(runtime)
            horace_heading = heading_to(xy(cur_top), look_norm, xy_ratio=DUSTWALLOW_XY_RATIO)
            try:
                eff_turn_to(
                    horace_heading,
                    cur_top,
                    read=runtime.read,
                    send=runtime.send_key,
                    allowed=lambda s: runtime.running and not s.get('dead') and not s.get('combat'),
                    tolerance=0.14,
                    timeout=2.5,
                    clock=runtime.clock,
                )
            except Exception:
                pass
            rec['service'] = train_fn(
                runtime,
                npc_name='Horace Alder',
                face_heading=horace_heading,
                patrolling=True,
                patrol_wait_budget_s=85.0,
                patrol_click_y_offsets=(45, 95, 145),
                patrol_allow_close_in=False,
                patrol_look_around_interval_s=22.0,
                max_trains=max_trains,
            )
            svc_ok = rec['service'].get('result') in ('trained', 'no_available_spells')
            if not svc_ok:
                rec['service_static_fallback'] = train_fn(
                    runtime,
                    npc_name='Horace Alder',
                    face_heading=horace_heading,
                    patrolling=False,
                    max_trains=max_trains,
                )
                if rec['service_static_fallback'].get('result') in ('trained', 'no_available_spells'):
                    rec['service'] = rec['service_static_fallback']
                    svc_ok = True
            subchecks.append(
                SubcheckReceipt(
                    name='train_mage',
                    ok=svc_ok,
                    required=True,
                    reason=str(rec['service'].get('result') or ('ok' if svc_ok else 'failed')),
                )
            )
            desc_ok = True
            if not skip_walk_out and svc_ok:
                top_idx = min(30, len(tower_route.waypoints_world) - 1)
                top_wp = tower_route.waypoints_world[top_idx]
                top_norm = world_to_zone_norm(top_wp[0], top_wp[1], HASH_ZONE_DUSTWALLOW)
                walk_fn(
                    runtime,
                    (top_norm,),
                    cast_armor=False,
                    arrival_radius=yards_to_norm_radius(2.0, HASH_ZONE_DUSTWALLOW),
                    max_step_s=0.36,
                    detour_strafe=False,
                    trim_start=False,
                    xy_ratio=DUSTWALLOW_XY_RATIO,
                    timeout=15.0,
                    in_bounds=dw_bounds,
                )
                rec['descend_tower'] = _sanitize_indoor_res(
                    follow_fn(
                        tower_route,
                        _make_tower_step(),
                        direction='reverse',
                        start_idx=top_idx,
                        max_retries_per_step=3,
                    )
                )
                desc_ok = bool(rec['descend_tower'].get('ok'))
                subchecks.append(
                    SubcheckReceipt(
                        name='descend_tower',
                        ok=desc_ok,
                        required=True,
                        reason='descended' if desc_ok else 'descend_tower_failed',
                    )
                )
            rec['result'] = (
                rec['service']['result'] if (svc_ok and desc_ok)
                else (rec['service']['result'] if not svc_ok else 'descend_tower_failed')
            )

        receipt = ActionReceipt.build(
            'train_mage',
            subchecks,
            terminal_state=TerminalState.TASK_COMPLETED if rec['result'] in ('trained', 'no_available_spells') else TerminalState.BLOCKED,
            reason=str(rec['result']),
            details={'trainer_key': 'horace', 'hub': 'theramore'},
        )
        rec['ok'] = receipt.ok and rec['result'] in ('trained', 'no_available_spells')
        rec['receipt'] = receipt.to_dict()
        return rec

    # --- Branch B: Ironforge (Juli Stormkettle) ---
    if norm_key in ('ironforge', 'juli'):
        s = _read_runtime_state(runtime)
        if (
            action == 'train-mage'
            and ironforge_street_leg_avoids_nw_grate(s, xy(s))
            and max(abs(a - b) for a, b in zip(xy(s), IRONFORGE_FM_TO_TRAINER[-1])) < 0.005
        ):
            raw = train_fn(
                runtime,
                npc_name=IRONFORGE_TRAINER,
                face_heading=heading_to(xy(s), (0.2630, 0.0676), xy_ratio=IRONFORGE_XY_RATIO),
                max_trains=max_trains,
            )
            rec = dict(raw) if isinstance(raw, Mapping) else {'result': str(raw)}
            svc_ok = rec.get('result') in ('trained', 'no_available_spells')
            subchecks.append(
                SubcheckReceipt(
                    name='train_mage',
                    ok=svc_ok,
                    required=True,
                    reason=str(rec.get('result') or ''),
                )
            )
        else:
            rec = dict(result='wrong_trainer_start')
            svc_ok = False
            subchecks.append(
                SubcheckReceipt(
                    name='ironforge_trainer_position',
                    ok=False,
                    required=True,
                    reason='wrong_trainer_start',
                )
            )
        receipt = ActionReceipt.build(
            'train_mage',
            subchecks,
            terminal_state=TerminalState.TASK_COMPLETED if svc_ok else TerminalState.BLOCKED,
            reason=str(rec.get('result') or ''),
            details={'trainer_key': 'juli', 'hub': 'ironforge'},
        )
        rec['ok'] = receipt.ok and svc_ok
        rec['receipt'] = receipt.to_dict()
        return rec

    # --- Branch C: Goldshire (Zaldimar Wefhellt / Kurran repair-audit) ---
    if norm_key in ('goldshire', 'zaldimar'):
        action_map = {
            'repair-audit': (GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH, GOLDSHIRE_BLACKSMITH_DOOR_IN, GOLDSHIRE_BLACKSMITH_TO_ROAD),
            'train-mage': (GOLDSHIRE_ROAD_TO_INN_DOOR, GOLDSHIRE_INN_STAIRS_UP, GOLDSHIRE_INN_TRAINER_TO_ROAD),
        }
        outdoor_in_pts, indoor_in_pts, walk_out_pts = action_map[action]
        bounds_fn = elwynn_open_road_bounds
        rec = dict(
            action=action,
            result='init',
            walk_in_outdoor=None,
            walk_in=None,
            service=None,
            walk_out=None,
        )
        walk_in_ok = True
        goldshire_nav3d = nav_fn(zone_hash=HASH_ZONE_ELWYNN_FOREST, zone='elwynn')
        if not skip_walk_in:
            cur = _read_runtime_state(runtime)
            if (
                action == 'train-mage'
                and 0.4365 <= cur['pos_x'] <= 0.4400
                and 0.6625 <= cur['pos_y'] <= 0.6650
            ):
                rec['walk_in'] = walk_fn(
                    runtime,
                    GOLDSHIRE_INN_LANDING_TO_TRAINER,
                    cast_armor=False,
                    arrival_radius=0.00042,
                    max_step_s=0.42,
                    detour_strafe=False,
                    trim_start=False,
                    nav3d=goldshire_nav3d,
                    timeout=walk_timeout,
                    in_bounds=bounds_fn,
                )
                walk_in_ok = rec['walk_in']['result'] == 'completed'
                if not walk_in_ok:
                    rec['result'] = 'walk_in_' + rec['walk_in']['result']
            elif (
                action == 'train-mage'
                and 0.4352 <= cur['pos_x'] <= 0.4395
                and 0.6565 <= cur['pos_y'] <= 0.6602
            ):
                rec['walk_in'] = walk_fn(
                    runtime,
                    ((0.4363, 0.6595), *GOLDSHIRE_INN_STAIRS_UP[2:]),
                    cast_armor=False,
                    arrival_radius=0.00042,
                    max_step_s=0.42,
                    detour_strafe=False,
                    trim_start=False,
                    nav3d=goldshire_nav3d,
                    timeout=walk_timeout,
                    in_bounds=bounds_fn,
                )
                walk_in_ok = rec['walk_in']['result'] == 'completed'
                if not walk_in_ok:
                    rec['result'] = 'walk_in_' + rec['walk_in']['result']
            elif (
                action == 'train-mage'
                and 0.4395 < cur['pos_x'] <= 0.4465
                and 0.6580 <= cur['pos_y'] <= 0.6675
            ):
                inn_alcove_out = (
                    (0.4425, 0.6588),
                    (0.4395, 0.6580),
                    (0.4369, 0.6579),
                    (0.4363, 0.6595),
                )
                rec['walk_in_outdoor'] = walk_fn(
                    runtime,
                    inn_alcove_out,
                    cast_armor=False,
                    arrival_radius=0.00055,
                    max_step_s=0.45,
                    detour_strafe=True,
                    trim_start=False,
                    nav3d=goldshire_nav3d,
                    timeout=walk_timeout,
                    in_bounds=bounds_fn,
                )
                if rec['walk_in_outdoor']['result'] == 'completed':
                    rec['walk_in'] = walk_fn(
                        runtime,
                        GOLDSHIRE_INN_STAIRS_UP[2:],
                        cast_armor=False,
                        arrival_radius=0.00042,
                        max_step_s=0.42,
                        detour_strafe=False,
                        trim_start=False,
                        nav3d=goldshire_nav3d,
                        timeout=walk_timeout,
                        in_bounds=bounds_fn,
                    )
                    walk_in_ok = rec['walk_in']['result'] == 'completed'
                    if not walk_in_ok:
                        rec['result'] = 'walk_in_' + rec['walk_in']['result']
                else:
                    walk_in_ok = False
                    rec['result'] = 'walk_in_outdoor_' + rec['walk_in_outdoor']['result']
            elif (
                action == 'train-mage'
                and 0.4335 <= cur['pos_x'] <= 0.4355
                and 0.6595 <= cur['pos_y'] <= 0.6620
            ):
                rec['walk_in'] = walk_fn(
                    runtime,
                    ((0.4349, 0.6608), (0.4348, 0.6635), *GOLDSHIRE_INN_LANDING_TO_TRAINER),
                    cast_armor=False,
                    arrival_radius=0.00042,
                    max_step_s=0.42,
                    detour_strafe=False,
                    trim_start=False,
                    nav3d=goldshire_nav3d,
                    timeout=walk_timeout,
                    in_bounds=bounds_fn,
                )
                walk_in_ok = rec['walk_in']['result'] == 'completed'
                if not walk_in_ok:
                    rec['result'] = 'walk_in_' + rec['walk_in']['result']
            else:
                out_pts = outdoor_in_pts
                trim_out = True
                if action == 'repair-audit' and 0.4125 <= cur['pos_x'] <= 0.4178 and 0.6595 <= cur['pos_y'] <= 0.6635:
                    out_pts = (
                        (cur['pos_x'], 0.6635),
                        (0.4126, 0.6617),
                        (0.4116, 0.6603),
                        (0.4108, 0.6578),
                        (0.4101, 0.6571),
                    )
                    trim_out = False
                elif action == 'train-mage' and 0.4305 <= cur['pos_x'] <= 0.4325 and 0.6575 <= cur['pos_y'] <= 0.6605:
                    out_pts = ((0.4323, 0.6592), (0.4323, 0.6606))
                    trim_out = False
                rec['walk_in_outdoor'] = walk_fn(
                    runtime,
                    out_pts,
                    cast_armor=False,
                    arrival_radius=0.00050,
                    max_step_s=0.55,
                    detour_strafe=False,
                    trim_start=trim_out,
                    nav3d=goldshire_nav3d,
                    timeout=walk_timeout,
                    in_bounds=bounds_fn,
                )
                if rec['walk_in_outdoor']['result'] != 'completed':
                    walk_in_ok = False
                    rec['result'] = 'walk_in_outdoor_' + rec['walk_in_outdoor']['result']
                else:
                    rec['walk_in'] = walk_fn(
                        runtime,
                        indoor_in_pts,
                        cast_armor=False,
                        arrival_radius=0.00042,
                        max_step_s=0.42,
                        detour_strafe=False,
                        trim_start=False,
                        nav3d=goldshire_nav3d,
                        timeout=walk_timeout,
                        in_bounds=bounds_fn,
                    )
                    walk_in_ok = rec['walk_in']['result'] == 'completed'
                    if not walk_in_ok:
                        rec['result'] = 'walk_in_' + rec['walk_in']['result']
            subchecks.append(
                SubcheckReceipt(
                    name='walk_in',
                    ok=walk_in_ok,
                    required=True,
                    reason='completed' if walk_in_ok else rec['result'],
                )
            )

        if not walk_in_ok:
            _maybe_capture(runtime, 'town_walk_in_stopped.png')
            receipt = ActionReceipt.build(
                'train_mage' if action == 'train-mage' else 'repair_audit',
                subchecks,
                terminal_state=TerminalState.BLOCKED,
                reason=str(rec['result']),
                details={'trainer_key': 'zaldimar', 'hub': 'goldshire'},
            )
            rec['ok'] = False
            rec['receipt'] = receipt.to_dict()
            return rec

        if action == 'repair-audit':
            rec['service'] = repair_fn(runtime)
            service_ok = rec['service']['result'] == 'repaired_and_audited'
        else:
            rec['service'] = train_fn(runtime, max_trains=max_trains)
            service_ok = rec['service']['result'] in ('trained', 'no_purchase_delta', 'no_available_spells')
        subchecks.append(
            SubcheckReceipt(
                name='train_mage' if action == 'train-mage' else 'repair_audit',
                ok=service_ok,
                required=True,
                reason=str(rec['service'].get('result') or ''),
            )
        )

        if not skip_walk_out:
            rec['walk_out'] = walk_fn(
                runtime,
                walk_out_pts,
                cast_armor=False,
                arrival_radius=0.00042,
                max_step_s=0.42,
                detour_strafe=False,
                trim_start=False,
                nav3d=goldshire_nav3d,
                timeout=walk_timeout,
                in_bounds=bounds_fn,
            )
        walk_out_ok = skip_walk_out or (rec['walk_out'] and rec['walk_out']['result'] == 'completed')
        if not skip_walk_out:
            subchecks.append(
                SubcheckReceipt(
                    name='walk_out',
                    ok=bool(walk_out_ok),
                    required=True,
                    reason='completed' if walk_out_ok else ('walk_out_' + str((rec['walk_out'] or {}).get('result'))),
                )
            )

        rec['result'] = (
            'completed'
            if (service_ok and walk_out_ok)
            else (rec['service']['result'] if not service_ok else ('walk_out_' + rec['walk_out']['result']))
        )
        _maybe_capture(runtime, 'town_final.png')
        receipt = ActionReceipt.build(
            'train_mage' if action == 'train-mage' else 'repair_audit',
            subchecks,
            terminal_state=TerminalState.TASK_COMPLETED if rec['result'] == 'completed' else TerminalState.BLOCKED,
            reason=str(rec['result']),
            details={'trainer_key': 'zaldimar', 'hub': 'goldshire'},
        )
        rec['ok'] = receipt.ok and rec['result'] == 'completed'
        rec['receipt'] = receipt.to_dict()
        return rec

    # --- Branch D: Any other registered TrainerSpec (e.g. stormwind / elsharin) ---
    alias_to_trainer = {'stormwind': 'elsharin'}
    resolved_key = alias_to_trainer.get(norm_key, norm_key)
    if resolved_key not in TRAINER_PROFILES:
        receipt = ActionReceipt.build(
            'train_mage',
            [SubcheckReceipt('resolve_trainer', False, required=True, reason=f'unknown_trainer:{trainer_key}')],
            terminal_state=TerminalState.BLOCKED,
            reason=f'unknown_trainer:{trainer_key}',
        )
        return dict(ok=False, result=f'unknown_trainer:{trainer_key}', receipt=receipt.to_dict())

    tspec = get_trainer_profile(resolved_key)
    svc = train_fn(
        runtime,
        npc_name=tspec.npc_name,
        face_heading=tspec.face_heading,
        patrolling=tspec.patrolling,
        max_trains=max_trains,
    )
    svc_ok = isinstance(svc, Mapping) and svc.get('result') in ('trained', 'no_available_spells', 'no_purchase_delta')
    subchecks.append(
        SubcheckReceipt(
            name='train_mage',
            ok=svc_ok,
            required=True,
            reason=str((svc or {}).get('result') if isinstance(svc, Mapping) else svc),
        )
    )
    receipt = ActionReceipt.build(
        'train_mage',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED if svc_ok else TerminalState.BLOCKED,
        reason=str((svc or {}).get('result') if isinstance(svc, Mapping) else svc),
        details={'trainer_key': tspec.key, 'npc_name': tspec.npc_name},
    )
    return dict(
        ok=receipt.ok and svc_ok,
        result=str((svc or {}).get('result') if isinstance(svc, Mapping) else svc),
        trainer_key=tspec.key,
        npc_name=tspec.npc_name,
        service=svc,
        receipt=receipt.to_dict(),
    )


# ---------------------------------------------------------------------------
# Executor 3: Zero-Chat Mailbox Loot & Auto-Equip
# ---------------------------------------------------------------------------

def exec_mail_equip(
    runtime: Any,
    *,
    mailbox_key: str = 'goldshire',
    level: int | None = None,
    subject_filter: str | None = None,
    dry_run_audit: bool = False,
    walk_to_mailbox: bool = True,
    walk_timeout: float = 90.0,
    budget_s: float = 75.0,
    # Injectable hooks for offline tests & CLI monkeypatch backward compatibility
    get_mailbox_profile_fn: Callable | None = None,
    walk_to_mailbox_fn: Callable | None = None,
    run_mailbox_equip_fn: Callable | None = None,
    walk_route_guarded_fn: Callable | None = None,
    build_town_nav3d_fn: Callable | None = None,
) -> dict[str, Any]:
    """Execute zero-chat milestone mailbox loot + auto-equip on an already-open `runtime`."""
    mb_lookup = get_mailbox_profile_fn or get_mailbox_profile
    run_mb_fn = run_mailbox_equip_fn or run_mailbox_equip_zero_chat

    try:
        spec = mb_lookup(mailbox_key)
    except KeyError as exc:
        reason = f'unknown_mailbox:{mailbox_key}'
        receipt = ActionReceipt.build(
            'mail_equip',
            [SubcheckReceipt('resolve_mailbox', False, required=True, reason=reason)],
            terminal_state=TerminalState.BLOCKED,
            reason=reason,
            details={'error': str(exc)},
        )
        return dict(ok=False, result=reason, mailbox=mailbox_key, receipt=receipt.to_dict())

    rec: dict[str, Any] = dict(
        ok=False,
        result='init',
        mailbox=spec.key,
        level=level,
        subject_filter=subject_filter,
        dry_run_audit=bool(dry_run_audit),
        walk_to_mailbox=None,
        looted_items=[],
        equipped_items=[],
        skipped_items=[],
        before_max_hp=None,
        after_max_hp=None,
        last_mail_level_saved=False,
    )
    subchecks: list[SubcheckReceipt] = []

    walk_ok = True
    if walk_to_mailbox:
        if walk_to_mailbox_fn is not None:
            walk_rec = walk_to_mailbox_fn(runtime, spec, walk_timeout=float(walk_timeout))
        else:
            walk_rec = walk_to_mailbox_if_needed(
                runtime,
                spec,
                walk_timeout=float(walk_timeout),
                walk_route_guarded_fn=walk_route_guarded_fn,
                build_town_nav3d_fn=build_town_nav3d_fn,
            )
        rec['walk_to_mailbox'] = walk_rec
        walk_ok = bool(walk_rec.get('ok'))
        subchecks.append(
            SubcheckReceipt(
                name='walk_to_mailbox',
                ok=walk_ok,
                required=True,
                reason=str(walk_rec.get('result') or ('ok' if walk_ok else 'walk_to_mailbox_failed')),
            )
        )
        if not walk_ok:
            rec['result'] = str(walk_rec.get('result', 'walk_to_mailbox_failed'))

    if walk_ok:
        me_res = run_mb_fn(
            runtime,
            spec=spec,
            level=level,
            subject_filter=subject_filter,
            dry_run_audit=bool(dry_run_audit),
            budget_s=float(budget_s),
        )
        if isinstance(me_res, Mapping):
            rec.update(me_res)
            rec['result'] = str(me_res.get('reason', 'mail_equip_done'))
            me_ok = bool(me_res.get('ok', False))
        else:
            me_ok = bool(me_res)
            rec['ok'] = me_ok
            rec['result'] = 'mail_equip_done' if me_ok else 'mail_equip_failed'

        nested_subchecks = _convert_nested_subchecks(
            me_res.get('receipt') if isinstance(me_res, Mapping) and isinstance(me_res.get('receipt'), Mapping) else None
        )
        if nested_subchecks:
            subchecks.extend(nested_subchecks)
        else:
            subchecks.append(
                SubcheckReceipt(
                    name='mailbox_loot_equip',
                    ok=me_ok,
                    required=True,
                    reason=rec['result'],
                )
            )
        _maybe_capture(runtime, 'mail_equip_final.png')

    receipt = ActionReceipt.build(
        'mail_equip',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED if (walk_ok and bool(rec.get('ok'))) else TerminalState.BLOCKED,
        reason=str(rec.get('result') or ''),
        details={'mailbox_key': spec.key, 'level': level},
    )
    rec['ok'] = receipt.ok and bool(rec.get('ok'))
    rec['receipt'] = receipt.to_dict()
    return rec


# ---------------------------------------------------------------------------
# Executor 4: Bind Hearthstone at Innkeeper
# ---------------------------------------------------------------------------

def exec_bind_hearthstone(
    runtime: Any,
    *,
    innkeeper_key: str = 'goldshire',
    npc_name: str | None = None,
    face_heading: float | None = None,
    skip_walk_in: bool = False,
    skip_walk_out: bool = False,
    keep_open: bool = False,
    audit_bind_location: bool = False,
    walk_timeout: float = 120.0,
    # Injectable hooks for offline tests & CLI monkeypatch backward compatibility
    get_innkeeper_profile_fn: Callable | None = None,
    walk_route_guarded_fn: Callable | None = None,
    build_town_nav3d_fn: Callable | None = None,
    bind_hearthstone_fn: Callable | None = None,
) -> dict[str, Any]:
    """Bind Hearthstone at a registered innkeeper profile on an already-open `runtime`."""
    inn_lookup = get_innkeeper_profile_fn or get_innkeeper_profile
    walk_fn = walk_route_guarded_fn or walk_route_guarded
    nav_fn = build_town_nav3d_fn or build_town_nav3d
    bind_fn = bind_hearthstone_fn or bind_hearthstone_at_innkeeper

    try:
        profile = inn_lookup(innkeeper_key)
    except KeyError as exc:
        reason = f'unknown_innkeeper:{innkeeper_key}'
        receipt = ActionReceipt.build(
            'bind_hearthstone',
            [SubcheckReceipt('resolve_innkeeper', False, required=True, reason=reason)],
            terminal_state=TerminalState.BLOCKED,
            reason=reason,
            details={'error': str(exc)},
        )
        return dict(ok=False, inn=innkeeper_key, result=reason, receipt=receipt.to_dict())

    zone_mode = profile.zone or 'elwynn'
    bounds_fn, _heading_fn, xy_ratio = resolve_zone_escape_context(
        zone_mode,
        escape_xy=profile.escape_target_xy or None,
        zone_hash=getattr(profile, 'zone_hash', None),
    )

    rec: dict[str, Any] = dict(
        inn=profile.key,
        inn_name=profile.inn_name,
        npc_name=npc_name or profile.npc_name,
        result='init',
        walk_in_outdoor=None,
        walk_in=None,
        service=None,
        walk_out=None,
    )
    subchecks: list[SubcheckReceipt] = []
    walk_in_ok = True
    bind_nav3d = nav_fn(
        zone_hash=getattr(profile, 'zone_hash', None),
        zone=zone_mode,
    )

    if not skip_walk_in and (profile.outdoor_approach or profile.indoor_approach):
        cur = _read_runtime_state(runtime)
        already_inside_inn = (
            (
                profile.key == 'goldshire'
                and 0.4325 <= cur['pos_x'] <= 0.4390
                and 0.6580 <= cur['pos_y'] <= 0.6625
            )
            or (
                profile.key == 'menethil'
                and 0.1045 <= cur['pos_x'] <= 0.1095
                and 0.5990 <= cur['pos_y'] <= 0.6140
            )
            or (
                profile.key == 'theramore'
                and 0.6590 <= cur['pos_x'] <= 0.6675
                and 0.4500 <= cur['pos_y'] <= 0.4570
            )
        )
        if profile.outdoor_approach and not already_inside_inn:
            rec['walk_in_outdoor'] = walk_fn(
                runtime,
                profile.outdoor_approach,
                cast_armor=False,
                arrival_radius=0.0010 if zone_mode == 'dustwallow' else 0.00050,
                max_step_s=0.55,
                detour_strafe=(zone_mode == 'dustwallow'),
                trim_start=True,
                nav3d=bind_nav3d,
                timeout=walk_timeout,
                in_bounds=bounds_fn,
                **(dict(xy_ratio=xy_ratio) if xy_ratio else {}),
            )
            if rec['walk_in_outdoor']['result'] != 'completed':
                walk_in_ok = False
                rec['result'] = 'walk_in_outdoor_' + rec['walk_in_outdoor']['result']
        if walk_in_ok and profile.indoor_approach:
            rec['walk_in'] = walk_fn(
                runtime,
                profile.indoor_approach,
                cast_armor=False,
                arrival_radius=0.00060 if zone_mode == 'dustwallow' else 0.00042,
                max_step_s=0.42,
                detour_strafe=False,
                trim_start=already_inside_inn,
                nav3d=bind_nav3d,
                timeout=walk_timeout,
                in_bounds=bounds_fn,
                **(dict(xy_ratio=xy_ratio) if xy_ratio else {}),
            )
            walk_in_ok = rec['walk_in']['result'] == 'completed'
            if not walk_in_ok:
                rec['result'] = 'walk_in_' + rec['walk_in']['result']
        subchecks.append(
            SubcheckReceipt(
                name='walk_in',
                ok=walk_in_ok,
                required=True,
                reason='completed' if walk_in_ok else rec['result'],
            )
        )

    if not walk_in_ok:
        _maybe_capture(runtime, 'bind_walk_in_stopped.png')
        receipt = ActionReceipt.build(
            'bind_hearthstone',
            subchecks,
            terminal_state=TerminalState.BLOCKED,
            reason=str(rec['result']),
            details={'innkeeper_key': profile.key, 'npc_name': rec['npc_name']},
        )
        rec['ok'] = False
        rec['receipt'] = receipt.to_dict()
        return rec

    eff_face_heading = face_heading
    if eff_face_heading is None and profile.key == 'theramore':
        st_bind = _read_runtime_state(runtime)
        if st_bind.get('zone_hash') == HASH_ZONE_DUSTWALLOW:
            eff_face_heading = heading_to(xy(st_bind), THERAMORE_JANENE_NPC_XY, xy_ratio=DUSTWALLOW_XY_RATIO)
    rec['service'] = bind_fn(
        runtime,
        spec=profile,
        npc_name=npc_name or None,
        face_heading=eff_face_heading,
        close_after=not keep_open,
        audit_bind_location=audit_bind_location,
    )
    service_ok = rec['service']['result'] == 'bound'
    subchecks.append(
        SubcheckReceipt(
            name='bind_hearthstone',
            ok=service_ok,
            required=True,
            reason=str(rec['service'].get('result') or ''),
        )
    )

    if not skip_walk_out and profile.walk_out:
        rec['walk_out'] = walk_fn(
            runtime,
            profile.walk_out,
            cast_armor=False,
            arrival_radius=0.00065 if zone_mode == 'dustwallow' else 0.00042,
            max_step_s=0.42,
            detour_strafe=False,
            trim_start=False,
            nav3d=bind_nav3d,
            timeout=walk_timeout,
            in_bounds=bounds_fn,
            **(dict(xy_ratio=xy_ratio) if xy_ratio else {}),
        )
    walk_out_ok = (
        skip_walk_out
        or not profile.walk_out
        or (rec['walk_out'] and rec['walk_out']['result'] == 'completed')
    )
    if not skip_walk_out and profile.walk_out:
        subchecks.append(
            SubcheckReceipt(
                name='walk_out',
                ok=bool(walk_out_ok),
                required=False,
                reason='completed' if walk_out_ok else ('walk_out_' + str((rec['walk_out'] or {}).get('result'))),
            )
        )

    rec['result'] = (
        'completed'
        if (service_ok and walk_out_ok)
        else (rec['service']['result'] if not service_ok else ('walk_out_' + rec['walk_out']['result']))
    )
    _maybe_capture(runtime, 'bind_hearthstone_final.png')
    receipt = ActionReceipt.build(
        'bind_hearthstone',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED if service_ok else TerminalState.BLOCKED,
        reason=str(rec['result']),
        details={'innkeeper_key': profile.key, 'inn_name': profile.inn_name, 'npc_name': rec['npc_name']},
    )
    rec['ok'] = receipt.ok and service_ok
    rec['receipt'] = receipt.to_dict()
    return rec


# ---------------------------------------------------------------------------
# Executor 5: Unlock Flight Master (HR-026)
# ---------------------------------------------------------------------------

def exec_unlock_flight(
    runtime: Any,
    *,
    flight_master_key: str = 'menethil',
    npc_name: str | None = None,
    face_heading: float | None = None,
    skip_walk_in: bool = False,
    skip_walk_out: bool = False,
    keep_open: bool = False,
    audit_taxi: bool = False,
    walk_timeout: float = 120.0,
    # Injectable hooks for offline tests & CLI monkeypatch backward compatibility
    get_flight_master_profile_fn: Callable | None = None,
    walk_route_guarded_fn: Callable | None = None,
    build_town_nav3d_fn: Callable | None = None,
    unlock_flight_master_fn: Callable | None = None,
) -> dict[str, Any]:
    """Unlock a registered Flight Master taxi node on an already-open `runtime`."""
    fm_lookup = get_flight_master_profile_fn or resolve_flight_master_profile
    walk_fn = walk_route_guarded_fn or walk_route_guarded
    nav_fn = build_town_nav3d_fn or build_town_nav3d
    unlock_fn = unlock_flight_master_fn or unlock_flight_master

    try:
        profile = fm_lookup(flight_master_key)
    except KeyError as exc:
        reason = f'unknown_flight_master:{flight_master_key}'
        receipt = ActionReceipt.build(
            'unlock_flight',
            [SubcheckReceipt('resolve_flight_master', False, required=True, reason=reason)],
            terminal_state=TerminalState.BLOCKED,
            reason=reason,
            details={'error': str(exc)},
        )
        return dict(ok=False, node=flight_master_key, result=reason, receipt=receipt.to_dict())

    zone_mode = profile.zone or 'wetlands'
    escape_xy = profile.escape_target_xy or profile.stand_xy or profile.npc_xy or (0.1010, 0.5962)
    bounds_fn, _heading_fn, xy_ratio = resolve_zone_escape_context(
        zone_mode,
        escape_xy=escape_xy,
        zone_hash=getattr(profile, 'zone_hash', None),
    )

    rec: dict[str, Any] = dict(
        node=profile.key,
        node_name=profile.node_name,
        taxi_node_id=profile.taxi_node_id,
        npc_name=npc_name or profile.npc_name,
        result='init',
        walk_in=None,
        service=None,
        walk_out=None,
    )
    subchecks: list[SubcheckReceipt] = []
    walk_in_ok = True
    fm_nav3d = nav_fn(
        zone_hash=getattr(profile, 'zone_hash', None),
        zone=zone_mode,
    )
    walk_in_route = profile.approach_route
    if not walk_in_route and (profile.stand_xy or profile.npc_xy):
        walk_in_route = (profile.stand_xy or profile.npc_xy,)

    if not skip_walk_in and walk_in_route:
        rec['walk_in'] = walk_fn(
            runtime,
            walk_in_route,
            cast_armor=False,
            arrival_radius=0.00080 if zone_mode in ('duskwood', 'stranglethorn') else 0.00050,
            max_step_s=0.55,
            detour_strafe=(zone_mode == 'stranglethorn'),
            trim_start=True,
            nav3d=fm_nav3d,
            timeout=walk_timeout,
            in_bounds=bounds_fn,
            **(dict(xy_ratio=xy_ratio) if xy_ratio else {}),
        )
        walk_in_ok = rec['walk_in']['result'] == 'completed'
        if not walk_in_ok:
            rec['result'] = 'walk_in_' + rec['walk_in']['result']
        subchecks.append(
            SubcheckReceipt(
                name='walk_in',
                ok=walk_in_ok,
                required=True,
                reason='completed' if walk_in_ok else rec['result'],
            )
        )

    if not walk_in_ok:
        _maybe_capture(runtime, 'flight_master_walk_in_stopped.png')
        receipt = ActionReceipt.build(
            'unlock_flight',
            subchecks,
            terminal_state=TerminalState.BLOCKED,
            reason=str(rec['result']),
            details={'flight_master_key': profile.key, 'taxi_node_id': profile.taxi_node_id},
        )
        rec['ok'] = False
        rec['receipt'] = receipt.to_dict()
        return rec

    rec['service'] = unlock_fn(
        runtime,
        spec=profile,
        npc_name=npc_name or None,
        face_heading=face_heading,
        close_after=not keep_open,
        audit_taxi=bool(audit_taxi),
    )
    service_ok = (
        rec['service']['result'] == 'unlocked'
        and bool(rec['service'].get('taxi_frame_verified', True))
    )
    subchecks.append(
        SubcheckReceipt(
            name='unlock_flight',
            ok=service_ok,
            required=True,
            reason=str(rec['service'].get('result') or ''),
            detail={'taxi_node_id': int(profile.taxi_node_id)},
        )
    )

    if not skip_walk_out and profile.walk_out:
        rec['walk_out'] = walk_fn(
            runtime,
            profile.walk_out,
            cast_armor=False,
            arrival_radius=0.00050,
            max_step_s=0.55,
            detour_strafe=False,
            trim_start=False,
            nav3d=fm_nav3d,
            timeout=walk_timeout,
            in_bounds=bounds_fn,
            **(dict(xy_ratio=xy_ratio) if xy_ratio else {}),
        )
    walk_out_ok = (
        skip_walk_out
        or not profile.walk_out
        or (rec['walk_out'] and rec['walk_out']['result'] == 'completed')
    )
    if not skip_walk_out and profile.walk_out:
        subchecks.append(
            SubcheckReceipt(
                name='walk_out',
                ok=bool(walk_out_ok),
                required=False,
                reason='completed' if walk_out_ok else ('walk_out_' + str((rec['walk_out'] or {}).get('result'))),
            )
        )

    rec['result'] = (
        'completed'
        if (service_ok and walk_out_ok)
        else (rec['service']['result'] if not service_ok else ('walk_out_' + rec['walk_out']['result']))
    )
    _maybe_capture(runtime, 'unlock_flight_master_final.png')
    receipt = ActionReceipt.build(
        'unlock_flight',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED if service_ok else TerminalState.BLOCKED,
        reason=str(rec['result']),
        details={
            'flight_master_key': profile.key,
            'node_name': profile.node_name,
            'taxi_node_id': int(profile.taxi_node_id),
        },
    )
    rec['ok'] = receipt.ok and service_ok
    rec['receipt'] = receipt.to_dict()
    return rec


# ---------------------------------------------------------------------------
# Executor 6: Zero-Chat Consumables Sync (HR-010 / Protocol v22) & Mana Gem
# ---------------------------------------------------------------------------

def exec_sync_consumables(
    runtime: Any,
    *,
    water_slot: int = DEFAULT_WATER_SLOT,
    food_slot: int = DEFAULT_FOOD_SLOT,
    audit_fn: Callable[[], dict[str, Any]] | None = None,
    conjure_fn: Callable[[str, int, int], dict[str, Any]] | None = None,
    place_fn: Callable[[int, int], dict[str, Any]] | None = None,
    max_reads: int = 80,
) -> dict[str, Any]:
    """Execute zero-chat HR-010 conjured water/food slot sync on an already-open `runtime`."""
    state = _read_runtime_state(runtime)
    if state.get('dead') or state.get('combat') or state.get('speed'):
        receipt = ActionReceipt.build(
            'sync_consumables',
            [SubcheckReceipt('safe_ooc_state', False, required=True, reason='unsafe_state')],
            terminal_state=TerminalState.RECOVERY_REQUIRED if (state.get('dead') or state.get('combat')) else TerminalState.BLOCKED,
            reason='unsafe_state',
        )
        return dict(ok=False, result='unsafe_state', actions=(), receipt=receipt.to_dict())

    if audit_fn is not None and place_fn is not None:
        raw = sync_conjured_consumables(
            state,
            audit_fn=audit_fn,
            conjure_fn=conjure_fn,
            place_fn=place_fn,
            water_slot=water_slot,
            food_slot=food_slot,
        )
        ok_sync = bool(raw.get('ok', False))
        receipt = ActionReceipt.build(
            'sync_consumables',
            [
                SubcheckReceipt(
                    name='sync_consumables',
                    ok=ok_sync,
                    required=True,
                    reason=str(raw.get('result') or ''),
                )
            ],
            terminal_state=TerminalState.TASK_COMPLETED if ok_sync else TerminalState.BLOCKED,
            reason=str(raw.get('result') or ''),
        )
        out = dict(raw)
        out['ok'] = receipt.ok and ok_sync
        out['receipt'] = receipt.to_dict()
        return out

    # Default zero-chat Protocol v22 readback audit (HR-004: ZERO /run chat commands).
    eff_audit_fn = audit_fn or (
        lambda: build_v22_consumable_audit(
            runtime.read,
            water_slot=water_slot,
            food_slot=food_slot,
            max_reads=max_reads,
        )
    )
    audit = eff_audit_fn()
    if audit_fn is None and not audit.get('v22_telemetry', False):
        receipt = ActionReceipt.build(
            'sync_consumables',
            [
                SubcheckReceipt(
                    name='v22_telemetry',
                    ok=False,
                    required=False,
                    reason='v22_telemetry_unavailable',
                )
            ],
            terminal_state=TerminalState.SAFE_OWNED,
            reason='v22_telemetry_unavailable',
        )
        return dict(
            ok=receipt.ok,
            result='v22_telemetry_unavailable',
            actions=(),
            before=audit,
            receipt=receipt.to_dict(),
        )

    plan = plan_consumable_slot_sync(audit, water_slot=water_slot, food_slot=food_slot)
    if not plan.get('ok'):
        reason = str(plan.get('reason') or 'plan_failed')
        receipt = ActionReceipt.build(
            'sync_consumables',
            [SubcheckReceipt('plan_consumable_sync', False, required=True, reason=reason)],
            terminal_state=TerminalState.BLOCKED,
            reason=reason,
        )
        return dict(ok=False, result=reason, plan=plan, before=audit, receipt=receipt.to_dict())

    if not plan.get('actions'):
        receipt = ActionReceipt.build(
            'sync_consumables',
            [SubcheckReceipt('sync_consumables', True, required=True, reason='already_synced')],
            terminal_state=TerminalState.TASK_COMPLETED,
            reason='already_synced',
        )
        return dict(
            ok=True,
            result='already_synced',
            actions=(),
            before=audit,
            after=audit,
            receipt=receipt.to_dict(),
        )

    if place_fn is None:
        receipt = ActionReceipt.build(
            'sync_consumables',
            [
                SubcheckReceipt(
                    name='consumable_slot_place',
                    ok=False,
                    required=False,
                    reason='place_fn_not_wired',
                    detail={'pending_actions': len(plan['actions'])},
                )
            ],
            terminal_state=TerminalState.SAFE_OWNED,
            reason='place_fn_not_wired',
        )
        return dict(
            ok=receipt.ok,
            result='place_fn_not_wired',
            actions=plan['actions'],
            before=audit,
            receipt=receipt.to_dict(),
        )

    raw = sync_conjured_consumables(
        state,
        audit_fn=eff_audit_fn,
        conjure_fn=conjure_fn,
        place_fn=place_fn,
        water_slot=water_slot,
        food_slot=food_slot,
    )
    ok_sync = bool(raw.get('ok', False))
    receipt = ActionReceipt.build(
        'sync_consumables',
        [
            SubcheckReceipt(
                name='sync_consumables',
                ok=ok_sync,
                required=True,
                reason=str(raw.get('result') or ''),
            )
        ],
        terminal_state=TerminalState.TASK_COMPLETED if ok_sync else TerminalState.BLOCKED,
        reason=str(raw.get('result') or ''),
    )
    out = dict(raw)
    out['ok'] = receipt.ok and ok_sync
    out['receipt'] = receipt.to_dict()
    return out


def exec_sync_mana_gem(
    runtime: Any,
    *,
    scanner: Any = None,
    action_bar: Any = None,
    allow_chat_fallback: bool = False,
    sync_mana_gem_fn: Callable | None = None,
) -> dict[str, Any]:
    """Execute mana gem sync on an already-open `runtime` with HR-004 zero-chat guard."""
    state = _read_runtime_state(runtime)
    if state.get('dead') or state.get('combat') or state.get('speed'):
        receipt = ActionReceipt.build(
            'sync_mana_gem',
            [SubcheckReceipt('safe_ooc_state', False, required=True, reason='unsafe_state')],
            terminal_state=TerminalState.RECOVERY_REQUIRED if (state.get('dead') or state.get('combat')) else TerminalState.BLOCKED,
            reason='unsafe_state',
        )
        return dict(ok=False, result='unsafe_state', receipt=receipt.to_dict())

    if scanner is None and not state.get('consumable_sync_telemetry') and not allow_chat_fallback:
        receipt = ActionReceipt.build(
            'sync_mana_gem',
            [
                SubcheckReceipt(
                    name='v22_telemetry',
                    ok=False,
                    required=False,
                    reason='v22_telemetry_unavailable',
                )
            ],
            terminal_state=TerminalState.SAFE_OWNED,
            reason='v22_telemetry_unavailable',
        )
        return dict(ok=receipt.ok, result='v22_telemetry_unavailable', receipt=receipt.to_dict())

    fn = sync_mana_gem_fn or sync_mana_gem
    raw = fn(runtime, scanner=scanner, action_bar=action_bar)
    ok_gem = bool(isinstance(raw, Mapping) and raw.get('ok', False))
    result_str = str(raw.get('result') if isinstance(raw, Mapping) else raw)
    receipt = ActionReceipt.build(
        'sync_mana_gem',
        [SubcheckReceipt('sync_mana_gem', ok_gem, required=False, reason=result_str)],
        terminal_state=TerminalState.TASK_COMPLETED if ok_gem else TerminalState.SAFE_OWNED,
        reason=result_str,
    )
    out = dict(raw) if isinstance(raw, Mapping) else {'result': result_str}
    out['ok'] = receipt.ok
    out['receipt'] = receipt.to_dict()
    return out


# ---------------------------------------------------------------------------
# Executor 7: Non-Blocking Optional Lv20 / Lv40 Riding Subcheck (required=False)
# ---------------------------------------------------------------------------

def exec_optional_riding(
    runtime: Any,
    *,
    level: int,
    money_copper: int,
    riding_skill_level: int = 0,
    trainer_fn: Callable[..., dict[str, Any] | bool] | None = None,
    mount_vendor_fn: Callable[..., dict[str, Any] | bool] | None = None,
) -> dict[str, Any]:
    """Non-blocking optional Lv20/Lv40 riding check (`required=False`, ZERO chat `/run`).

    Thresholds (aligned with `campaign_stages_v1.json`):
      - Lv20 Apprentice Riding (skill 75): `50_000` copper (5g)
      - Lv40 Journeyman Riding (skill 150): `600_000` copper (60g)

    Rules:
      - Below Lv20, already learned, or `money_copper < threshold`:
        immediately returns `ActionReceipt(status='ok')` with
        `SubcheckReceipt(name='optional_riding', required=False, ok=True, ...)`
        and ZERO side effects on `runtime`.
      - Eligible (`money_copper >= threshold` and not yet learned):
        if live `trainer_fn` is not yet wired, returns clean `degraded`
        (`not_yet_live_verified`, `ok=True`) without blocking leveling or violating HR-004.
    """
    lvl = int(level or 0)
    money = int(money_copper or 0)
    skill = int(riding_skill_level or 0)

    applicable = [m for m in _RIDING_MILESTONES if lvl >= m[0]]
    if not applicable:
        sc = SubcheckReceipt(
            name='optional_riding',
            ok=True,
            required=False,
            reason='below_riding_level',
            detail={'status': 'below_riding_level', 'level': lvl, 'riding_skill_level': skill},
        )
        receipt = ActionReceipt.build(
            'optional_riding',
            [sc],
            terminal_state=TerminalState.TASK_COMPLETED,
            reason='below_riding_level',
        )
        return dict(
            ok=True,
            result='below_riding_level',
            skipped=True,
            level=lvl,
            money_copper=money,
            riding_skill_level=skill,
            receipt=receipt.to_dict(),
        )

    milestone_level, target_skill, target_skill_level, min_copper = applicable[-1]

    if skill >= target_skill_level:
        sc = SubcheckReceipt(
            name='optional_riding',
            ok=True,
            required=False,
            reason='already_learned',
            detail={
                'status': 'already_learned',
                'level': lvl,
                'milestone_level': milestone_level,
                'target_skill': target_skill,
                'riding_skill_level': skill,
            },
        )
        receipt = ActionReceipt.build(
            'optional_riding',
            [sc],
            terminal_state=TerminalState.TASK_COMPLETED,
            reason='already_learned',
        )
        return dict(
            ok=True,
            result='already_learned',
            skipped=True,
            level=lvl,
            money_copper=money,
            riding_skill_level=skill,
            target_skill=target_skill,
            min_copper=min_copper,
            receipt=receipt.to_dict(),
        )

    if money < min_copper:
        sc = SubcheckReceipt(
            name='optional_riding',
            ok=True,
            required=False,
            reason='skipped_insufficient_gold',
            detail={
                'status': 'skipped_insufficient_gold',
                'level': lvl,
                'milestone_level': milestone_level,
                'target_skill': target_skill,
                'money_copper': money,
                'min_copper': min_copper,
            },
        )
        receipt = ActionReceipt.build(
            'optional_riding',
            [sc],
            terminal_state=TerminalState.TASK_COMPLETED,
            reason='skipped_insufficient_gold',
        )
        return dict(
            ok=True,
            result='skipped_insufficient_gold',
            skipped=True,
            level=lvl,
            money_copper=money,
            riding_skill_level=skill,
            target_skill=target_skill,
            min_copper=min_copper,
            receipt=receipt.to_dict(),
        )

    if trainer_fn is None:
        sc = SubcheckReceipt(
            name='optional_riding',
            ok=False,
            required=False,
            reason='not_yet_live_verified',
            detail={
                'status': 'not_yet_live_verified',
                'level': lvl,
                'milestone_level': milestone_level,
                'target_skill': target_skill,
                'money_copper': money,
                'min_copper': min_copper,
            },
        )
        receipt = ActionReceipt.build(
            'optional_riding',
            [sc],
            terminal_state=TerminalState.SAFE_OWNED,
            reason='not_yet_live_verified',
        )
        return dict(
            ok=receipt.ok,
            result='not_yet_live_verified',
            skipped=False,
            level=lvl,
            money_copper=money,
            riding_skill_level=skill,
            target_skill=target_skill,
            min_copper=min_copper,
            receipt=receipt.to_dict(),
        )

    subchecks: list[SubcheckReceipt] = []
    train_res = trainer_fn(
        runtime,
        milestone_level=milestone_level,
        target_skill=target_skill,
        target_skill_level=target_skill_level,
    )
    train_ok = train_res is True or (isinstance(train_res, Mapping) and bool(train_res.get('ok', False)))
    train_reason = (
        str(train_res.get('reason') or train_res.get('result') or ('trained' if train_ok else 'trainer_failed'))
        if isinstance(train_res, Mapping)
        else ('trained' if train_ok else 'trainer_failed')
    )
    subchecks.append(
        SubcheckReceipt(
            name='optional_riding',
            ok=train_ok,
            required=False,
            reason=train_reason,
            detail={'target_skill': target_skill, 'milestone_level': milestone_level},
        )
    )

    mount_res = None
    if train_ok and mount_vendor_fn is not None:
        mount_res = mount_vendor_fn(
            runtime,
            milestone_level=milestone_level,
            target_skill=target_skill,
        )
        mount_ok = mount_res is True or (isinstance(mount_res, Mapping) and bool(mount_res.get('ok', False)))
        mount_reason = (
            str(mount_res.get('reason') or mount_res.get('result') or ('purchased' if mount_ok else 'mount_vendor_failed'))
            if isinstance(mount_res, Mapping)
            else ('purchased' if mount_ok else 'mount_vendor_failed')
        )
        subchecks.append(
            SubcheckReceipt(
                name='optional_mount_purchase',
                ok=mount_ok,
                required=False,
                reason=mount_reason,
                detail={'target_skill': target_skill},
            )
        )

    receipt = ActionReceipt.build(
        'optional_riding',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED if receipt_all_ok(subchecks) else TerminalState.SAFE_OWNED,
        reason='riding_trained' if train_ok else train_reason,
    )
    return dict(
        ok=receipt.ok,
        result='riding_trained' if train_ok else train_reason,
        skipped=False,
        level=lvl,
        money_copper=money,
        riding_skill_level=skill,
        target_skill=target_skill,
        min_copper=min_copper,
        trainer_result=train_res,
        mount_result=mount_res,
        receipt=receipt.to_dict(),
    )


def receipt_all_ok(subchecks: list[SubcheckReceipt]) -> bool:
    return all(sc.ok for sc in subchecks)


# ---------------------------------------------------------------------------
# Composable Town Visit Handler Factory for `town_service.run_town_visit`
# ---------------------------------------------------------------------------

def build_town_handlers(
    runtime: Any,
    *,
    hub_key: str,
    sell_profile: str | None = 'aggressive_leveling_full',
    open_containers: bool = True,
    max_open_containers: int = 32,
    auto_loot: bool = False,
    walk_to_vendor: bool = False,
    walk_to_mailbox: bool = True,
    skip_walk_in: bool = False,
    skip_walk_out: bool = False,
    max_trains: int = 12,
    budget_s: float = 300.0,
    walk_timeout: float = 120.0,
    riding_skill_level: int = 0,
    riding_trainer_fn: Callable | None = None,
    riding_mount_vendor_fn: Callable | None = None,
    consumable_audit_fn: Callable | None = None,
    consumable_conjure_fn: Callable | None = None,
    consumable_place_fn: Callable | None = None,
) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    """Build a step-handler map bound to ONE already-open `runtime` for `town_service.run_town_visit`.

    Every handler shares `runtime` and NEVER opens a new `ClientRuntime.live()` session.
    """
    hub = get_town_hub(hub_key)

    def _handle_unlock_flight(step: dict[str, Any]) -> dict[str, Any]:
        fm_key = str(step.get('flight_master_key') or hub.flight_master_key or hub.key)
        return exec_unlock_flight(
            runtime,
            flight_master_key=fm_key,
            npc_name=step.get('npc_name'),
            skip_walk_in=skip_walk_in,
            skip_walk_out=skip_walk_out,
            walk_timeout=walk_timeout,
        )

    def _handle_vendor_sell_repair(step: dict[str, Any]) -> dict[str, Any]:
        vkey = str(
            step.get('vendor_key')
            or (hub.vendor_keys[0] if hub.vendor_keys else hub.key)
        )
        return exec_vendor_sell_repair(
            runtime,
            merchant_key=vkey,
            npc_name=step.get('npc_name'),
            sell_profile=sell_profile,
            open_containers=open_containers,
            max_open_containers=max_open_containers,
            auto_loot=auto_loot,
            do_repair=bool(step.get('do_repair', True)),
            scanner_mode=str(step.get('scanner_mode') or 'builtin_addon'),
            walk_to_vendor=walk_to_vendor,
            budget_s=budget_s,
        )

    def _handle_bind_hearthstone(step: dict[str, Any]) -> dict[str, Any]:
        inn_key = str(step.get('inn_key') or hub.innkeeper_key or hub.key)
        return exec_bind_hearthstone(
            runtime,
            innkeeper_key=inn_key,
            skip_walk_in=skip_walk_in,
            skip_walk_out=skip_walk_out,
            walk_timeout=walk_timeout,
        )

    def _handle_train_mage(step: dict[str, Any]) -> dict[str, Any]:
        tkey = str(
            step.get('trainer_key')
            or (hub.trainer_keys[0] if hub.trainer_keys else hub.key)
        )
        return exec_train_mage(
            runtime,
            trainer_key=tkey,
            action='train-mage',
            max_trains=max_trains,
            skip_walk_in=skip_walk_in,
            skip_walk_out=skip_walk_out,
            walk_timeout=walk_timeout,
        )

    def _handle_mailbox_loot_equip(step: dict[str, Any]) -> dict[str, Any]:
        mb_key = str(step.get('mailbox_key') or hub.mailbox_key or hub.key)
        return exec_mail_equip(
            runtime,
            mailbox_key=mb_key,
            level=step.get('mail_milestone_level'),
            subject_filter=step.get('mail_subject_filter'),
            walk_to_mailbox=walk_to_mailbox,
            walk_timeout=walk_timeout,
            budget_s=min(float(budget_s), 75.0),
        )

    def _handle_sync_consumables(_step: dict[str, Any]) -> dict[str, Any]:
        return exec_sync_consumables(
            runtime,
            audit_fn=consumable_audit_fn,
            conjure_fn=consumable_conjure_fn,
            place_fn=consumable_place_fn,
        )

    def _handle_sync_mana_gem(_step: dict[str, Any]) -> dict[str, Any]:
        return exec_sync_mana_gem(runtime)

    def _handle_optional_riding(step: dict[str, Any]) -> dict[str, Any]:
        st = _read_runtime_state(runtime)
        lvl = step.get('level') if step.get('level') is not None else int(st.get('level', 0) or 0)
        money = step.get('money_copper') if step.get('money_copper') is not None else int(st.get('money', 0) or 0)
        skill = (
            step.get('riding_skill_level')
            if step.get('riding_skill_level') is not None
            else riding_skill_level
        )
        return exec_optional_riding(
            runtime,
            level=int(lvl),
            money_copper=int(money),
            riding_skill_level=int(skill),
            trainer_fn=riding_trainer_fn,
            mount_vendor_fn=riding_mount_vendor_fn,
        )

    return {
        'unlock_flight': _handle_unlock_flight,
        'vendor_sell_repair': _handle_vendor_sell_repair,
        'bind_hearthstone': _handle_bind_hearthstone,
        'train_mage': _handle_train_mage,
        'mailbox_loot_equip': _handle_mailbox_loot_equip,
        'sync_consumables': _handle_sync_consumables,
        'sync_mana_gem': _handle_sync_mana_gem,
        'optional_riding': _handle_optional_riding,
    }


__all__ = [
    'RIDING_LV20_MIN_COPPER',
    'RIDING_LV40_MIN_COPPER',
    'build_town_handlers',
    'exec_bind_hearthstone',
    'exec_mail_equip',
    'exec_optional_riding',
    'exec_sync_consumables',
    'exec_sync_mana_gem',
    'exec_train_mage',
    'exec_vendor_sell_repair',
    'is_inside_theramore_inn',
    'maybe_exit_theramore_inn',
    'plan_theramore_approach_to_baldruc',
    'plan_theramore_tower_entry',
    'resolve_zone_escape_context',
    'theramore_tower_step_params',
    'walk_to_mailbox_if_needed',
]
