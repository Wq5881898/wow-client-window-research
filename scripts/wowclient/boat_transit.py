"""Reusable 3D Cross-Continent Boat Transit Module (Menethil Harbor <-> Theramore Isle).

Loads server-verified `TaxiPathNode.dbc` (TaxiPath 292, "The Lady Mehley",
entry=176231, displayId=3015), `Transportship.wmo.vmo` gangplank/deck geometry,
and 3D `.mmap`-validated pier approach routes from
`scripts/wowclient/routes/menethil_theramore_boat_v1.json`.

Design mirrors `wowclient.deeprun_tram`:
  1. Bidirectional plans: `menethil_to_theramore` (map 0 -> map 1) and
     `theramore_to_menethil` (map 1 -> map 0).
  2. Offline validation (`validate_boat_route_data`) checks both 3D pier paths
     against `validate_execution_path` (0 bad edges, 0 exclusions, <= 44 deg)
     plus pier/disembark endpoint alignment.
  3. Live execution (`run_boat_transit`) reuses `walk_route_guarded` for origin
     FM -> pier walk, full-cycle boarding wait (`board_timeout_s` >= 360s, zero
     6-attempt truncation) with small-step anti-drown probing, live telemetry +
     heartbeat refresh, loading-screen gap tolerance, post-arrival dock-settle
     + gangplank disembark walk, and destination pier -> FM walk (placing Asf
     right beside Baldruc for HR-026).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, Callable

import numpy as np
from client_forward_escape import angle_error

from .constants import (
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_WETLANDS,
    WETLANDS_XY_RATIO,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_norm_to_world,
    zone_xy_ratio,
)
from .navigation import (
    heading_to,
    is_submerged_or_drowning,
    surface_and_escape_water,
    turn_to,
    walk_to_waypoint,
    xy,
)
from .nav3d import DEFAULT_EXCLUSIONS_PATH, Detour3DNavigator, validate_execution_path
from .recovery import walk_route_guarded


MENETHIL_THERAMORE_TRANSPORT_ENTRY: int = 176231
MENETHIL_THERAMORE_TAXI_PATH_ID: int = 292
STORMWIND_AUBERDINE_TRANSPORT_ENTRY: int = 176310
STORMWIND_AUBERDINE_TAXI_PATH_ID: int = 967
VALID_BOAT_DIRECTIONS: tuple[str, ...] = (
    'menethil_to_theramore',
    'theramore_to_menethil',
    'stormwind_to_auberdine',
    'auberdine_to_stormwind',
)
_ROUTES_DIR = Path(__file__).resolve().parent / 'routes'
_DEFAULT_BOAT_ROUTE_PATH = _ROUTES_DIR / 'menethil_theramore_boat_v1.json'
_STORMWIND_AUBERDINE_BOAT_ROUTE_PATH = _ROUTES_DIR / 'stormwind_auberdine_boat_v1.json'
_BOAT_DIRECTION_ROUTES: dict[str, tuple[Path, str, str]] = {
    'menethil_to_theramore': (_DEFAULT_BOAT_ROUTE_PATH, 'menethil', 'theramore'),
    'theramore_to_menethil': (_DEFAULT_BOAT_ROUTE_PATH, 'theramore', 'menethil'),
    'stormwind_to_auberdine': (_STORMWIND_AUBERDINE_BOAT_ROUTE_PATH, 'stormwind', 'auberdine'),
    'auberdine_to_stormwind': (_STORMWIND_AUBERDINE_BOAT_ROUTE_PATH, 'auberdine', 'stormwind'),
}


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
    boat_dock_orientation_rad: float = 0.0
    gangplank_side: str = ''
    disembark_path_world: tuple[tuple[float, float, float], ...] = ()
    water_escape_shore_world: tuple[tuple[float, float, float], ...] = ()


@dataclass(frozen=True)
class BoatRouteData:
    """Loaded cross-continent boat route specification."""

    name: str
    transport_entry: int
    transport_name: str
    taxi_path_id: int
    dock_dwell_s: int
    docks: dict[str, BoatDockSpec]
    round_trip_estimate_s: int = 300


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
    origin_pier_wait_norm: tuple[float, float] = (0.0, 0.0)
    origin_boat_stop_norm: tuple[float, float] = (0.0, 0.0)
    dest_boat_stop_norm: tuple[float, float] = (0.0, 0.0)
    dest_pier_wait_norm: tuple[float, float] = (0.0, 0.0)
    dest_disembark_path_world: tuple[tuple[float, float, float], ...] = ()
    dest_disembark_path_norm: tuple[tuple[float, float], ...] = ()
    origin_water_escape_world: tuple[tuple[float, float, float], ...] = ()
    origin_water_escape_norm: tuple[tuple[float, float], ...] = ()
    dock_dwell_s: int = 60


def _pt3(raw) -> tuple[float, float, float]:
    return (float(raw[0]), float(raw[1]), float(raw[2]))


def load_boat_route_data(
    path: Path | str | None = None,
    *,
    direction: str | None = None,
) -> BoatRouteData:
    """Load a cross-continent boat route JSON into typed dataclasses.

    Defaults to `menethil_theramore_boat_v1.json` for full backward compatibility,
    or resolves the route asset matching `direction` (e.g. `stormwind_to_auberdine`).
    """
    if path is not None:
        src = Path(path)
    elif direction is not None:
        norm_dir = str(direction or '').strip().lower().replace('-', '_')
        if norm_dir not in _BOAT_DIRECTION_ROUTES:
            raise ValueError(f'unsupported boat direction {direction!r}; expected one of {VALID_BOAT_DIRECTIONS}')
        src = _BOAT_DIRECTION_ROUTES[norm_dir][0]
    else:
        src = _DEFAULT_BOAT_ROUTE_PATH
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
        pier_wait = _pt3(raw['pier_wait_world'])
        board_step = _pt3(raw['board_step_world'])
        raw_disembark = raw.get('disembark_path_world')
        if raw_disembark:
            disembark_path = tuple(_pt3(p) for p in raw_disembark)
        else:
            disembark_path = (board_step, pier_wait)
        raw_water_escape = raw.get('water_escape_shore_world')
        water_escape_path = tuple(_pt3(p) for p in raw_water_escape) if raw_water_escape else ()
        docks[key] = BoatDockSpec(
            key=str(raw['key']),
            display_name=str(raw['display_name']),
            map_id=int(raw['map_id']),
            zone=str(raw['zone']),
            zone_hash=int(raw['zone_hash']),
            flight_master_key=str(raw['flight_master_key']),
            flight_master_world=_pt3(raw['flight_master_world']),
            boat_stop_world=_pt3(raw['boat_stop_world']),
            pier_wait_world=pier_wait,
            board_step_world=board_step,
            fm_to_pier_world=fm_to_pier,
            pier_to_fm_world=pier_to_fm,
            boat_dock_orientation_rad=float(raw.get('boat_dock_orientation_rad', 0.0)),
            gangplank_side=str(raw.get('gangplank_side', '')),
            disembark_path_world=disembark_path,
            water_escape_shore_world=water_escape_path,
        )
    return BoatRouteData(
        name=str(doc['name']),
        transport_entry=int(tr['entry']),
        transport_name=str(tr['name']),
        taxi_path_id=int(tr['taxi_path_id']),
        dock_dwell_s=int(tr.get('dock_dwell_s', 60)),
        docks=docks,
        round_trip_estimate_s=int(tr.get('round_trip_estimate_s', 300)),
    )


def build_boat_transit_plan(
    direction: str = 'menethil_to_theramore',
    *,
    data: BoatRouteData | None = None,
) -> BoatTransitPlan:
    """Build a bidirectional cross-continent boat transit plan.

    Supports both:
      - `menethil_to_theramore` / `theramore_to_menethil` (The Lady Mehley, entry=176231, TaxiPath=292)
      - `stormwind_to_auberdine` / `auberdine_to_stormwind` (The Bravery, entry=176310, TaxiPath=967)
    """
    norm_dir = str(direction or '').strip().lower().replace('-', '_')
    if norm_dir not in VALID_BOAT_DIRECTIONS:
        raise ValueError(f'unsupported boat direction {direction!r}; expected one of {VALID_BOAT_DIRECTIONS}')
    route_path, origin_key, dest_key = _BOAT_DIRECTION_ROUTES[norm_dir]
    route_data = data or load_boat_route_data(route_path)
    origin = route_data.docks[origin_key]
    dest = route_data.docks[dest_key]
    orig_norm = tuple(
        world_to_zone_norm(p[0], p[1], origin.zone_hash)
        for p in origin.fm_to_pier_world
    )
    orig_pier_wait_norm = world_to_zone_norm(
        origin.pier_wait_world[0],
        origin.pier_wait_world[1],
        origin.zone_hash,
    )
    orig_boat_stop_norm = world_to_zone_norm(
        origin.boat_stop_world[0],
        origin.boat_stop_world[1],
        origin.zone_hash,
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
    dest_boat_stop_norm = world_to_zone_norm(
        dest.boat_stop_world[0],
        dest.boat_stop_world[1],
        dest.zone_hash,
    )
    dest_pier_wait_norm = world_to_zone_norm(
        dest.pier_wait_world[0],
        dest.pier_wait_world[1],
        dest.zone_hash,
    )
    dest_disembark_world = dest.disembark_path_world or (dest.board_step_world, dest.pier_wait_world)
    dest_disembark_norm = tuple(
        world_to_zone_norm(p[0], p[1], dest.zone_hash)
        for p in dest_disembark_world
    )
    origin_water_escape_world = origin.water_escape_shore_world
    origin_water_escape_norm = tuple(
        world_to_zone_norm(p[0], p[1], origin.zone_hash)
        for p in origin_water_escape_world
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
        origin_pier_wait_norm=orig_pier_wait_norm,
        origin_boat_stop_norm=orig_boat_stop_norm,
        dest_boat_stop_norm=dest_boat_stop_norm,
        dest_pier_wait_norm=dest_pier_wait_norm,
        dest_disembark_path_world=dest_disembark_world,
        dest_disembark_path_norm=dest_disembark_norm,
        origin_water_escape_world=origin_water_escape_world,
        origin_water_escape_norm=origin_water_escape_norm,
        dock_dwell_s=int(route_data.dock_dwell_s),
    )


def validate_boat_route_data(
    data: BoatRouteData | None = None,
    *,
    direction: str | None = None,
    max_slope_deg: float = 44.0,
) -> dict[str, Any]:
    """Offline 3D `.mmap` + `.vmap` validation for cross-continent boat pier approaches."""
    route_data = data or load_boat_route_data(direction=direction)
    dust_excl = []
    if DEFAULT_EXCLUSIONS_PATH.is_file():
        dust_excl = json.loads(DEFAULT_EXCLUSIONS_PATH.read_text(encoding='utf-8')).get('exclusions', [])
    results: dict[str, Any] = {}
    all_ok = True
    for key, dock in route_data.docks.items():
        excl = dust_excl if dock.map_id == 1 else []
        v_fwd = validate_execution_path(list(dock.fm_to_pier_world), dock.map_id, excl, max_slope_deg)
        v_rev = validate_execution_path(list(dock.pier_to_fm_world), dock.map_id, excl, max_slope_deg)
        v_esc = (
            validate_execution_path(list(dock.water_escape_shore_world), dock.map_id, excl, max_slope_deg)
            if dock.water_escape_shore_world
            else {'ok': False, 'reason': 'missing_water_escape_shore_world'}
        )
        esc_join_err = (
            min(
                math.hypot(
                    dock.water_escape_shore_world[-1][0] - wp[0],
                    dock.water_escape_shore_world[-1][1] - wp[1],
                )
                for wp in dock.fm_to_pier_world
            )
            if dock.water_escape_shore_world and dock.fm_to_pier_world
            else float('inf')
        )
        pier_end_err = math.hypot(
            dock.fm_to_pier_world[-1][0] - dock.pier_wait_world[0],
            dock.fm_to_pier_world[-1][1] - dock.pier_wait_world[1],
        )
        disembark_end_err = (
            math.hypot(
                dock.disembark_path_world[-1][0] - dock.pier_wait_world[0],
                dock.disembark_path_world[-1][1] - dock.pier_wait_world[1],
            )
            if dock.disembark_path_world
            else 0.0
        )
        board_span_yd = math.hypot(
            dock.board_step_world[0] - dock.pier_wait_world[0],
            dock.board_step_world[1] - dock.pier_wait_world[1],
        )
        endpoints_ok = (
            (pier_end_err <= 0.15)
            and (disembark_end_err <= 0.15)
            and (4.0 <= board_span_yd <= 18.0)
            and (esc_join_err <= 1.5)
        )
        dock_ok = bool(v_fwd.get('ok')) and bool(v_rev.get('ok')) and bool(v_esc.get('ok')) and endpoints_ok
        all_ok = all_ok and dock_ok
        results[key] = {
            'ok': dock_ok,
            'map_id': dock.map_id,
            'zone_hash': dock.zone_hash,
            'pier_wait_world': list(dock.pier_wait_world),
            'board_step_world': list(dock.board_step_world),
            'board_span_yd': round(board_span_yd, 2),
            'disembark_waypoints': len(dock.disembark_path_world),
            'water_escape_waypoints': len(dock.water_escape_shore_world),
            'water_escape_join_err_yd': round(esc_join_err, 2) if math.isfinite(esc_join_err) else None,
            'endpoints_ok': endpoints_ok,
            'fm_to_pier': v_fwd,
            'pier_to_fm': v_rev,
            'water_escape_shore': v_esc,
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


def _set_phase(rt, name: str) -> None:
    """Update runtime phase name on real `ClientRuntime` (`phase`) or duck-typed mocks (`set_phase`)."""
    if rt is None:
        return
    phase_fn = getattr(rt, 'phase', None)
    if callable(phase_fn):
        phase_fn(name)
    else:
        set_phase_fn = getattr(rt, 'set_phase', None)
        if callable(set_phase_fn):
            set_phase_fn(name)
    _persist_heartbeat(rt, force=True)


def _persist_heartbeat(rt, *, force: bool = False) -> None:
    """Keep `wowclient_current.json` heartbeat & observation freshness alive during long waits."""
    if rt is None:
        return
    persist_fn = getattr(rt, 'persist', None)
    if not callable(persist_fn):
        return
    try:
        persist_fn(force=force)
    except TypeError:
        persist_fn()
    except Exception:
        pass


def _read_live_state(rt, *, allow_ui_open: bool = False, retry_decode_s: float = 0.35) -> dict | None:
    """Read one validated telemetry frame, returning `None` across transient loading-screen gaps."""
    read_fn = getattr(rt, 'read', None)
    if callable(read_fn):
        try:
            try:
                st = read_fn(allow_ui_open=allow_ui_open, retry_decode_s=retry_decode_s)
            except TypeError:
                st = read_fn()
            return st if isinstance(st, dict) else None
        except (ValueError, RuntimeError):
            return None
    read_state_fn = getattr(rt, 'read_state', None)
    if callable(read_state_fn):
        try:
            st = read_state_fn()
            return st if isinstance(st, dict) else None
        except (ValueError, RuntimeError):
            return None
    return None


def _state_world_xy(st: dict, zone_hash: int) -> tuple[float, float] | None:
    if not isinstance(st, dict):
        return None
    if st.get('pos_x') is None or st.get('pos_y') is None:
        return None
    try:
        return zone_norm_to_world(float(st['pos_x']), float(st['pos_y']), int(zone_hash))
    except KeyError:
        return None


def _world_dist_yd(st: dict, target_world: tuple[float, float, float], zone_hash: int) -> float:
    wxy = _state_world_xy(st, zone_hash)
    if wxy is None:
        return float('inf')
    return math.hypot(wxy[0] - float(target_world[0]), wxy[1] - float(target_world[1]))


def is_on_boat_deck(
    st: dict,
    dock: BoatDockSpec,
    *,
    board_radius_yd: float = 4.5,
    deck_radius_yd: float = 12.5,
    min_advance_from_pier_yd: float = 4.5,
) -> bool:
    """Return True when telemetry places the player safely on the docked ship deck (and not in water).

    Geometry on `Transportship.wmo` (Menethil & Theramore):
      - `pier_wait_world` sits ~17.5 yd from `boat_stop_world` (~3.7 yd inland from pier edge).
      - Wooden pier edge sits ~13.8 yd from `boat_stop_world` (~3.7 yd from `pier_wait_world`).
      - `board_step_world` sits ~7.6-8.6 yd from `boat_stop_world` (~9-10 yd from `pier_wait_world`).
    """
    if not isinstance(st, dict):
        return False
    if st.get('dead') or st.get('zone_hash') != dock.zone_hash:
        return False
    if is_submerged_or_drowning(st):
        return False
    d_board = _world_dist_yd(st, dock.board_step_world, dock.zone_hash)
    d_stop = _world_dist_yd(st, dock.boat_stop_world, dock.zone_hash)
    d_pier = _world_dist_yd(st, dock.pier_wait_world, dock.zone_hash)
    if d_board <= float(board_radius_yd):
        return True
    return d_stop <= float(deck_radius_yd) and d_pier >= float(min_advance_from_pier_yd)


DEFAULT_BOAT_ROI: tuple[float, float, float, float] = (0.25, 0.18, 0.75, 0.52)
DEFAULT_WARM_WOOD_MIN_RATIO: float = 0.28
DEFAULT_BLUE_MAX_RATIO: float = 0.55
DEFAULT_MEAN_RB_MIN: float = 0.0
DEFAULT_MAX_STEADY_MAD: float = 7.5
DEFAULT_STEADY_DURATION_S: float = 2.0
DEFAULT_MIN_STEADY_FRAMES: int = 2


def _coerce_rgb_array(image: Any) -> np.ndarray | None:
    """Convert a PIL Image, numpy RGB/RGBA array, or image path into a float32 `(H, W, 3)` RGB array."""
    if image is None:
        return None
    if isinstance(image, (str, Path)):
        from PIL import Image
        with Image.open(image) as im:
            arr = np.asarray(im.convert('RGB'), dtype=np.float32)
        return arr if arr.ndim == 3 and arr.shape[2] >= 3 else None
    if isinstance(image, np.ndarray):
        if image.ndim != 3 or image.shape[2] < 3 or image.shape[0] < 8 or image.shape[1] < 8:
            return None
        return np.asarray(image[:, :, :3], dtype=np.float32)
    convert_fn = getattr(image, 'convert', None)
    if callable(convert_fn):
        arr = np.asarray(convert_fn('RGB'), dtype=np.float32)
        if arr.ndim == 3 and arr.shape[2] >= 3 and arr.shape[0] >= 8 and arr.shape[1] >= 8:
            return arr[:, :, :3]
    return None


def _extract_boat_roi(
    arr: np.ndarray,
    roi: tuple[float, float, float, float] = DEFAULT_BOAT_ROI,
) -> tuple[np.ndarray, np.ndarray]:
    """Crop `(x0, y0, x1, y1)` normalized ROI and a fast downsampled `(<=96, <=160, 3)` copy."""
    h, w = int(arr.shape[0]), int(arr.shape[1])
    x0 = max(0, min(w - 1, int(round(w * float(roi[0])))))
    y0 = max(0, min(h - 1, int(round(h * float(roi[1])))))
    x1 = max(x0 + 1, min(w, int(round(w * float(roi[2])))))
    y1 = max(y0 + 1, min(h, int(round(h * float(roi[3])))))
    crop = arr[y0:y1, x0:x1, :3]
    ch, cw = int(crop.shape[0]), int(crop.shape[1])
    if ch > 96 or cw > 160:
        ys = np.linspace(0, ch - 1, min(ch, 96)).astype(int)
        xs = np.linspace(0, cw - 1, min(cw, 160)).astype(int)
        small = crop[np.ix_(ys, xs)]
    else:
        small = crop
    return crop, small


def analyze_boat_dock_frame(
    image: Any,
    *,
    roi: tuple[float, float, float, float] = DEFAULT_BOAT_ROI,
    warm_wood_min_ratio: float = DEFAULT_WARM_WOOD_MIN_RATIO,
    blue_max_ratio: float = DEFAULT_BLUE_MAX_RATIO,
    mean_rb_min: float = DEFAULT_MEAN_RB_MIN,
) -> dict[str, Any]:
    """Classify one viewport frame ROI as docked warm-wood ship hull vs open blue harbor sea/sky.

    Live ground truth on Menethil pier (`1920x1080`, `y in [0.18, 0.52], x in [0.25, 0.75]`):
      - Ship docked (`menethil_pier_snap.png`): `warm_wood_ratio ~ 0.66-0.70`, `blue_ratio ~ 0.21`, `mean(R-B) ~ +25.8`
      - Open sea (`boat_v2_snap.png`):         `warm_wood_ratio ~ 0.17-0.18`, `blue_ratio ~ 0.77`, `mean(R-B) ~ -41.9`
    """
    arr = _coerce_rgb_array(image)
    if arr is None:
        return {
            'valid': False,
            'boat_present': False,
            'warm_wood_ratio': 0.0,
            'blue_ratio': 0.0,
            'mean_rb': 0.0,
            'reason': 'invalid_frame',
            '_roi_small': None,
        }
    crop, small = _extract_boat_roi(arr, roi=roi)
    r = crop[:, :, 0]
    g = crop[:, :, 1]
    b = crop[:, :, 2]
    warm_wood_ratio = float(np.mean((r > b + 8.0) & (r > 40.0) & (g > 25.0)))
    blue_ratio = float(np.mean(b > r + 6.0))
    mean_rb = float(np.mean(r - b))
    boat_present = (
        warm_wood_ratio >= float(warm_wood_min_ratio)
        and blue_ratio <= float(blue_max_ratio)
        and mean_rb >= float(mean_rb_min)
    )
    return {
        'valid': True,
        'boat_present': bool(boat_present),
        'warm_wood_ratio': round(warm_wood_ratio, 3),
        'blue_ratio': round(blue_ratio, 3),
        'mean_rb': round(mean_rb, 2),
        'reason': 'boat_hull_visible' if boat_present else 'open_sea_no_boat',
        '_roi_small': small,
    }


def _has_viewport_capture(rt: Any) -> bool:
    """Return True if runtime exposes full-viewport frame capture (`capture`, `last_image`, or `telemetry.capture`)."""
    if rt is None:
        return False
    if callable(getattr(rt, 'capture', None)):
        return True
    last_img = getattr(rt, 'last_image', None)
    if last_img is not None:
        arr = _coerce_rgb_array(last_img)
        if arr is not None and arr.shape[0] >= 120:
            return True
    tel = getattr(rt, 'telemetry', None)
    if tel is not None:
        if callable(getattr(tel, 'capture', None)):
            return True
        tel_img = getattr(tel, 'last_image', None)
        if tel_img is not None:
            arr = _coerce_rgb_array(tel_img)
            if arr is not None and arr.shape[0] >= 120:
                return True
    return False


def _capture_viewport_frame(rt: Any) -> Any:
    """Read-only full-viewport frame grabber compatible with `ClientRuntime` and test doubles."""
    if rt is None:
        return None
    cap_fn = getattr(rt, 'capture', None)
    if callable(cap_fn):
        try:
            img = cap_fn()
            arr = _coerce_rgb_array(img)
            if arr is not None and arr.shape[0] >= 120:
                return img
        except Exception:
            pass
    # Reuse the fresh full-resolution desktop image already captured by `ClientRuntime.read()`.
    last_img = getattr(rt, 'last_image', None)
    if last_img is not None:
        arr = _coerce_rgb_array(last_img)
        if arr is not None and arr.shape[0] >= 120:
            return last_img
    tel = getattr(rt, 'telemetry', None)
    if tel is not None:
        tel_img = getattr(tel, 'last_image', None)
        if tel_img is not None:
            arr = _coerce_rgb_array(tel_img)
            if arr is not None and arr.shape[0] >= 120:
                return tel_img
        tel_cap = getattr(tel, 'capture', None)
        if callable(tel_cap):
            try:
                img = tel_cap()
                arr = _coerce_rgb_array(img)
                if arr is not None and arr.shape[0] >= 120:
                    return img
            except Exception:
                pass
    return None


class BoatDockVisualDetector:
    """Stateful visual detector confirming the boat is both present AND stationary at the pier.

    Requires BOTH:
      1. Warm wooden hull features (`warm_wood_ratio >= 0.28`, `blue_ratio <= 0.55`, `mean_rb >= 0.0`).
      2. Low frame-to-frame ROI MAD (`<= max_steady_mad`) sustained for `>= steady_duration_s`
         (default `2.0s`) across `>= min_steady_frames` consecutive intervals so neither an
         approaching nor a departing ship triggers premature boarding.
    """

    def __init__(
        self,
        *,
        roi: tuple[float, float, float, float] = DEFAULT_BOAT_ROI,
        warm_wood_min_ratio: float = DEFAULT_WARM_WOOD_MIN_RATIO,
        blue_max_ratio: float = DEFAULT_BLUE_MAX_RATIO,
        mean_rb_min: float = DEFAULT_MEAN_RB_MIN,
        max_steady_mad: float = DEFAULT_MAX_STEADY_MAD,
        steady_duration_s: float = DEFAULT_STEADY_DURATION_S,
        min_steady_frames: int = DEFAULT_MIN_STEADY_FRAMES,
    ) -> None:
        self.roi = tuple(float(v) for v in roi)
        self.warm_wood_min_ratio = float(warm_wood_min_ratio)
        self.blue_max_ratio = float(blue_max_ratio)
        self.mean_rb_min = float(mean_rb_min)
        self.max_steady_mad = float(max_steady_mad)
        self.steady_duration_s = float(steady_duration_s)
        self.min_steady_frames = max(1, int(min_steady_frames))
        self._prev_roi: np.ndarray | None = None
        self._prev_present: bool = False
        self._prev_t: float | None = None
        self._steady_since: float | None = None
        self._steady_frames: int = 0
        self.last_result: dict[str, Any] | None = None

    def reset(self) -> None:
        self._prev_roi = None
        self._prev_present = False
        self._prev_t = None
        self._steady_since = None
        self._steady_frames = 0
        self.last_result = None

    def observe(self, image: Any, now_s: float | None = None) -> dict[str, Any]:
        feat = analyze_boat_dock_frame(
            image,
            roi=self.roi,
            warm_wood_min_ratio=self.warm_wood_min_ratio,
            blue_max_ratio=self.blue_max_ratio,
            mean_rb_min=self.mean_rb_min,
        )
        small = feat.pop('_roi_small', None)
        now_f = float(now_s) if now_s is not None else (0.0 if self._prev_t is None else self._prev_t + 1.0)
        if not feat['valid'] or small is None:
            self._steady_since = None
            self._steady_frames = 0
            res = dict(
                feat,
                docked_and_steady=False,
                frame_mad=None,
                steady_s=0.0,
                steady_frames=0,
            )
            self.last_result = res
            return res

        if not feat['boat_present']:
            self._prev_roi = small
            self._prev_present = False
            self._prev_t = now_f
            self._steady_since = None
            self._steady_frames = 0
            res = dict(
                feat,
                docked_and_steady=False,
                frame_mad=None,
                steady_s=0.0,
                steady_frames=0,
                reason='open_sea_no_boat',
            )
            self.last_result = res
            return res

        if self._prev_roi is None or self._prev_roi.shape != small.shape or not self._prev_present:
            self._prev_roi = small
            self._prev_present = True
            self._prev_t = now_f
            self._steady_since = None
            self._steady_frames = 0
            res = dict(
                feat,
                docked_and_steady=False,
                frame_mad=None,
                steady_s=0.0,
                steady_frames=0,
                reason='boat_seen_warming_up',
            )
            self.last_result = res
            return res

        frame_mad = float(np.mean(np.abs(small - self._prev_roi)))
        self._prev_roi = small
        self._prev_present = True
        if frame_mad > self.max_steady_mad:
            self._steady_since = None
            self._steady_frames = 0
            self._prev_t = now_f
            res = dict(
                feat,
                docked_and_steady=False,
                frame_mad=round(frame_mad, 2),
                steady_s=0.0,
                steady_frames=0,
                reason='boat_moving',
            )
            self.last_result = res
            return res

        self._steady_frames += 1
        if self._steady_since is None:
            self._steady_since = self._prev_t if self._prev_t is not None else now_f
        self._prev_t = now_f
        steady_s = max(0.0, now_f - self._steady_since)
        docked_and_steady = (
            self._steady_frames >= self.min_steady_frames
            and steady_s >= self.steady_duration_s
        )
        res = dict(
            feat,
            docked_and_steady=bool(docked_and_steady),
            frame_mad=round(frame_mad, 2),
            steady_s=round(steady_s, 2),
            steady_frames=self._steady_frames,
            reason='boat_docked_steady' if docked_and_steady else 'boat_settling',
        )
        self.last_result = res
        return res


def detect_boat_docked(
    image_or_rt: Any,
    *,
    prev_image: Any = None,
    detector: BoatDockVisualDetector | None = None,
    now_s: float | None = None,
    roi: tuple[float, float, float, float] = DEFAULT_BOAT_ROI,
    warm_wood_min_ratio: float = DEFAULT_WARM_WOOD_MIN_RATIO,
    blue_max_ratio: float = DEFAULT_BLUE_MAX_RATIO,
    mean_rb_min: float = DEFAULT_MEAN_RB_MIN,
    max_steady_mad: float = DEFAULT_MAX_STEADY_MAD,
) -> dict[str, Any]:
    """Detect whether the boat is docked (and optionally steady across frames) from an image or runtime."""
    image = image_or_rt
    if _coerce_rgb_array(image) is None and not isinstance(image, (str, Path)):
        image = _capture_viewport_frame(image_or_rt)
        if now_s is None and hasattr(image_or_rt, 'clock') and callable(image_or_rt.clock):
            try:
                now_s = float(image_or_rt.clock())
            except Exception:
                now_s = None
    if detector is not None:
        return detector.observe(image, now_s=now_s)
    feat = analyze_boat_dock_frame(
        image,
        roi=roi,
        warm_wood_min_ratio=warm_wood_min_ratio,
        blue_max_ratio=blue_max_ratio,
        mean_rb_min=mean_rb_min,
    )
    small = feat.pop('_roi_small', None)
    if not feat['valid'] or small is None:
        return dict(feat, docked_and_steady=False, frame_mad=None, steady_s=0.0, steady_frames=0)
    if prev_image is None:
        return dict(
            feat,
            docked_and_steady=bool(feat['boat_present']),
            frame_mad=None,
            steady_s=0.0,
            steady_frames=1 if feat['boat_present'] else 0,
        )
    prev_feat = analyze_boat_dock_frame(
        prev_image,
        roi=roi,
        warm_wood_min_ratio=warm_wood_min_ratio,
        blue_max_ratio=blue_max_ratio,
        mean_rb_min=mean_rb_min,
    )
    prev_small = prev_feat.pop('_roi_small', None)
    if not prev_feat['valid'] or prev_small is None or prev_small.shape != small.shape:
        return dict(
            feat,
            docked_and_steady=False,
            frame_mad=None,
            steady_s=0.0,
            steady_frames=0,
            reason='invalid_prev_frame',
        )
    frame_mad = float(np.mean(np.abs(small - prev_small)))
    steady = bool(feat['boat_present']) and bool(prev_feat['boat_present']) and (frame_mad <= float(max_steady_mad))
    reason = (
        'boat_docked_steady'
        if steady
        else ('open_sea_no_boat' if not feat['boat_present'] else 'boat_moving')
    )
    return dict(
        feat,
        docked_and_steady=steady,
        frame_mad=round(frame_mad, 2),
        steady_s=0.0,
        steady_frames=1 if steady else 0,
        reason=reason,
    )


def _mmap_snap_dist_yd(
    wxy: tuple[float, float],
    dock: BoatDockSpec,
    nav3d=None,
) -> float | None:
    """Return XY snap distance (yd) from `wxy` to nearest `.mmap` walkable polygon near the pier."""
    if nav3d is None or not callable(getattr(nav3d, 'query_raw', None)):
        return None
    if callable(getattr(nav3d, 'available', None)) and not nav3d.available():
        return None
    try:
        wps = nav3d.query_raw(
            (float(wxy[0]), float(wxy[1]), 2.0),
            dock.pier_wait_world,
            map_id=dock.map_id,
        )
    except Exception:
        return None
    if not wps:
        return float('inf')
    return math.hypot(float(wps[0][0]) - float(wxy[0]), float(wps[0][1]) - float(wxy[1]))


def is_in_harbor_water(
    st: dict,
    dock: BoatDockSpec,
    *,
    nav3d=None,
    prev_state: dict | None = None,
    boat_stop_radius_yd: float = 30.0,
    seaward_edge_yd: float = 4.0,
    off_mmap_snap_yd: float = 3.5,
) -> bool:
    """Return True when the player is in the harbor water off the pier (either submerged OR surface-floating).

    Catches BOTH:
      - Submerged / drowning (`water_breath_active=True` or drowning HP loss).
      - Surface-floating (`water_breath_active=False`) seaward past the wooden pier edge
        (e.g. Menethil `(-3900.25, -591.07)` where the character walked off the pier into open sea)
        or off the `.mmap` pier polygons within the harbor basin.
    """
    if not isinstance(st, dict) or st.get('dead') or st.get('zone_hash') != dock.zone_hash:
        return False
    if is_submerged_or_drowning(st, prev_state):
        return True
    wxy = _state_world_xy(st, dock.zone_hash)
    if wxy is None:
        return False
    d_stop = _world_dist_yd(st, dock.boat_stop_world, dock.zone_hash)
    d_pier = _world_dist_yd(st, dock.pier_wait_world, dock.zone_hash)
    # Seaward axis unit vector from pier_wait_world -> boat_stop_world
    vx = float(dock.boat_stop_world[0]) - float(dock.pier_wait_world[0])
    vy = float(dock.boat_stop_world[1]) - float(dock.pier_wait_world[1])
    vlen = math.hypot(vx, vy)
    seaward_proj = (
        ((wxy[0] - float(dock.pier_wait_world[0])) * vx + (wxy[1] - float(dock.pier_wait_world[1])) * vy) / vlen
        if vlen > 1e-6
        else 0.0
    )
    snap_d = _mmap_snap_dist_yd(wxy, dock, nav3d=nav3d)
    if d_stop <= float(boat_stop_radius_yd) and seaward_proj >= float(seaward_edge_yd):
        if snap_d is None or snap_d >= float(off_mmap_snap_yd):
            return True
    if (d_stop <= float(boat_stop_radius_yd) + 5.0 or d_pier <= float(boat_stop_radius_yd) + 5.0) and d_pier >= 5.0:
        if snap_d is not None and snap_d >= float(off_mmap_snap_yd):
            # Ensure we're not simply standing along the valid inland fm_to_pier road
            min_route_d = min(
                (math.hypot(wxy[0] - float(wp[0]), wxy[1] - float(wp[1])) for wp in dock.fm_to_pier_world),
                default=float('inf'),
            )
            if min_route_d >= 5.0:
                return True
    # Also recognize players mid-way along the harbor water-escape swim corridor (off `.mmap` shore)
    water_wps = [wp for wp in dock.water_escape_shore_world if float(wp[2]) <= 0.5]
    if water_wps:
        min_water_d = min(
            math.hypot(wxy[0] - float(wp[0]), wxy[1] - float(wp[1])) for wp in water_wps
        )
        if min_water_d <= 45.0 and snap_d is not None and snap_d >= float(off_mmap_snap_yd):
            min_route_d = min(
                (math.hypot(wxy[0] - float(wp[0]), wxy[1] - float(wp[1])) for wp in dock.fm_to_pier_world),
                default=float('inf'),
            )
            if min_route_d >= 5.0:
                return True
    return False


def _align_facing_to_board_step(
    rt,
    plan: BoatTransitPlan,
    cur_state: dict,
    *,
    orig_ratio: float,
    tolerance: float = 0.14,
    timeout_s: float = 2.5,
) -> dict[str, Any]:
    """Turn the player at `pier_wait_world` to face `board_step_world` cleanly without stepping forward."""
    send_fn = getattr(rt, 'send_key', None)
    if not callable(send_fn) or not isinstance(cur_state, dict):
        return {'aligned': False, 'reason': 'missing_send_key', 'state': cur_state}
    cur_xy = xy(cur_state)
    goal_facing = heading_to(cur_xy, plan.origin_board_step_norm, xy_ratio=orig_ratio) % math.tau
    cur_facing = float(cur_state.get('facing') or 0.0) % math.tau
    err_before = abs(angle_error(goal_facing, cur_facing))
    if err_before <= float(tolerance):
        return {
            'aligned': True,
            'skipped': True,
            'goal_facing': round(goal_facing, 3),
            'err_before': round(err_before, 3),
            'state': cur_state,
        }

    def _read_cb():
        st = _read_live_state(rt, allow_ui_open=False, retry_decode_s=0.35)
        if st is None:
            raise RuntimeError('waiting for advancing game frames')
        return st

    def _allowed_cb(s):
        return (
            bool(getattr(rt, 'running', True))
            and not s.get('dead')
            and s.get('zone_hash') == plan.origin_dock.zone_hash
        )

    try:
        turned_st = turn_to(
            goal_facing,
            cur_state,
            read=_read_cb,
            send=send_fn,
            allowed=_allowed_cb,
            tolerance=tolerance,
            timeout=timeout_s,
            clock=rt.clock,
        )
    except (ValueError, RuntimeError) as exc:
        fresh = _read_live_state(rt) or cur_state
        return {
            'aligned': False,
            'reason': 'turn_error',
            'error': str(exc),
            'goal_facing': round(goal_facing, 3),
            'state': fresh,
        }
    after_st = turned_st if isinstance(turned_st, dict) else cur_state
    err_after = abs(angle_error(goal_facing, float(after_st.get('facing') or 0.0) % math.tau))
    return {
        'aligned': err_after <= max(float(tolerance) * 1.5, 0.24),
        'skipped': False,
        'goal_facing': round(goal_facing, 3),
        'err_before': round(err_before, 3),
        'err_after': round(err_after, 3),
        'state': after_st,
    }


def _escape_harbor_water_to_shore(
    rt,
    plan: BoatTransitPlan,
    cur_state: dict,
    *,
    orig_ratio: float,
    nav3d=None,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """Swim out of harbor water along `.mmap`-verified `origin_water_escape_world` onto dry shore."""
    origin = plan.origin_dock
    path_world = plan.origin_water_escape_world
    path_norm = plan.origin_water_escape_norm
    if not path_world or not path_norm:
        return {'status': 'no_water_escape_path', 'waypoints_walked': 0, 'state': cur_state}

    send_fn = getattr(rt, 'send_key', None)
    if not callable(send_fn):
        return {'status': 'missing_send_key', 'waypoints_walked': 0, 'state': cur_state}

    _set_phase(rt, 'boat_water_escape')
    st = dict(cur_state)

    def _read_cb():
        s = _read_live_state(rt, allow_ui_open=False, retry_decode_s=0.35)
        if s is None:
            raise RuntimeError('waiting for advancing game frames')
        return s

    def _allowed_cb(s):
        return (
            bool(getattr(rt, 'running', True))
            and not s.get('dead')
            and s.get('zone_hash') == origin.zone_hash
        )

    surfaced_rec = None
    if is_submerged_or_drowning(st):
        try:
            surfaced_rec = surface_and_escape_water(
                st,
                read=_read_cb,
                send=send_fn,
                allowed=_allowed_cb,
                nav3d=None,
                zone_hash=origin.zone_hash,
                xy_ratio=orig_ratio,
                clock=rt.clock,
                sleep=rt.sleep,
            )
            if isinstance(surfaced_rec, dict) and isinstance(surfaced_rec.get('state'), dict):
                st = surfaced_rec['state']
        except Exception:
            pass

    # Pick nearest waypoint on water_escape_shore_world so interrupted rescues resume cleanly.
    best_idx = 0
    best_d = float('inf')
    for idx, wp in enumerate(path_world):
        d = _world_dist_yd(st, wp, origin.zone_hash)
        if d < best_d:
            best_d = d
            best_idx = idx

    deadline = rt.clock() + float(timeout_s)
    walked = 0
    legs: list[dict[str, Any]] = []
    for wp_idx in range(best_idx, len(path_norm)):
        rem = deadline - rt.clock()
        if rem <= 1.0:
            return {
                'status': 'water_escape_timeout',
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'surfaced': surfaced_rec,
                'legs': legs,
                'state': st,
            }
        wp_z = float(path_world[wp_idx][2])
        is_water_wp = wp_z < 0.8
        arr_rad = yards_to_norm_radius(4.0 if is_water_wp else 2.5, origin.zone_hash)
        try:
            wres = walk_to_waypoint(
                path_norm[wp_idx],
                st,
                read=_read_cb,
                send=send_fn,
                allowed=_allowed_cb,
                arrival_radius=arr_rad,
                heading_tolerance=0.22 if is_water_wp else 0.16,
                stop_if=lambda s: bool(s.get('dead')) or (is_water_wp and is_submerged_or_drowning(s)),
                max_stalls=3,
                detour_strafe=True,
                max_step_s=0.85 if is_water_wp else 0.65,
                timeout=min(75.0 if is_water_wp else 35.0, rem),
                xy_ratio=orig_ratio,
                in_bounds=_dock_bounds_fn(origin.zone_hash),
                nav3d=None if is_water_wp else nav3d,
                clock=rt.clock,
                sleep=rt.sleep,
            )
        except (ValueError, RuntimeError) as exc:
            st = _read_live_state(rt) or st
            return {
                'status': 'water_escape_telemetry_gap',
                'error': str(exc),
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }

        st = _walk_result_state(wres, st)
        leg_sum = _walk_result_summary(wres)
        leg_sum['wp_idx'] = wp_idx
        leg_sum['is_water_wp'] = is_water_wp
        legs.append(leg_sum)
        _persist_heartbeat(rt)

        if st.get('dead'):
            return {
                'status': 'died_during_water_escape',
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }
        # If submerged mid-swim, surface once and retry this leg before failing.
        if is_water_wp and is_submerged_or_drowning(st):
            try:
                surf_mid = surface_and_escape_water(
                    st,
                    read=_read_cb,
                    send=send_fn,
                    allowed=_allowed_cb,
                    nav3d=None,
                    zone_hash=origin.zone_hash,
                    xy_ratio=orig_ratio,
                    clock=rt.clock,
                    sleep=rt.sleep,
                )
                if isinstance(surf_mid, dict) and isinstance(surf_mid.get('state'), dict):
                    st = surf_mid['state']
            except Exception:
                pass
            if not leg_sum['reached']:
                rem2 = deadline - rt.clock()
                if rem2 > 2.0:
                    wres2 = walk_to_waypoint(
                        path_norm[wp_idx],
                        st,
                        read=_read_cb,
                        send=send_fn,
                        allowed=_allowed_cb,
                        arrival_radius=arr_rad,
                        heading_tolerance=0.22,
                        max_stalls=3,
                        detour_strafe=True,
                        max_step_s=0.85,
                        timeout=min(30.0, rem2),
                        xy_ratio=orig_ratio,
                        in_bounds=_dock_bounds_fn(origin.zone_hash),
                        nav3d=None,
                        clock=rt.clock,
                        sleep=rt.sleep,
                    )
                    st = _walk_result_state(wres2, st)
                    leg_sum = _walk_result_summary(wres2)
                    leg_sum['wp_idx'] = wp_idx
                    leg_sum['retry'] = True
                    legs.append(leg_sum)

        walked += 1
        if not leg_sum['reached']:
            return {
                'status': 'water_escape_' + (leg_sum['reason'] or 'failed'),
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }

    return {
        'status': 'completed',
        'start_idx': best_idx,
        'waypoints_walked': walked,
        'surfaced': surfaced_rec,
        'legs': legs,
        'state': st,
    }


def _walk_result_state(res: Any, fallback: dict) -> dict:
    if hasattr(res, 'state') and isinstance(res.state, dict):
        return res.state
    if isinstance(res, dict) and isinstance(res.get('state'), dict):
        return res['state']
    return fallback


def _walk_result_summary(res: Any) -> dict[str, Any]:
    if hasattr(res, 'reached'):
        raw_steps = getattr(res, 'steps', 0)
        steps_count = len(raw_steps) if isinstance(raw_steps, (list, tuple)) else int(raw_steps or 0)
        return {
            'reached': bool(getattr(res, 'reached', False)),
            'reason': str(getattr(res, 'reason', '')),
            'steps': steps_count,
        }
    if isinstance(res, dict):
        raw_steps = res.get('steps', 0)
        steps_count = len(raw_steps) if isinstance(raw_steps, (list, tuple)) else int(raw_steps or 0)
        return {
            'reached': bool(res.get('reached', False)),
            'reason': str(res.get('reason', '')),
            'steps': steps_count,
        }
    return {'reached': bool(res), 'reason': 'unknown', 'steps': 0}


def _probe_board_step(
    rt,
    plan: BoatTransitPlan,
    cur_state: dict,
    *,
    prev_state: dict | None = None,
    orig_ratio: float,
    boat_present_fn: Callable[[Any, dict], bool] | None = None,
    nav3d=None,
) -> dict[str, Any]:
    """Perform one bounded small-step boarding probe along the gangplank with anti-drown protection.

    Never charges into open water when `water_breath_active=True` or when blocked with
    negligible progress (`< 0.8 yd`). Stops immediately upon entering the ship deck
    (`is_on_boat_deck`) or crossing to `dest_dock.zone_hash`.
    """
    origin = plan.origin_dock
    dest = plan.dest_dock
    if is_submerged_or_drowning(cur_state, prev_state):
        return {
            'status': 'in_water',
            'on_board': False,
            'arrived_dest': False,
            'progress_yd': 0.0,
            'state': cur_state,
        }
    if is_on_boat_deck(cur_state, origin):
        return {
            'status': 'already_on_deck',
            'on_board': True,
            'arrived_dest': False,
            'progress_yd': 0.0,
            'state': cur_state,
        }
    if boat_present_fn is not None and not boat_present_fn(rt, cur_state):
        return {
            'status': 'boat_not_detected',
            'on_board': False,
            'arrived_dest': False,
            'progress_yd': 0.0,
            'state': cur_state,
        }

    before_dist = _world_dist_yd(cur_state, origin.board_step_world, origin.zone_hash)
    arrival_rad = yards_to_norm_radius(2.0, origin.zone_hash)

    def _read_cb():
        st = _read_live_state(rt, allow_ui_open=False, retry_decode_s=0.35)
        if st is None:
            raise RuntimeError('waiting for advancing game frames')
        return st

    def _allowed_cb(s):
        return (
            bool(getattr(rt, 'running', True))
            and not s.get('dead')
            and s.get('zone_hash') == origin.zone_hash
            and not is_submerged_or_drowning(s)
        )

    def _stop_cb(s):
        if s.get('zone_hash') == dest.zone_hash:
            return True
        if is_submerged_or_drowning(s):
            return True
        return is_on_boat_deck(s, origin)

    send_fn = getattr(rt, 'send_key', None)
    if not callable(send_fn):
        return {
            'status': 'missing_send_key',
            'on_board': False,
            'arrived_dest': False,
            'progress_yd': 0.0,
            'state': cur_state,
        }

    try:
        walk_res = walk_to_waypoint(
            plan.origin_board_step_norm,
            cur_state,
            read=_read_cb,
            send=send_fn,
            allowed=_allowed_cb,
            arrival_radius=arrival_rad,
            heading_tolerance=0.14,
            stop_if=_stop_cb,
            max_stalls=1,
            detour_strafe=False,
            max_step_s=0.48,
            timeout=6.5,
            xy_ratio=orig_ratio,
            in_bounds=_dock_bounds_fn(origin.zone_hash),
            clock=rt.clock,
            sleep=rt.sleep,
        )
    except (ValueError, RuntimeError) as exc:
        fresh = _read_live_state(rt) or cur_state
        return {
            'status': 'telemetry_gap_during_probe',
            'error': str(exc),
            'on_board': is_on_boat_deck(fresh, origin),
            'arrived_dest': fresh.get('zone_hash') == dest.zone_hash,
            'progress_yd': 0.0,
            'state': fresh,
        }

    after_st = _walk_result_state(walk_res, cur_state)
    summary = _walk_result_summary(walk_res)
    if after_st.get('zone_hash') == dest.zone_hash:
        return {
            'status': 'zone_transitioned',
            'on_board': True,
            'arrived_dest': True,
            'progress_yd': round(before_dist, 2),
            'walk': summary,
            'state': after_st,
        }
    if is_submerged_or_drowning(after_st, cur_state):
        escape_rec = None
        if callable(send_fn):
            try:
                escape_rec = surface_and_escape_water(
                    after_st,
                    read=_read_cb,
                    send=send_fn,
                    allowed=lambda s: bool(getattr(rt, 'running', True)) and not s.get('dead'),
                    nav3d=nav3d,
                    zone_hash=origin.zone_hash,
                    xy_ratio=orig_ratio,
                    clock=rt.clock,
                    sleep=rt.sleep,
                )
                if isinstance(escape_rec, dict) and isinstance(escape_rec.get('state'), dict):
                    after_st = escape_rec['state']
            except Exception:
                pass
        return {
            'status': 'in_water',
            'on_board': False,
            'arrived_dest': False,
            'progress_yd': 0.0,
            'walk': summary,
            'water_recovery': escape_rec,
            'state': after_st,
        }

    after_dist = _world_dist_yd(after_st, origin.board_step_world, origin.zone_hash)
    progress_yd = max(0.0, before_dist - after_dist) if math.isfinite(before_dist) and math.isfinite(after_dist) else 0.0
    on_deck = is_on_boat_deck(after_st, origin)
    if on_deck:
        status = 'boarded_deck'
    elif progress_yd < 0.8:
        status = 'blocked_no_progress'
    else:
        status = 'partial_advance'
    return {
        'status': status,
        'on_board': on_deck,
        'arrived_dest': False,
        'progress_yd': round(progress_yd, 2),
        'dist_to_board_yd': round(after_dist, 2) if math.isfinite(after_dist) else None,
        'walk': summary,
        'state': after_st,
    }


def _wait_for_dest_boat_settle(
    rt,
    dest_dock: BoatDockSpec,
    initial_state: dict,
    *,
    settle_stationary_s: float = 3.0,
    settle_timeout_s: float = 90.0,
    poll_interval_s: float = 1.0,
) -> dict[str, Any]:
    """Wait until the arriving ship docks near `dest_dock.boat_stop_world` and stays stationary.

    In WoW 3.3.5a, after the continent loading screen completes (`zone_hash` switches to
    Dustwallow Marsh `2294` or Wetlands `27655`), the ship still sails ~30-45s from the
    ocean entry node to the pier stop. Disembarking early would walk off the moving ship
    into open sea.
    """
    start_t = rt.clock()
    deadline = start_t + max(float(settle_stationary_s), float(settle_timeout_s))
    last_st = initial_state
    anchor_xy = _state_world_xy(initial_state, dest_dock.zone_hash)
    still_since: float | None = None
    settled = False

    while rt.clock() < deadline:
        if not getattr(rt, 'running', True):
            return {'settled': False, 'reason': 'stopped', 'elapsed_s': round(rt.clock() - start_t, 2), 'state': last_st}
        st = _read_live_state(rt)
        _persist_heartbeat(rt)
        if st is None:
            rt.sleep(poll_interval_s)
            continue
        last_st = st
        if st.get('dead'):
            return {'settled': False, 'reason': 'dead', 'elapsed_s': round(rt.clock() - start_t, 2), 'state': st}
        if st.get('zone_hash') != dest_dock.zone_hash:
            rt.sleep(poll_interval_s)
            continue
        if is_submerged_or_drowning(st):
            return {'settled': False, 'reason': 'in_water', 'elapsed_s': round(rt.clock() - start_t, 2), 'state': st}

        cur_xy = _state_world_xy(st, dest_dock.zone_hash)
        d_stop = _world_dist_yd(st, dest_dock.boat_stop_world, dest_dock.zone_hash)
        d_pier = _world_dist_yd(st, dest_dock.pier_wait_world, dest_dock.zone_hash)
        near_dock = (d_stop <= 24.0) or (d_pier <= 15.0)
        now = rt.clock()

        if cur_xy is not None and anchor_xy is not None:
            moved_yd = math.hypot(cur_xy[0] - anchor_xy[0], cur_xy[1] - anchor_xy[1])
        else:
            moved_yd = 0.0

        if not near_dock or moved_yd >= 0.6:
            anchor_xy = cur_xy
            still_since = None
        else:
            if still_since is None:
                still_since = now
            if (now - still_since) >= float(settle_stationary_s):
                settled = True
                break
        rt.sleep(poll_interval_s)

    return {
        'settled': settled,
        'reason': 'dock_stationary' if settled else 'settle_timeout',
        'elapsed_s': round(rt.clock() - start_t, 2),
        'dist_to_boat_stop_yd': round(_world_dist_yd(last_st, dest_dock.boat_stop_world, dest_dock.zone_hash), 2),
        'dist_to_pier_wait_yd': round(_world_dist_yd(last_st, dest_dock.pier_wait_world, dest_dock.zone_hash), 2),
        'state': last_st,
    }


def _disembark_to_dest_pier(
    rt,
    plan: BoatTransitPlan,
    cur_state: dict,
    *,
    dest_ratio: float,
    timeout_s: float = 35.0,
) -> dict[str, Any]:
    """Walk off the docked boat deck along `dest_disembark_path_norm` onto `dest_pier_wait_world`.

    Selects the closest waypoint on `dest_disembark_path_world` so a passenger arriving on
    the opposite side of the ship cleanly loops around the main mast/hatch through the
    open foredeck corridor and steps dead-center down the gangplank without touching the
    ship railings.
    """
    dest = plan.dest_dock
    d_pier = _world_dist_yd(cur_state, dest.pier_wait_world, dest.zone_hash)
    d_stop = _world_dist_yd(cur_state, dest.boat_stop_world, dest.zone_hash)
    # Already on the pier or well inland away from the ship: no deck disembark needed.
    if d_pier <= 3.5 or d_stop > 24.0:
        return {'status': 'already_on_pier', 'skipped': True, 'waypoints_walked': 0, 'state': cur_state}

    path_world = plan.dest_disembark_path_world
    path_norm = plan.dest_disembark_path_norm
    if not path_world or not path_norm:
        return {'status': 'no_disembark_path', 'skipped': True, 'waypoints_walked': 0, 'state': cur_state}

    send_fn = getattr(rt, 'send_key', None)
    if not callable(send_fn):
        return {'status': 'missing_send_key', 'skipped': True, 'waypoints_walked': 0, 'state': cur_state}

    # Pick nearest starting waypoint on the disembark path (e.g. foredeck cross waypoint).
    best_idx = 0
    best_d = float('inf')
    for idx, wp in enumerate(path_world):
        d = _world_dist_yd(cur_state, wp, dest.zone_hash)
        if d < best_d:
            best_d = d
            best_idx = idx

    def _read_cb():
        st = _read_live_state(rt, allow_ui_open=False, retry_decode_s=0.35)
        if st is None:
            raise RuntimeError('waiting for advancing game frames')
        return st

    def _allowed_cb(s):
        return (
            bool(getattr(rt, 'running', True))
            and not s.get('dead')
            and s.get('zone_hash') == dest.zone_hash
            and not is_submerged_or_drowning(s)
        )

    arrival_rad = yards_to_norm_radius(1.8, dest.zone_hash)
    deadline = rt.clock() + float(timeout_s)
    st = cur_state
    walked = 0
    legs: list[dict[str, Any]] = []
    for wp_idx in range(best_idx, len(path_norm)):
        rem = deadline - rt.clock()
        if rem <= 0.5:
            return {
                'status': 'disembark_timeout',
                'skipped': False,
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }
        wres = walk_to_waypoint(
            path_norm[wp_idx],
            st,
            read=_read_cb,
            send=send_fn,
            allowed=_allowed_cb,
            arrival_radius=arrival_rad,
            heading_tolerance=0.14,
            stop_if=lambda s: is_submerged_or_drowning(s),
            max_stalls=2,
            detour_strafe=False,
            max_step_s=0.45,
            timeout=min(12.0, rem),
            xy_ratio=dest_ratio,
            in_bounds=_dock_bounds_fn(dest.zone_hash),
            clock=rt.clock,
            sleep=rt.sleep,
        )
        st = _walk_result_state(wres, st)
        leg_sum = _walk_result_summary(wres)
        leg_sum['wp_idx'] = wp_idx
        legs.append(leg_sum)
        walked += 1
        _persist_heartbeat(rt)
        if st.get('dead'):
            return {
                'status': 'died_during_disembark',
                'skipped': False,
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }
        if is_submerged_or_drowning(st):
            return {
                'status': 'in_water_during_disembark',
                'skipped': False,
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }
        if not leg_sum['reached']:
            return {
                'status': 'disembark_' + (leg_sum['reason'] or 'failed'),
                'skipped': False,
                'start_idx': best_idx,
                'waypoints_walked': walked,
                'legs': legs,
                'state': st,
            }

    return {
        'status': 'completed',
        'skipped': False,
        'start_idx': best_idx,
        'waypoints_walked': walked,
        'legs': legs,
        'state': st,
    }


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
    board_probe_interval_s: float = 12.0,
    settle_stationary_s: float = 3.0,
    settle_timeout_s: float = 90.0,
    attempt_board_step: bool = True,
    boat_present_fn: Callable[[Any, dict], bool] | None = None,
    steady_duration_s: float = DEFAULT_STEADY_DURATION_S,
    min_steady_frames: int = DEFAULT_MIN_STEADY_FRAMES,
    max_steady_mad: float = DEFAULT_MAX_STEADY_MAD,
    max_water_escape_attempts: int = 2,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute Menethil Harbor <-> Theramore Isle boat crossing with guarded pier walks.

    Steps:
      0. `boat_water_escape` (automatic when needed): If starting in harbor water
         (submerged OR surface-floating off the pier), swim along `.mmap`-verified
         `water_escape_shore_world` onto dry shore before walking back to the pier.
      1. `boat_walk_to_pier`: Walk guarded 3D route from origin FM to origin gangplank
         `pier_wait_world` (unless already in destination zone or `walk_to_pier=False`).
      2. `boat_wait_and_board` -> `boat_sailing`: Align facing toward `board_step_world`,
         continuously refresh telemetry & heartbeat across the full `board_timeout_s`
         (default 360s >= 1.2x boat cycle), and wait for the built-in visual dock+steady
         detector (or explicit `boat_present_fn`) before walking decisively onto
         `board_step_world`. Once confirmed on deck (`on_board=True`) or passively
         drifting with the departing ship, stand still until `zone_hash` switches to
         `dest_dock.zone_hash` (tolerating continent loading screens).
      3. `boat_disembark_wait` -> `boat_disembark`: After arrival in `dest_dock.zone_hash`,
         wait until the boat docks and stays stationary (`>= settle_stationary_s`), then
         walk the deck-to-gangplank `disembark_path_world` cleanly onto `pier_wait_world`.
      4. `boat_walk_to_fm`: Walk guarded 3D route from destination pier directly to
         destination Flight Master (e.g. Theramore `Baldruc`).
    """
    plan = build_boat_transit_plan(direction)
    rec: dict[str, Any] = {
        'direction': plan.direction,
        'transport_entry': plan.transport_entry,
        'transport_name': plan.transport_name,
        'origin_zone_hash': plan.origin_dock.zone_hash,
        'dest_zone_hash': plan.dest_dock.zone_hash,
        'result': 'init',
        'water_escape': None,
        'water_escapes': [],
        'walk_to_pier': None,
        'facing_align': None,
        'boat_visual': None,
        'board_step': None,
        'sailing': None,
        'disembark_settle': None,
        'disembark': None,
        'walk_to_dest_fm': None,
    }
    if rt is not None and isinstance(getattr(rt, 'report', None), dict):
        rt.report['boat'] = rec
    if dry_run:
        rec['result'] = 'dry_run_ok'
        rec['validation'] = validate_boat_route_data()
        rec['origin_waypoints'] = len(plan.origin_fm_to_pier_world)
        rec['dest_waypoints'] = len(plan.dest_pier_to_fm_world)
        rec['dest_disembark_waypoints'] = len(plan.dest_disembark_path_world)
        rec['origin_water_escape_waypoints'] = len(plan.origin_water_escape_world)
        return rec

    cur = rt.wait_ready()
    nav = Detour3DNavigator()
    nav_opt = nav if nav.available() else None
    crossed_continent = False
    arrived_state = cur
    water_escape_attempts = 0

    def _walk_origin_to_pier() -> dict[str, Any]:
        _set_phase(rt, 'boat_walk_to_pier')
        pier_arrival_rad = yards_to_norm_radius(1.8, plan.origin_dock.zone_hash)
        return walk_route_guarded(
            rt,
            plan.origin_fm_to_pier_norm,
            cast_armor=False,
            arrival_radius=pier_arrival_rad,
            max_step_s=0.65,
            detour_strafe=True,
            trim_start=True,
            xy_ratio=orig_ratio,
            nav3d=nav_opt,
            timeout=walk_timeout_s,
            in_bounds=_dock_bounds_fn(plan.origin_dock.zone_hash),
        )

    # Step 0 + Step 1: Harbor water self-rescue (if needed) & walk from origin FM -> origin pier
    if cur.get('zone_hash') != plan.dest_dock.zone_hash:
        if cur.get('zone_hash') != plan.origin_dock.zone_hash:
            rec['result'] = 'wrong_origin_zone'
            rec['final'] = cur
            return rec
        orig_ratio = _dock_xy_ratio(plan.origin_dock.zone_hash)

        if (
            plan.origin_water_escape_world
            and (walk_to_pier or is_submerged_or_drowning(cur))
            and is_in_harbor_water(cur, plan.origin_dock, nav3d=nav_opt)
        ):
            water_escape_attempts += 1
            esc = _escape_harbor_water_to_shore(
                rt,
                plan,
                cur,
                orig_ratio=orig_ratio,
                nav3d=nav_opt,
                timeout_s=max(90.0, float(walk_timeout_s)),
            )
            esc_summary = {k: v for k, v in esc.items() if k != 'state'}
            rec['water_escape'] = esc_summary
            rec['water_escapes'].append(esc_summary)
            cur = esc.get('state') or cur
            if esc.get('status') != 'completed':
                rec['result'] = str(esc.get('status') or 'water_escape_failed')
                rec['final'] = cur
                return rec

        if walk_to_pier:
            rec['walk_to_pier'] = _walk_origin_to_pier()
            if rec['walk_to_pier'].get('result') != 'completed':
                rec['result'] = 'walk_to_pier_' + str(rec['walk_to_pier'].get('result'))
                rec['final'] = rec['walk_to_pier'].get('final')
                return rec

        # Step 2: Continuous full-cycle boarding wait + sailing monitor across loading screen
        _set_phase(rt, 'boat_wait_and_board')
        wait_start = rt.clock()
        board_deadline = wait_start + float(board_timeout_s)
        wait_deadline = board_deadline + float(sail_timeout_s)
        arrived = False
        on_board = False
        board_attempts = 0
        telemetry_reads = 0
        loading_gap_reads = 0
        last_st = _read_live_state(rt) or rt.wait_ready()
        prev_st = last_st
        idle_anchor_xy = _state_world_xy(last_st, plan.origin_dock.zone_hash)
        next_probe_at = rt.clock()
        probe_history: list[dict[str, Any]] = []

        use_builtin_visual = (boat_present_fn is None) and _has_viewport_capture(rt)
        visual_detector = (
            BoatDockVisualDetector(
                max_steady_mad=max_steady_mad,
                steady_duration_s=steady_duration_s,
                min_steady_frames=min_steady_frames,
            )
            if use_builtin_visual
            else None
        )
        visual_ready = False
        on_board_origin_anchor_xy: tuple[float, float] | None = None
        on_board_origin_still_since: float | None = None

        if is_on_boat_deck(last_st, plan.origin_dock):
            on_board = True
            on_board_origin_anchor_xy = _state_world_xy(last_st, plan.origin_dock.zone_hash)
            on_board_origin_still_since = rt.clock()
            _set_phase(rt, 'boat_sailing')
            wait_deadline = max(wait_deadline, rt.clock() + float(sail_timeout_s))
        elif use_builtin_visual:
            align = _align_facing_to_board_step(rt, plan, last_st, orig_ratio=orig_ratio)
            rec['facing_align'] = {k: v for k, v in align.items() if k != 'state'}
            if isinstance(align.get('state'), dict):
                last_st = align['state']
                prev_st = last_st
                idle_anchor_xy = _state_world_xy(last_st, plan.origin_dock.zone_hash)

        def _try_mid_wait_water_recovery(water_st: dict, trigger: str) -> tuple[bool, dict]:
            nonlocal water_escape_attempts, on_board, visual_ready, next_probe_at
            nonlocal idle_anchor_xy, on_board_origin_anchor_xy, on_board_origin_still_since
            if (
                not walk_to_pier
                or not plan.origin_water_escape_world
                or water_escape_attempts >= int(max_water_escape_attempts)
            ):
                return False, water_st
            water_escape_attempts += 1
            esc = _escape_harbor_water_to_shore(
                rt,
                plan,
                water_st,
                orig_ratio=orig_ratio,
                nav3d=nav_opt,
                timeout_s=max(90.0, float(walk_timeout_s)),
            )
            esc_summary = {k: v for k, v in esc.items() if k != 'state'}
            esc_summary['trigger'] = trigger
            rec['water_escape'] = esc_summary
            rec['water_escapes'].append(esc_summary)
            after_esc = esc.get('state') or water_st
            if esc.get('status') != 'completed':
                return False, after_esc
            walk_back = _walk_origin_to_pier()
            rec['walk_to_pier'] = walk_back
            if walk_back.get('result') != 'completed':
                return False, walk_back.get('final') or after_esc
            fresh_pier = _read_live_state(rt) or walk_back.get('final') or after_esc
            on_board = False
            visual_ready = False
            on_board_origin_anchor_xy = None
            on_board_origin_still_since = None
            if visual_detector is not None:
                visual_detector.reset()
            _set_phase(rt, 'boat_wait_and_board')
            if use_builtin_visual and isinstance(fresh_pier, dict):
                align2 = _align_facing_to_board_step(rt, plan, fresh_pier, orig_ratio=orig_ratio)
                rec['facing_align'] = {k: v for k, v in align2.items() if k != 'state'}
                if isinstance(align2.get('state'), dict):
                    fresh_pier = align2['state']
            idle_anchor_xy = _state_world_xy(fresh_pier, plan.origin_dock.zone_hash)
            next_probe_at = rt.clock()
            return True, fresh_pier

        while rt.clock() < wait_deadline:
            if not getattr(rt, 'running', True):
                rec['sailing'] = {
                    'arrived': False,
                    'on_board': on_board,
                    'board_attempts': board_attempts,
                    'telemetry_reads': telemetry_reads,
                    'loading_gap_reads': loading_gap_reads,
                    'final_zone_hash': last_st.get('zone_hash') if isinstance(last_st, dict) else None,
                }
                rec['result'] = 'stopped'
                rec['final'] = last_st
                return rec

            st = _read_live_state(rt)
            _persist_heartbeat(rt)
            if st is None:
                loading_gap_reads += 1
                rt.sleep(poll_interval_s)
                continue

            telemetry_reads += 1
            prev_st = last_st
            last_st = st

            if st.get('dead'):
                rec['sailing'] = {
                    'arrived': False,
                    'on_board': on_board,
                    'board_attempts': board_attempts,
                    'telemetry_reads': telemetry_reads,
                    'loading_gap_reads': loading_gap_reads,
                    'final_zone_hash': st.get('zone_hash'),
                }
                rec['result'] = 'died_during_boat_transit'
                rec['final'] = st
                return rec

            if st.get('zone_hash') == plan.dest_dock.zone_hash:
                arrived = True
                arrived_state = st
                crossed_continent = True
                break

            if is_submerged_or_drowning(st, prev_st):
                recovered, rec_st = _try_mid_wait_water_recovery(st, 'submerged_during_wait')
                last_st = rec_st
                prev_st = rec_st
                if recovered:
                    rt.sleep(poll_interval_s)
                    continue
                rec['sailing'] = {
                    'arrived': False,
                    'on_board': False,
                    'board_attempts': board_attempts,
                    'telemetry_reads': telemetry_reads,
                    'loading_gap_reads': loading_gap_reads,
                    'final_zone_hash': last_st.get('zone_hash') if isinstance(last_st, dict) else None,
                }
                rec['result'] = 'fell_into_water_during_boat_transit'
                rec['final'] = last_st
                return rec

            # Guard against surface-floating at origin boat_stop longer than a full dock dwell (>80s)
            if on_board and st.get('zone_hash') == plan.origin_dock.zone_hash:
                cur_wxy = _state_world_xy(st, plan.origin_dock.zone_hash)
                d_stop_now = _world_dist_yd(st, plan.origin_dock.boat_stop_world, plan.origin_dock.zone_hash)
                now_t = rt.clock()
                if cur_wxy is not None and d_stop_now <= 25.0:
                    if on_board_origin_anchor_xy is None:
                        on_board_origin_anchor_xy = cur_wxy
                        on_board_origin_still_since = now_t
                    elif math.hypot(cur_wxy[0] - on_board_origin_anchor_xy[0], cur_wxy[1] - on_board_origin_anchor_xy[1]) >= 2.0:
                        on_board_origin_anchor_xy = cur_wxy
                        on_board_origin_still_since = now_t
                    elif (
                        on_board_origin_still_since is not None
                        and (now_t - on_board_origin_still_since) >= float(plan.dock_dwell_s + 20.0)
                    ):
                        recovered, rec_st = _try_mid_wait_water_recovery(st, 'stationary_surface_float_timeout')
                        last_st = rec_st
                        prev_st = rec_st
                        if recovered:
                            rt.sleep(poll_interval_s)
                            continue
                else:
                    on_board_origin_anchor_xy = None
                    on_board_origin_still_since = None

            # Detect successful deck presence OR passive drift aboard a departing ship.
            if not on_board and st.get('zone_hash') == plan.origin_dock.zone_hash:
                cur_wxy = _state_world_xy(st, plan.origin_dock.zone_hash)
                passive_drift_yd = (
                    math.hypot(cur_wxy[0] - idle_anchor_xy[0], cur_wxy[1] - idle_anchor_xy[1])
                    if (cur_wxy is not None and idle_anchor_xy is not None and float(st.get('speed') or 0.0) < 0.5)
                    else 0.0
                )
                if is_on_boat_deck(st, plan.origin_dock) or passive_drift_yd >= 2.5:
                    on_board = True
                    on_board_origin_anchor_xy = cur_wxy
                    on_board_origin_still_since = rt.clock()
                    _set_phase(rt, 'boat_sailing')
                    wait_deadline = max(wait_deadline, rt.clock() + float(sail_timeout_s))

            if not on_board:
                if rt.clock() >= board_deadline:
                    break
                # Update built-in visual docked+steady detector on every origin poll frame
                if visual_detector is not None and st.get('zone_hash') == plan.origin_dock.zone_hash:
                    frame = _capture_viewport_frame(rt)
                    if frame is not None:
                        prev_ready = visual_ready
                        vis = visual_detector.observe(frame, now_s=rt.clock())
                        rec['boat_visual'] = vis
                        visual_ready = bool(vis.get('docked_and_steady'))
                        if visual_ready and not prev_ready:
                            next_probe_at = min(next_probe_at, rt.clock())

                effective_present_fn = boat_present_fn
                if effective_present_fn is None and visual_detector is not None:
                    effective_present_fn = lambda _rt, _st, _vr=visual_ready: _vr

                visual_allows_probe = (
                    True
                    if (boat_present_fn is not None or visual_detector is None)
                    else visual_ready
                )
                # Continuous periodic small-step boarding probes across the entire board_timeout_s
                if (
                    attempt_board_step
                    and visual_allows_probe
                    and st.get('zone_hash') == plan.origin_dock.zone_hash
                    and rt.clock() >= next_probe_at
                ):
                    board_attempts += 1
                    probe = _probe_board_step(
                        rt,
                        plan,
                        st,
                        prev_state=prev_st,
                        orig_ratio=orig_ratio,
                        boat_present_fn=effective_present_fn,
                        nav3d=nav_opt,
                    )
                    probe['attempt'] = board_attempts
                    rec['board_step'] = probe
                    probe_history.append({
                        'attempt': board_attempts,
                        'status': probe.get('status'),
                        'on_board': bool(probe.get('on_board')),
                        'progress_yd': probe.get('progress_yd'),
                    })
                    probe_st = probe.get('state')
                    if isinstance(probe_st, dict):
                        last_st = probe_st
                        idle_anchor_xy = _state_world_xy(probe_st, plan.origin_dock.zone_hash)
                    if probe.get('arrived_dest'):
                        arrived = True
                        arrived_state = last_st
                        crossed_continent = True
                        break
                    if probe.get('status') == 'in_water':
                        recovered, rec_st = _try_mid_wait_water_recovery(last_st, 'in_water_during_boarding_probe')
                        last_st = rec_st
                        prev_st = rec_st
                        if recovered:
                            rt.sleep(poll_interval_s)
                            continue
                        rec['sailing'] = {
                            'arrived': False,
                            'on_board': False,
                            'board_attempts': board_attempts,
                            'telemetry_reads': telemetry_reads,
                            'loading_gap_reads': loading_gap_reads,
                            'probes': probe_history[-10:],
                            'final_zone_hash': last_st.get('zone_hash') if isinstance(last_st, dict) else None,
                        }
                        rec['result'] = 'fell_into_water_during_boarding'
                        rec['final'] = last_st
                        return rec
                    if probe.get('on_board'):
                        on_board = True
                        on_board_origin_anchor_xy = _state_world_xy(last_st, plan.origin_dock.zone_hash)
                        on_board_origin_still_since = rt.clock()
                        _set_phase(rt, 'boat_sailing')
                        wait_deadline = max(wait_deadline, rt.clock() + float(sail_timeout_s))
                    next_probe_at = rt.clock() + float(board_probe_interval_s)

            rt.sleep(poll_interval_s)

        rec['sailing'] = {
            'arrived': arrived,
            'on_board': on_board,
            'board_attempts': board_attempts,
            'telemetry_reads': telemetry_reads,
            'loading_gap_reads': loading_gap_reads,
            'probes': probe_history[-10:],
            'final_zone_hash': last_st.get('zone_hash') if isinstance(last_st, dict) else None,
        }
        if not arrived:
            rec['result'] = 'boat_transition_timeout' if on_board else 'boat_board_timeout'
            rec['final'] = last_st
            return rec

    # Step 3: Post-arrival dock settle + gangplank disembark onto destination pier
    dest_ratio = _dock_xy_ratio(plan.dest_dock.zone_hash)
    need_disembark = (
        crossed_continent
        or (
            _world_dist_yd(arrived_state, plan.dest_dock.boat_stop_world, plan.dest_dock.zone_hash) <= 24.0
            and _world_dist_yd(arrived_state, plan.dest_dock.pier_wait_world, plan.dest_dock.zone_hash) > 3.5
        )
    )
    if need_disembark:
        _set_phase(rt, 'boat_disembark_wait')
        settle = _wait_for_dest_boat_settle(
            rt,
            plan.dest_dock,
            arrived_state,
            settle_stationary_s=settle_stationary_s,
            settle_timeout_s=settle_timeout_s,
            poll_interval_s=poll_interval_s,
        )
        rec['disembark_settle'] = {k: v for k, v in settle.items() if k != 'state'}
        arrived_state = settle.get('state') or arrived_state
        if settle.get('reason') == 'dead':
            rec['result'] = 'died_during_boat_transit'
            rec['final'] = arrived_state
            return rec
        if settle.get('reason') == 'stopped':
            rec['result'] = 'stopped'
            rec['final'] = arrived_state
            return rec
        if settle.get('reason') == 'in_water':
            rec['result'] = 'fell_into_water_during_disembark'
            rec['final'] = arrived_state
            return rec

        _set_phase(rt, 'boat_disembark')
        dis = _disembark_to_dest_pier(
            rt,
            plan,
            arrived_state,
            dest_ratio=dest_ratio,
        )
        rec['disembark'] = {k: v for k, v in dis.items() if k != 'state'}
        arrived_state = dis.get('state') or arrived_state
        if dis.get('status') not in ('completed', 'already_on_pier', 'no_disembark_path', 'missing_send_key'):
            rec['result'] = str(dis.get('status'))
            rec['final'] = arrived_state
            return rec

    # Step 4: Walk destination pier -> destination Flight Master (e.g. Theramore Baldruc)
    if walk_to_dest_fm:
        _set_phase(rt, 'boat_walk_to_fm')
        fm_arrival_rad = yards_to_norm_radius(2.2, plan.dest_dock.zone_hash)
        rec['walk_to_dest_fm'] = walk_route_guarded(
            rt,
            plan.dest_pier_to_fm_norm,
            cast_armor=False,
            arrival_radius=fm_arrival_rad,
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
        rec['final'] = _read_live_state(rt) or arrived_state

    rec['result'] = 'completed'
    return rec


__all__ = (
    'DEFAULT_BOAT_ROI',
    'MENETHIL_THERAMORE_TAXI_PATH_ID',
    'MENETHIL_THERAMORE_TRANSPORT_ENTRY',
    'STORMWIND_AUBERDINE_TAXI_PATH_ID',
    'STORMWIND_AUBERDINE_TRANSPORT_ENTRY',
    'VALID_BOAT_DIRECTIONS',
    'BoatDockSpec',
    'BoatDockVisualDetector',
    'BoatRouteData',
    'BoatTransitPlan',
    'analyze_boat_dock_frame',
    'build_boat_transit_plan',
    'detect_boat_docked',
    'is_in_harbor_water',
    'is_on_boat_deck',
    'load_boat_route_data',
    'run_boat_transit',
    'validate_boat_route_data',
)
