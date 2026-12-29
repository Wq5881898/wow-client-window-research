"""Reusable 3D Cross-Continent Boat Transit Module (Menethil Harbor <-> Theramore Isle).

Loads server-verified `TaxiPathNode.dbc` (TaxiPath 292, "The Lady Mehley",
entry=176231) and 3D `.mmap`-validated pier approach routes from
`scripts/wowclient/routes/menethil_theramore_boat_v1.json`.

Design mirrors `wowclient.deeprun_tram`:
  1. Bidirectional plans: `menethil_to_theramore` (map 0 -> map 1) and
     `theramore_to_menethil` (map 1 -> map 0).
  2. Offline validation (`validate_boat_route_data`) checks both 3D pier paths
     against `validate_execution_path` (0 bad edges, 0 exclusions, <= 44 deg).
  3. Live execution (`run_boat_transit`) reuses `walk_route_guarded` for origin
     FM -> pier walk, bounded boarding + continent zone-transition wait
     (tolerating loading-screen telemetry gaps cleanly), and destination pier
     -> destination FM walk (placing Asf right beside Baldruc for HR-026).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any

from .constants import (
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_WETLANDS,
    WETLANDS_XY_RATIO,
    world_to_zone_norm,
    zone_xy_ratio,
)
from .navigation import heading_to, walk_to_waypoint, xy
from .nav3d import DEFAULT_EXCLUSIONS_PATH, Detour3DNavigator, validate_execution_path
from .recovery import walk_route_guarded


MENETHIL_THERAMORE_TRANSPORT_ENTRY: int = 176231
MENETHIL_THERAMORE_TAXI_PATH_ID: int = 292
VALID_BOAT_DIRECTIONS: tuple[str, ...] = (
    'menethil_to_theramore',
    'theramore_to_menethil',
)
_DEFAULT_BOAT_ROUTE_PATH = Path(__file__).resolve().parent / 'routes' / 'menethil_theramore_boat_v1.json'


@dataclass(frozen=True)
class BoatDockSpec:
    """Server-verified dock geometry and 3D pier approach for one harbor."""

    key: str
    display_name: str
    map_id: int
    zone: str
    zone_hash: int
    flight_master_key: str
    flight_master_world: tuple[float, float, float]
    boat_stop_world: tuple[float, float, float]
    pier_wait_world: tuple[float, float, float]
    board_step_world: tuple[float, float, float]
    fm_to_pier_world: tuple[tuple[float, float, float], ...]
    pier_to_fm_world: tuple[tuple[float, float, float], ...]


@dataclass(frozen=True)
class BoatRouteData:
    """Loaded cross-continent boat route specification."""

    name: str
    transport_entry: int
    transport_name: str
    taxi_path_id: int
    dock_dwell_s: int
    docks: dict[str, BoatDockSpec]


@dataclass(frozen=True)
class BoatTransitPlan:
    """Complete deterministic plan for one direction of a boat crossing."""

    direction: str
    transport_entry: int
    transport_name: str
    origin_dock: BoatDockSpec
    dest_dock: BoatDockSpec
    origin_fm_to_pier_world: tuple[tuple[float, float, float], ...]
    origin_fm_to_pier_norm: tuple[tuple[float, float], ...]
    origin_board_step_norm: tuple[float, float]
    dest_pier_to_fm_world: tuple[tuple[float, float, float], ...]
    dest_pier_to_fm_norm: tuple[tuple[float, float], ...]


def _pt3(raw) -> tuple[float, float, float]:
    return (float(raw[0]), float(raw[1]), float(raw[2]))


def load_boat_route_data(path: Path | str | None = None) -> BoatRouteData:
    """Load `menethil_theramore_boat_v1.json` into typed dataclasses."""
    src = Path(path) if path is not None else _DEFAULT_BOAT_ROUTE_PATH
    doc = json.loads(src.read_text(encoding='utf-8'))
    tr = doc['transport']
    docks: dict[str, BoatDockSpec] = {}
    for key, raw in doc['docks'].items():
        if 'fm_to_pier_world' in raw:
            fm_to_pier = tuple(_pt3(p) for p in raw['fm_to_pier_world'])
            pier_to_fm = tuple(reversed(fm_to_pier))
        else:
            pier_to_fm = tuple(_pt3(p) for p in raw['pier_to_fm_world'])
            fm_to_pier = tuple(reversed(pier_to_fm))
        docks[key] = BoatDockSpec(
            key=str(raw['key']),
            display_name=str(raw['display_name']),
            map_id=int(raw['map_id']),
            zone=str(raw['zone']),
            zone_hash=int(raw['zone_hash']),
            flight_master_key=str(raw['flight_master_key']),
            flight_master_world=_pt3(raw['flight_master_world']),
            boat_stop_world=_pt3(raw['boat_stop_world']),
            pier_wait_world=_pt3(raw['pier_wait_world']),
            board_step_world=_pt3(raw['board_step_world']),
            fm_to_pier_world=fm_to_pier,
            pier_to_fm_world=pier_to_fm,
        )
    return BoatRouteData(
        name=str(doc['name']),
        transport_entry=int(tr['entry']),
        transport_name=str(tr['name']),
        taxi_path_id=int(tr['taxi_path_id']),
        dock_dwell_s=int(tr.get('dock_dwell_s', 60)),
        docks=docks,
    )


def build_boat_transit_plan(
    direction: str = 'menethil_to_theramore',
    *,
    data: BoatRouteData | None = None,
) -> BoatTransitPlan:
    """Build a bidirectional Menethil Harbor <-> Theramore Isle boat transit plan."""
    norm_dir = str(direction or '').strip().lower().replace('-', '_')
    if norm_dir not in VALID_BOAT_DIRECTIONS:
        raise ValueError(f'unsupported boat direction {direction!r}; expected one of {VALID_BOAT_DIRECTIONS}')
    route_data = data or load_boat_route_data()
    if norm_dir == 'menethil_to_theramore':
        origin = route_data.docks['menethil']
        dest = route_data.docks['theramore']
    else:
        origin = route_data.docks['theramore']
        dest = route_data.docks['menethil']
    orig_norm = tuple(
        world_to_zone_norm(p[0], p[1], origin.zone_hash)
        for p in origin.fm_to_pier_world
    )
    board_norm = world_to_zone_norm(
        origin.board_step_world[0],
        origin.board_step_world[1],
        origin.zone_hash,
    )
    dest_norm = tuple(
        world_to_zone_norm(p[0], p[1], dest.zone_hash)
        for p in dest.pier_to_fm_world
    )
    return BoatTransitPlan(
        direction=norm_dir,
        transport_entry=route_data.transport_entry,
        transport_name=route_data.transport_name,
        origin_dock=origin,
        dest_dock=dest,
        origin_fm_to_pier_world=origin.fm_to_pier_world,
        origin_fm_to_pier_norm=orig_norm,
        origin_board_step_norm=board_norm,
        dest_pier_to_fm_world=dest.pier_to_fm_world,
        dest_pier_to_fm_norm=dest_norm,
    )


def validate_boat_route_data(
    data: BoatRouteData | None = None,
    *,
    max_slope_deg: float = 44.0,
) -> dict[str, Any]:
    """Offline 3D `.mmap` + `.vmap` validation for both Menethil & Theramore pier approaches."""
    route_data = data or load_boat_route_data()
    dust_excl = []
    if DEFAULT_EXCLUSIONS_PATH.is_file():
        dust_excl = json.loads(DEFAULT_EXCLUSIONS_PATH.read_text(encoding='utf-8')).get('exclusions', [])
    results: dict[str, Any] = {}
    all_ok = True
    for key, dock in route_data.docks.items():
        excl = dust_excl if dock.map_id == 1 else []
        v_fwd = validate_execution_path(list(dock.fm_to_pier_world), dock.map_id, excl, max_slope_deg)
        v_rev = validate_execution_path(list(dock.pier_to_fm_world), dock.map_id, excl, max_slope_deg)
        dock_ok = bool(v_fwd.get('ok')) and bool(v_rev.get('ok'))
        all_ok = all_ok and dock_ok
        results[key] = {
            'ok': dock_ok,
            'map_id': dock.map_id,
            'zone_hash': dock.zone_hash,
            'fm_to_pier': v_fwd,
            'pier_to_fm': v_rev,
        }
    return {
        'ok': all_ok,
        'route': route_data.name,
        'transport_entry': route_data.transport_entry,
        'transport_name': route_data.transport_name,
        'taxi_path_id': route_data.taxi_path_id,
        'docks': results,
    }


def _dock_bounds_fn(zone_hash: int):
    return lambda s, _zh=int(zone_hash): s.get('zone_hash') == _zh


def _dock_xy_ratio(zone_hash: int) -> float:
    if int(zone_hash) == HASH_ZONE_WETLANDS:
        return WETLANDS_XY_RATIO
    return zone_xy_ratio(int(zone_hash))


def run_boat_transit(
    rt,
    direction: str = 'menethil_to_theramore',
    *,
    walk_to_pier: bool = True,
    walk_to_dest_fm: bool = True,
    walk_timeout_s: float = 120.0,
    board_timeout_s: float = 360.0,
    sail_timeout_s: float = 240.0,
    poll_interval_s: float = 1.0,
    attempt_board_step: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute Menethil Harbor <-> Theramore Isle boat crossing with guarded pier walks.

    Steps:
      1. Walk guarded 3D route from origin FM to origin pier wait spot (unless already
         in destination zone or `walk_to_pier=False`).
      2. If still in origin zone: step onto boat boarding spot (when `attempt_board_step`
         is enabled) and wait up to `board_timeout_s + sail_timeout_s` for telemetry to
         confirm arrival in `dest_dock.zone_hash`, tolerating continent loading screens.
      3. Once confirmed in `dest_dock.zone_hash`, walk guarded 3D route from destination
         pier directly to destination FM (e.g. Theramore `Baldruc`).
    """
    plan = build_boat_transit_plan(direction)
    rec: dict[str, Any] = {
        'direction': plan.direction,
        'transport_entry': plan.transport_entry,
        'transport_name': plan.transport_name,
        'origin_zone_hash': plan.origin_dock.zone_hash,
        'dest_zone_hash': plan.dest_dock.zone_hash,
        'result': 'init',
        'walk_to_pier': None,
        'board_step': None,
        'sailing': None,
        'walk_to_dest_fm': None,
    }
    if dry_run:
        rec['result'] = 'dry_run_ok'
        rec['validation'] = validate_boat_route_data()
        rec['origin_waypoints'] = len(plan.origin_fm_to_pier_world)
        rec['dest_waypoints'] = len(plan.dest_pier_to_fm_world)
        return rec

    cur = rt.wait_ready()
    nav = Detour3DNavigator()
    nav_opt = nav if nav.available() else None

    # Step 1: Walk from origin FM -> origin pier wait point (skip if already arrived on dest continent)
    if cur.get('zone_hash') != plan.dest_dock.zone_hash:
        if cur.get('zone_hash') != plan.origin_dock.zone_hash:
            rec['result'] = 'wrong_origin_zone'
            rec['final'] = cur
            return rec
        if walk_to_pier:
            orig_ratio = _dock_xy_ratio(plan.origin_dock.zone_hash)
            rec['walk_to_pier'] = walk_route_guarded(
                rt,
                plan.origin_fm_to_pier_norm,
                cast_armor=False,
                arrival_radius=0.0012,
                max_step_s=0.65,
                detour_strafe=True,
                trim_start=True,
                xy_ratio=orig_ratio,
                nav3d=nav_opt,
                timeout=walk_timeout_s,
                in_bounds=_dock_bounds_fn(plan.origin_dock.zone_hash),
            )
            if rec['walk_to_pier'].get('result') != 'completed':
                rec['result'] = 'walk_to_pier_' + str(rec['walk_to_pier'].get('result'))
                rec['final'] = rec['walk_to_pier'].get('final')
                return rec

        # Step 2: Wait for boarding / continent zone transition across loading screen
        orig_ratio = _dock_xy_ratio(plan.origin_dock.zone_hash)
        wait_deadline = rt.clock() + float(board_timeout_s) + float(sail_timeout_s)
        arrived = False
        board_attempts = 0
        last_st = rt.wait_ready()
        next_step_at = rt.clock()
        while rt.clock() < wait_deadline:
            try:
                st = rt.read_state(timeout=5.0)
            except Exception:
                rt.sleep(poll_interval_s)
                continue
            if not isinstance(st, dict):
                rt.sleep(poll_interval_s)
                continue
            last_st = st
            if st.get('dead'):
                rec['result'] = 'died_during_boat_transit'
                rec['final'] = st
                return rec
            if st.get('zone_hash') == plan.dest_dock.zone_hash:
                arrived = True
                break
            # Periodic gentle step onto docked boat deck while at pier
            if (
                attempt_board_step
                and st.get('zone_hash') == plan.origin_dock.zone_hash
                and rt.clock() >= next_step_at
                and board_attempts < 6
            ):
                cur_xy = xy(st)
                dist_board = math.hypot(
                    (cur_xy[0] - plan.origin_board_step_norm[0]) / max(orig_ratio, 1e-6),
                    cur_xy[1] - plan.origin_board_step_norm[1],
                )
                if dist_board > 0.0012:
                    board_attempts += 1
                    rec['board_step'] = walk_to_waypoint(
                        rt,
                        plan.origin_board_step_norm,
                        arrival_radius=0.0012,
                        max_step_s=0.45,
                        timeout=8.0,
                        detour_strafe=False,
                        xy_ratio=orig_ratio,
                        in_bounds=_dock_bounds_fn(plan.origin_dock.zone_hash),
                    )
                next_step_at = rt.clock() + 18.0
            rt.sleep(poll_interval_s)

        rec['sailing'] = {
            'arrived': arrived,
            'board_attempts': board_attempts,
            'final_zone_hash': last_st.get('zone_hash') if isinstance(last_st, dict) else None,
        }
        if not arrived:
            rec['result'] = 'boat_transition_timeout'
            rec['final'] = last_st
            return rec

    # Step 3: Disembark destination pier and walk to destination Flight Master
    if walk_to_dest_fm:
        dest_ratio = _dock_xy_ratio(plan.dest_dock.zone_hash)
        rec['walk_to_dest_fm'] = walk_route_guarded(
            rt,
            plan.dest_pier_to_fm_norm,
            cast_armor=False,
            arrival_radius=0.0012,
            max_step_s=0.65,
            detour_strafe=True,
            trim_start=True,
            xy_ratio=dest_ratio,
            nav3d=nav_opt,
            timeout=walk_timeout_s,
            in_bounds=_dock_bounds_fn(plan.dest_dock.zone_hash),
        )
        if rec['walk_to_dest_fm'].get('result') != 'completed':
            rec['result'] = 'walk_to_dest_fm_' + str(rec['walk_to_dest_fm'].get('result'))
            rec['final'] = rec['walk_to_dest_fm'].get('final')
            return rec
        rec['final'] = rec['walk_to_dest_fm'].get('final')
    else:
        rec['final'] = rt.wait_ready()

    rec['result'] = 'completed'
    return rec


__all__ = (
    'MENETHIL_THERAMORE_TAXI_PATH_ID',
    'MENETHIL_THERAMORE_TRANSPORT_ENTRY',
    'VALID_BOAT_DIRECTIONS',
    'BoatDockSpec',
    'BoatRouteData',
    'BoatTransitPlan',
    'build_boat_transit_plan',
    'load_boat_route_data',
    'run_boat_transit',
    'validate_boat_route_data',
)
