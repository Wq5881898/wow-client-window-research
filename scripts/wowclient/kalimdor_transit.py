"""Reusable Lv42 Kalimdor Overland Transit Module (Theramore/Dustwallow -> Gadgetzan).

Pre-warms the complete user-specified transit corridor from Dustwallow Marsh /
Theramore Isle to Tanaris (Gadgetzan Flight Master Bera Stonehammer, HR-026):

  1. User-specified route composition:
     - `尘泥沼泽 战士优化36-38 / 入场路线 1` (43 pts, 1372.5 yd, max_slope=36.4 deg)
     - `尘泥沼泽到加基森 / 尘泥沼泽到加基森1` (90 pts, 5855.8 yd, `:8820` `kalimdor-mainland`)
     - Verified 3D `.mmap`+`.vmap` Gadgetzan North Gate -> Bera Stonehammer stand
       `(-7226.48, -3737.75, 8.41)` (NPC `(-7224.87, -3738.21, 8.484)`, TaxiNode 39).
     - Optional 3D lead-ins from Theramore Inn (`Janene`), Theramore FM (`Baldruc`),
       and `dustwallow-39-41-ooze` (rejoining `main_route[1]` without backtracking).
  2. The Great Lift (Thousand Needles, `zone_id=400`, `area_id=485`) dual-branch handler:
     - Normal descent branch: approaches top WP 38 `(-4663.76, -1852.02, 85.32)`,
       descends to valley floor (`Z <= -20.0`) alive -> seamlessly resumes post-lift
       waypoints (`WP 39+`).
     - Fall-death graveyard-revive branch: if the character falls off the lift and
       dies (`dead=True`), immediately releases spirit (`release_spirit_servo`) to
       `WorldSafeLocs` ID 39 (`Thousand Needles, The Great Lift`,
       `(-4656.00, -1765.00, -41.00)`, already on the valley floor!), executes
       **zero-chat pure-UI** Spirit Healer resurrection (`guid=40559`,
       `(-4642.00, -1778.00, -41.00)`), activates 10-minute Resurrection Sickness
       defensive mode (HR-035 forward-sprint + Frost Nova/Blink escape, never
       fighting equal-level mobs while sick), walks the verified 3D `.mmap`
       rejoin bypass straight to post-lift forward `WP 40`
       `(-4710.46, -1909.54, -44.69)` (strictly skipping the lift, zero
       backtracking), and continues to Gadgetzan Flight Master `Bera Stonehammer`.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Sequence
import urllib.request

from .constants import (
    HASH_STATIC_POPUP_BUTTON1,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_TANARIS,
    VK_SPACE,
    VK_W,
    ZONE_WORLD_MAP_BOUNDS,
    load_live_action_bar_config,
)
from .combat import NovaTracker, handle_ambush
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui
from .nav3d import (
    DEFAULT_EXCLUSIONS_PATH,
    DEFAULT_MAX_SLOPE_DEG,
    Detour3DNavigator,
    compute_max_uphill_slope,
    path_exclusion_hits,
    path_length_2d,
    rdp_simplify_3d,
)
from .navigation import (
    heading_to,
    is_submerged_or_drowning,
    surface_and_escape_water,
    turn_to,
    walk_to_waypoint,
    xy,
)
from .recovery import release_spirit_servo
from .route_library import RouteAlreadyExistsError, save_route
from .rotation import BlinkTracker
from .town import click_named_button
from .transit_guard import (
    is_resurrection_sickness_suspected,
    make_resilient_read,
    reanchor_transit_waypoint_monotonic,
    resilient_read,
)

try:
    from client_ambush_response import AmbushResponse
except ImportError:  # pragma: no cover - fallback when scripts/ not on sys.path
    from ..client_ambush_response import AmbushResponse  # type: ignore[no-redef]

try:
    from client_live_state import name_hash
except ImportError:  # pragma: no cover - fallback when scripts/ not on sys.path
    from ..client_live_state import name_hash  # type: ignore[no-redef]

try:
    from client_timed_key import TimedKey
except ImportError:  # pragma: no cover
    from ..client_timed_key import TimedKey  # type: ignore[no-redef]


KALIMDOR_MAP_ID: int = 1
DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH: Path = (
    Path(__file__).resolve().parent
    / 'routes'
    / 'theramore_to_gadgetzan_via_dustwallow_v1.json'
)

# Verified djb2-mod-65536 hashes (client_live_state.name_hash)
HASH_ZONE_BARRENS: int = 40915          # "The Barrens"
HASH_ZONE_THOUSAND_NEEDLES: int = 30955  # "Thousand Needles"
HASH_SPIRIT_HEALER: int = 50705         # "Spirit Healer"
HASH_GOSSIP_TITLE_BUTTON1: int = 9993   # "GossipTitleButton1"
HASH_BERA_STONEHAMMER: int = 58338      # "Bera Stonehammer"

# Verified WorldMapArea.dbc bounds: zone_hash -> (locLeft, locRight, locTop, locBottom)
KALIMDOR_TRANSIT_ZONE_BOUNDS: dict[int, tuple[float, float, float, float]] = {
    HASH_ZONE_DUSTWALLOW: (-974.9999, -6225.0000, -2033.3333, -5533.3330),
    HASH_ZONE_BARRENS: (2622.9165, -7510.4165, 1612.4999, -5143.7500),
    HASH_ZONE_THOUSAND_NEEDLES: (-433.3333, -4833.3330, -3966.6665, -6899.9995),
    HASH_ZONE_TANARIS: (-218.7500, -7118.7495, -5875.0000, -10475.0000),
}

KALIMDOR_TRANSIT_ZONE_XY_RATIO: dict[int, float] = {
    zh: abs(top - bottom) / max(1.0, abs(left - right))
    for zh, (left, right, top, bottom) in KALIMDOR_TRANSIT_ZONE_BOUNDS.items()
}

# Zero-chat Spirit Healer hover scan points (1920x1080 screen coordinates)
SPIRIT_HEALER_SCAN_POINTS: tuple[tuple[int, int], ...] = (
    (960, 440),
    (960, 380),
    (960, 500),
    (890, 440),
    (1030, 440),
    (890, 380),
    (1030, 380),
    (960, 320),
    (820, 440),
    (1100, 440),
)

# Zero-chat GossipTitleButton1 UIParent candidates ("Return me to life.")
# Covers 1-5 wrapped lines of Spirit Healer greeting text (strictly gated by GossipTitleButton1 hash).
SPIRIT_HEALER_GOSSIP_CANDIDATES: tuple[tuple[tuple[int, int], str], ...] = (
    ((101, 248), 'GossipTitleButton1'),
    ((101, 276), 'GossipTitleButton1'),
    ((101, 290), 'GossipTitleButton1'),
    ((101, 304), 'GossipTitleButton1'),
    ((101, 318), 'GossipTitleButton1'),
    ((101, 332), 'GossipTitleButton1'),
    ((101, 262), 'GossipTitleButton1'),
    ((101, 236), 'GossipTitleButton1'),
)

# StaticPopup1Button1 ("Accept" XP_LOSS / Resurrection Sickness confirmation).
# XP_LOSS is a 2-button popup (Accept + Cancel) with 4-5 wrapped warning lines, so Button1
# sits left of center (x~874 on 1920x1080) and lower (y~268..372 screen px). Strictly gated
# by `mouse_focus_hash == name_hash('StaticPopup1Button1')` so Cancel can never be clicked.
SPIRIT_HEALER_POPUP_SCREEN_CANDIDATES: tuple[tuple[int, int], ...] = (
    (874, 296),
    (874, 312),
    (874, 328),
    (874, 280),
    (874, 344),
    (874, 264),
    (874, 360),
    (874, 248),
    (874, 376),
    (874, 232),
    (960, 296),
    (960, 320),
    (960, 244),
)

RESURRECTION_SICKNESS_DURATION_S: float = 600.0
VALID_START_MODES: tuple[str, ...] = (
    'auto',
    'theramore_inn',
    'theramore_fm',
    'theramore_city',
    'entry_route_1',
    'dustwallow_ooze',
    'main_route',
    'post_lift',
)

# Verified Theramore Mage Tower base ramp-out fallback (theramore_fm_to_tower_v1.json WP 10 -> WP 9)
THERAMORE_MAGE_TOWER_EXIT_WAYPOINTS_WORLD: tuple[tuple[float, float, float], ...] = (
    (-3704.793, -4412.542, 14.85),
    (-3693.313, -4420.26, 13.3),
)


class _KalimdorTransitNav3D(Detour3DNavigator):
    """Detour3DNavigator supporting all 4 Kalimdor transit zones (incl. Barrens & Thousand Needles)."""

    def replan_unstuck_norm(
        self,
        cur_norm,
        goal_norm,
        zone_hash,
        *,
        max_slope_deg=None,
        epsilon_yd=2.0,
        extra_exclusions=None,
    ):
        if zone_hash in ZONE_WORLD_MAP_BOUNDS:
            return super().replan_unstuck_norm(
                cur_norm,
                goal_norm,
                zone_hash,
                max_slope_deg=max_slope_deg,
                epsilon_yd=epsilon_yd,
                extra_exclusions=extra_exclusions,
            )
        if zone_hash not in KALIMDOR_TRANSIT_ZONE_BOUNDS or not self.available():
            return dict(ok=False, reason='nav3d_unavailable', waypoints_norm=[])
        slope_limit = self.max_slope_deg if max_slope_deg is None else float(max_slope_deg)
        sx, sy = transit_norm_to_world(cur_norm[0], cur_norm[1], int(zone_hash))
        gx, gy = transit_norm_to_world(goal_norm[0], goal_norm[1], int(zone_hash))
        sz = self.estimate_ground_z(sx, sy, map_id=KALIMDOR_MAP_ID, thorough=True)
        gz = self.estimate_ground_z(gx, gy, map_id=KALIMDOR_MAP_ID, thorough=True)
        if sz is None or gz is None:
            return dict(ok=False, reason='z_unavailable', waypoints_norm=[])
        res = self.plan_path_world(
            (sx, sy, sz),
            (gx, gy, gz),
            map_id=KALIMDOR_MAP_ID,
            max_slope_deg=slope_limit,
            epsilon_yd=epsilon_yd,
            allow_lateral_bypass=True,
            extra_exclusions=extra_exclusions,
        )
        pts_world = res.get('waypoints_world') or []
        wps_norm = [
            world_to_transit_norm(wx, wy, int(zone_hash))
            for wx, wy, _wz in pts_world[1:]
        ]
        return dict(
            res,
            reason='direct_3d_replan' if (res.get('ok') and wps_norm) else 'no_path',
            waypoints_norm=wps_norm,
        )


def build_kalimdor_transit_nav3d(
    *,
    exclusions_path: str | Path | None = DEFAULT_EXCLUSIONS_PATH,
    tanaris_exclusions_path: str | Path | None = None,
    max_slope_deg: float = DEFAULT_MAX_SLOPE_DEG,
) -> Detour3DNavigator | None:
    """Build a 3D Detour navigator merged with `nav3d_exclusions.json` + `tanaris_vmap_exclusions.json`."""
    exclusions: list[dict[str, Any]] = []
    if exclusions_path:
        ep = Path(exclusions_path)
        if ep.is_file():
            try:
                exclusions.extend(json.loads(ep.read_text(encoding='utf-8')).get('exclusions', []))
            except Exception:
                pass
        tp = Path(tanaris_exclusions_path) if tanaris_exclusions_path else ep.with_name('tanaris_vmap_exclusions.json')
        if tp.is_file():
            try:
                exclusions.extend(json.loads(tp.read_text(encoding='utf-8')).get('exclusions', []))
            except Exception:
                pass
    nav = _KalimdorTransitNav3D(
        max_slope_deg=max_slope_deg,
        exclusions=exclusions,
    )
    return nav if nav.available() else None


@dataclass(frozen=True)
class GraveyardSpec:
    """Server-verified graveyard & Spirit Healer recovery specification."""

    key: str
    world_safe_loc_id: int
    zone_id: int
    zone_hash: int
    ghost_spawn_world_xyz: tuple[float, float, float]
    spirit_healer_guid: int
    spirit_healer_entry: int
    spirit_healer_world_xyz: tuple[float, float, float]
    spirit_healer_stand_world_xyz: tuple[float, float, float]
    rejoin_main_idx: int | None
    rejoin_combined_idx: int
    rejoin_world_xyz: tuple[float, float, float]
    gy_to_sh_waypoints_world: tuple[tuple[float, float, float], ...]
    sh_to_rejoin_waypoints_world: tuple[tuple[float, float, float], ...]
    never_backtracks_to_lift: bool = True


@dataclass(frozen=True)
class GreatLiftSpec:
    """The Great Lift (Thousand Needles, area 485) cliff/elevator geometry."""

    area_id: int
    zone_id: int
    zone_hash: int
    top_waypoint_main_idx: int
    top_waypoint_combined_idx: int
    top_world_xyz: tuple[float, float, float]
    bottom_waypoint_main_idx: int
    bottom_waypoint_combined_idx: int
    bottom_world_xyz: tuple[float, float, float]
    post_lift_rejoin_main_idx: int
    post_lift_rejoin_combined_idx: int
    post_lift_rejoin_world_xyz: tuple[float, float, float]
    drop_dz_yd: float
    edge_slope_deg: float
    top_plateau_z_threshold: float = 50.0
    valley_floor_z_threshold: float = -20.0


@dataclass(frozen=True)
class KalimdorTransitRouteData:
    """Loaded versioned Dustwallow/Theramore -> Gadgetzan transit route asset."""

    name: str
    map_id: int
    entry_route_1_world: tuple[tuple[float, float, float], ...]
    main_route_world: tuple[tuple[float, float, float], ...]
    gadgetzan_north_gate_to_bera_world: tuple[tuple[float, float, float], ...]
    combined_waypoints_world: tuple[tuple[float, float, float], ...]
    lead_in_theramore_inn_world: tuple[tuple[float, float, float], ...]
    lead_in_theramore_fm_world: tuple[tuple[float, float, float], ...]
    lead_in_dustwallow_ooze_world: tuple[tuple[float, float, float], ...]
    ooze_rejoin_combined_idx: int
    great_lift: GreatLiftSpec
    primary_graveyard: GraveyardSpec
    backup_graveyards: dict[str, GraveyardSpec]
    destination_npc_name: str
    destination_npc_world_xyz: tuple[float, float, float]
    destination_stand_world_xyz: tuple[float, float, float]
    raw_doc: dict[str, Any]


@dataclass(frozen=True)
class KalimdorTransitPlan:
    """Resolved execution plan for a specific start location / mode."""

    start_mode: str
    lead_in_waypoints_world: tuple[tuple[float, float, float], ...]
    spine_start_combined_idx: int
    combined_waypoints_world: tuple[tuple[float, float, float], ...]
    great_lift: GreatLiftSpec
    skip_great_lift: bool
    destination_stand_world_xyz: tuple[float, float, float]


def _tup3(pt: Sequence[float]) -> tuple[float, float, float]:
    return (float(pt[0]), float(pt[1]), float(pt[2]))


def _dist2d(a: Sequence[float], b: Sequence[float]) -> float:
    return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))


def world_to_transit_norm(world_x: float, world_y: float, zone_hash: int) -> tuple[float, float]:
    """Convert WoW world (X, Y) yards to normalized (pos_x, pos_y) across all 4 transit zones."""
    left, right, top, bottom = KALIMDOR_TRANSIT_ZONE_BOUNDS[int(zone_hash)]
    return (
        (float(world_y) - left) / (right - left),
        (float(world_x) - top) / (bottom - top),
    )


def transit_norm_to_world(pos_x: float, pos_y: float, zone_hash: int) -> tuple[float, float]:
    """Convert normalized (pos_x, pos_y) to WoW world (X, Y) yards across all 4 transit zones."""
    left, right, top, bottom = KALIMDOR_TRANSIT_ZONE_BOUNDS[int(zone_hash)]
    return (
        top + float(pos_y) * (bottom - top),
        left + float(pos_x) * (right - left),
    )


def state_to_world_xyz(state: dict[str, Any] | None) -> tuple[float, float, float | None] | None:
    """Extract `(wx, wy, wz_or_none)` from live telemetry (supports direct world_xyz or zone norm)."""
    if not state:
        return None
    if 'world_x' in state and 'world_y' in state:
        wx = float(state['world_x'])
        wy = float(state['world_y'])
        wz = float(state['world_z']) if state.get('world_z') is not None else None
        return (wx, wy, wz)
    zh = state.get('zone_hash')
    if zh in KALIMDOR_TRANSIT_ZONE_BOUNDS and 'pos_x' in state and 'pos_y' in state:
        wx, wy = transit_norm_to_world(float(state['pos_x']), float(state['pos_y']), int(zh))
        wz = float(state['world_z']) if state.get('world_z') is not None else None
        return (wx, wy, wz)
    return None


def detect_great_lift_drop_edge(
    waypoints_world: Sequence[Sequence[float]],
    *,
    min_drop_yd: float = 80.0,
    min_slope_deg: float = 60.0,
) -> dict[str, Any] | None:
    """Locate the steep downward elevator drop edge (The Great Lift) along a 3D polyline."""
    best: dict[str, Any] | None = None
    for idx in range(len(waypoints_world) - 1):
        p = waypoints_world[idx]
        q = waypoints_world[idx + 1]
        d2 = _dist2d(p, q)
        dz = float(q[2]) - float(p[2])
        if dz <= -abs(float(min_drop_yd)):
            slope = math.degrees(math.atan2(abs(dz), max(0.01, d2)))
            if slope >= float(min_slope_deg):
                cand = {
                    'edge_idx': idx,
                    'top_idx': idx,
                    'bottom_idx': idx + 1,
                    'top_xyz': _tup3(p),
                    'bottom_xyz': _tup3(q),
                    'd2d_yd': round(d2, 2),
                    'drop_dz_yd': round(dz, 2),
                    'slope_deg': round(slope, 1),
                }
                if best is None or abs(cand['drop_dz_yd']) > abs(best['drop_dz_yd']):
                    best = cand
    return best


def _parse_graveyard_spec(key: str, raw: dict[str, Any]) -> GraveyardSpec:
    sh_xyz = _tup3(raw['spirit_healer_world_xyz'])
    gy_xyz = _tup3(raw['ghost_spawn_world_xyz'])
    stand_xyz = _tup3(raw.get('spirit_healer_stand_world_xyz') or sh_xyz)
    gy_to_sh = tuple(_tup3(p) for p in (raw.get('gy_to_sh_waypoints_world') or [gy_xyz, stand_xyz]))
    sh_to_rejoin = tuple(_tup3(p) for p in raw['sh_to_rejoin_waypoints_world'])
    return GraveyardSpec(
        key=str(raw.get('key') or key),
        world_safe_loc_id=int(raw['world_safe_loc_id']),
        zone_id=int(raw['zone_id']),
        zone_hash=int(raw['zone_hash']),
        ghost_spawn_world_xyz=gy_xyz,
        spirit_healer_guid=int(raw['spirit_healer_guid']),
        spirit_healer_entry=int(raw.get('spirit_healer_entry', 6491)),
        spirit_healer_world_xyz=sh_xyz,
        spirit_healer_stand_world_xyz=stand_xyz,
        rejoin_main_idx=int(raw['rejoin_main_idx']) if raw.get('rejoin_main_idx') is not None else None,
        rejoin_combined_idx=int(raw['rejoin_combined_idx']),
        rejoin_world_xyz=_tup3(raw['rejoin_world_xyz']),
        gy_to_sh_waypoints_world=gy_to_sh,
        sh_to_rejoin_waypoints_world=sh_to_rejoin,
        never_backtracks_to_lift=bool(raw.get('never_backtracks_to_lift', True)),
    )


def load_theramore_to_gadgetzan_route(
    path: str | Path = DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH,
) -> KalimdorTransitRouteData:
    """Load the versioned Dustwallow/Theramore -> Gadgetzan transit route JSON."""
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    segs = raw['segments']
    gl = raw['great_lift']
    gys = raw['graveyards']
    dst = raw['destination_npc']

    great_lift = GreatLiftSpec(
        area_id=int(gl['area_id']),
        zone_id=int(gl['zone_id']),
        zone_hash=int(gl['zone_hash']),
        top_waypoint_main_idx=int(gl['top_waypoint_main_idx']),
        top_waypoint_combined_idx=int(gl['top_waypoint_combined_idx']),
        top_world_xyz=_tup3(gl['top_world_xyz']),
        bottom_waypoint_main_idx=int(gl['bottom_waypoint_main_idx']),
        bottom_waypoint_combined_idx=int(gl['bottom_waypoint_combined_idx']),
        bottom_world_xyz=_tup3(gl['bottom_world_xyz']),
        post_lift_rejoin_main_idx=int(gl['post_lift_rejoin_main_idx']),
        post_lift_rejoin_combined_idx=int(gl['post_lift_rejoin_combined_idx']),
        post_lift_rejoin_world_xyz=_tup3(gl['post_lift_rejoin_world_xyz']),
        drop_dz_yd=float(gl['drop_dz_yd']),
        edge_slope_deg=float(gl['edge_slope_deg']),
        top_plateau_z_threshold=float(gl.get('top_plateau_z_threshold', 50.0)),
        valley_floor_z_threshold=float(gl.get('valley_floor_z_threshold', -20.0)),
    )

    primary_gy = _parse_graveyard_spec('primary_great_lift', gys['primary_great_lift'])
    backup_gys = {
        k: _parse_graveyard_spec(k, v)
        for k, v in (gys.get('backups') or {}).items()
    }

    return KalimdorTransitRouteData(
        name=str(raw['name']),
        map_id=int(raw.get('map_id', KALIMDOR_MAP_ID)),
        entry_route_1_world=tuple(_tup3(p) for p in segs['entry_route_1_world']),
        main_route_world=tuple(_tup3(p) for p in segs['main_route_world']),
        gadgetzan_north_gate_to_bera_world=tuple(_tup3(p) for p in segs['gadgetzan_north_gate_to_bera_world']),
        combined_waypoints_world=tuple(_tup3(p) for p in raw['waypoints_world']),
        lead_in_theramore_inn_world=tuple(_tup3(p) for p in segs['lead_in_from_theramore_inn_world']),
        lead_in_theramore_fm_world=tuple(_tup3(p) for p in segs['lead_in_from_theramore_fm_world']),
        lead_in_dustwallow_ooze_world=tuple(_tup3(p) for p in segs['lead_in_from_dustwallow_ooze_world']),
        ooze_rejoin_combined_idx=int(segs['lead_in_from_dustwallow_ooze_rejoin_combined_idx']),
        great_lift=great_lift,
        primary_graveyard=primary_gy,
        backup_graveyards=backup_gys,
        destination_npc_name=str(dst['name']),
        destination_npc_world_xyz=_tup3(dst['world_xyz']),
        destination_stand_world_xyz=_tup3(dst['stand_world_xyz']),
        raw_doc=raw,
    )


def validate_theramore_to_gadgetzan_route(
    route_data: KalimdorTransitRouteData,
    *,
    max_slope_deg: float = DEFAULT_MAX_SLOPE_DEG,
    exclusions_path: str | Path | None = DEFAULT_EXCLUSIONS_PATH,
    tanaris_exclusions_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run offline 3D geometric & continuity validation over all route & recovery segments."""
    exclusions: list[dict[str, Any]] = []
    if exclusions_path:
        ep = Path(exclusions_path)
        if ep.is_file():
            exclusions.extend(json.loads(ep.read_text(encoding='utf-8')).get('exclusions', []))
        tp = Path(tanaris_exclusions_path) if tanaris_exclusions_path else ep.with_name('tanaris_vmap_exclusions.json')
        if tp.is_file():
            exclusions.extend(json.loads(tp.read_text(encoding='utf-8')).get('exclusions', []))

    errors: list[str] = []

    # 1. Entry route 1 slope check
    entry_slope, entry_bad = compute_max_uphill_slope(route_data.entry_route_1_world, max_slope_deg=max_slope_deg)
    if entry_bad:
        errors.append(f'entry_route_1 has {len(entry_bad)} bad slope edges (max={entry_slope})')

    # 2. Junction continuity (entry[-1] -> main[0])
    j_d2 = _dist2d(route_data.entry_route_1_world[-1], route_data.main_route_world[0])
    j_dz = abs(route_data.main_route_world[0][2] - route_data.entry_route_1_world[-1][2])
    if j_d2 > 5.0 or j_dz > 5.0:
        errors.append(f'entry->main junction gap too large: d2d={j_d2:.2f}, dz={j_dz:.2f}')

    # 3. Great Lift edge detection & pre/post lift slope audit
    detected_lift = detect_great_lift_drop_edge(route_data.main_route_world)
    if detected_lift is None:
        errors.append('great_lift drop edge not detected in main_route_world')
    elif (
        detected_lift['top_idx'] != route_data.great_lift.top_waypoint_main_idx
        or detected_lift['bottom_idx'] != route_data.great_lift.bottom_waypoint_main_idx
    ):
        errors.append(
            f'great_lift mismatch: detected={detected_lift["top_idx"]}->{detected_lift["bottom_idx"]}, '
            f'spec={route_data.great_lift.top_waypoint_main_idx}->{route_data.great_lift.bottom_waypoint_main_idx}'
        )

    pre_end = route_data.great_lift.top_waypoint_main_idx + 1
    post_start = route_data.great_lift.bottom_waypoint_main_idx
    pre_slope, pre_bad = compute_max_uphill_slope(route_data.main_route_world[:pre_end], max_slope_deg=max_slope_deg)
    post_slope, post_bad = compute_max_uphill_slope(route_data.main_route_world[post_start:], max_slope_deg=max_slope_deg)
    if pre_bad:
        errors.append(f'main_pre_lift has {len(pre_bad)} bad slope edges (max={pre_slope})')
    if post_bad:
        errors.append(f'main_post_lift has {len(post_bad)} bad slope edges (max={post_slope})')

    # 4. Gadgetzan North Gate -> Bera Stonehammer approach
    ng_slope, ng_bad = compute_max_uphill_slope(route_data.gadgetzan_north_gate_to_bera_world, max_slope_deg=max_slope_deg)
    ng_ex = path_exclusion_hits(route_data.gadgetzan_north_gate_to_bera_world, route_data.map_id, exclusions)
    end_to_bera = _dist2d(route_data.combined_waypoints_world[-1], route_data.destination_stand_world_xyz)
    if ng_bad:
        errors.append(f'gadgetzan_north_gate_to_bera has {len(ng_bad)} bad slope edges (max={ng_slope})')
    if ng_ex:
        errors.append(f'gadgetzan_north_gate_to_bera hit {len(ng_ex)} exclusions')
    if end_to_bera > 3.0:
        errors.append(f'combined endpoint is {end_to_bera:.2f} yd from Bera Stonehammer stand')

    # 5. Primary Great Lift graveyard recovery (must skip lift & have 0 bad edges / 0 exclusions)
    pgy = route_data.primary_graveyard
    gy_slope, gy_bad = compute_max_uphill_slope(pgy.sh_to_rejoin_waypoints_world, max_slope_deg=max_slope_deg)
    gy_ex = path_exclusion_hits(pgy.sh_to_rejoin_waypoints_world, route_data.map_id, exclusions)
    if gy_bad:
        errors.append(f'primary_graveyard sh_to_rejoin has {len(gy_bad)} bad slope edges (max={gy_slope})')
    if gy_ex:
        errors.append(f'primary_graveyard sh_to_rejoin hit {len(gy_ex)} exclusions')
    if pgy.rejoin_combined_idx <= route_data.great_lift.bottom_waypoint_combined_idx:
        errors.append(
            f'primary_graveyard rejoin_combined_idx={pgy.rejoin_combined_idx} must be strictly after '
            f'great_lift bottom ({route_data.great_lift.bottom_waypoint_combined_idx})'
        )
    if pgy.ghost_spawn_world_xyz[2] > route_data.great_lift.valley_floor_z_threshold:
        errors.append(f'primary_graveyard Z={pgy.ghost_spawn_world_xyz[2]} is not on valley floor')

    # 6. Backup graveyards
    for bkey, bgy in route_data.backup_graveyards.items():
        bslope, bbad = compute_max_uphill_slope(bgy.sh_to_rejoin_waypoints_world, max_slope_deg=max_slope_deg)
        bex = path_exclusion_hits(bgy.sh_to_rejoin_waypoints_world, route_data.map_id, exclusions)
        if bbad:
            errors.append(f'backup graveyard {bkey} has {len(bbad)} bad slope edges (max={bslope})')
        if bex:
            errors.append(f'backup graveyard {bkey} hit {len(bex)} exclusions')
        if bgy.rejoin_combined_idx <= route_data.great_lift.bottom_waypoint_combined_idx:
            errors.append(f'backup graveyard {bkey} rejoin_combined_idx={bgy.rejoin_combined_idx} backtracks to lift')

    # 7. Lead-ins
    for lname, lpts in (
        ('theramore_inn', route_data.lead_in_theramore_inn_world),
        ('theramore_fm', route_data.lead_in_theramore_fm_world),
        ('dustwallow_ooze', route_data.lead_in_dustwallow_ooze_world),
    ):
        lslope, lbad = compute_max_uphill_slope(lpts, max_slope_deg=max_slope_deg)
        if lbad:
            errors.append(f'lead_in {lname} has {len(lbad)} bad slope edges (max={lslope})')

    return {
        'ok': len(errors) == 0,
        'errors': errors,
        'entry_max_slope_deg': entry_slope,
        'junction_d2d_yd': round(j_d2, 2),
        'junction_dz_yd': round(j_dz, 2),
        'main_pre_lift_max_slope_deg': pre_slope,
        'main_post_lift_max_slope_deg': post_slope,
        'detected_great_lift': detected_lift,
        'gadgetzan_approach_max_slope_deg': ng_slope,
        'gadgetzan_approach_exclusion_hits': len(ng_ex),
        'primary_gy_rejoin_max_slope_deg': gy_slope,
        'primary_gy_rejoin_exclusion_hits': len(gy_ex),
        'combined_waypoint_count': len(route_data.combined_waypoints_world),
        'combined_length_yd': round(path_length_2d(route_data.combined_waypoints_world), 2),
    }


def _is_in_theramore_city(px: float, py: float) -> bool:
    """Return True if `(px, py)` lies inside Theramore Isle / city walls (south-east of West Gate bridge)."""
    return -3920.0 <= float(px) <= -3540.0 and -4650.0 <= float(py) <= -4370.0


def _plan_theramore_city_lead_in(
    route_data: KalimdorTransitRouteData,
    start_pos_world: Sequence[float] | None,
    *,
    nav3d: Detour3DNavigator | None = None,
    epsilon_yd: float = 0.8,
) -> tuple[tuple[float, float, float], ...]:
    """Build a collision-free 3D Detour + West Gate highway lead-in from inside Theramore to `entry_route_1[0]`."""
    hwy = route_data.lead_in_theramore_fm_world
    if not hwy:
        return (route_data.entry_route_1_world[0],)
    if start_pos_world is None:
        return hwy

    px, py = float(start_pos_world[0]), float(start_pos_world[1])
    pz = float(start_pos_world[2]) if len(start_pos_world) >= 3 and start_pos_world[2] is not None else None
    entry0 = route_data.entry_route_1_world[0]

    nav = nav3d if nav3d is not None else build_kalimdor_transit_nav3d()
    if nav is not None and getattr(nav, 'available', lambda: False)():
        z_candidates: list[float] = []
        est_z = nav.estimate_ground_z(px, py, map_id=KALIMDOR_MAP_ID, thorough=True)
        if est_z is not None:
            z_candidates.append(float(est_z))
        if pz is not None and all(abs(pz - z) > 0.5 for z in z_candidates):
            z_candidates.append(pz)
        if not z_candidates:
            z_candidates.append(13.0)

        # 1) Fast direct 3D Detour (`allow_lateral_bypass=False`) onto verified West Gate highway spine
        #    (inside Theramore walls, exiting via West Gate highway avoids city wall detours and runs in <1s).
        lo_anchor = min(10, max(0, len(hwy) - 2))
        hi_anchor = min(len(hwy) - 1, 17)
        anchor_indices = sorted(
            range(lo_anchor, max(lo_anchor + 1, hi_anchor)),
            key=lambda i: _dist2d((px, py), hwy[i]),
        )
        for a_idx in anchor_indices[:4]:
            anchor = hwy[a_idx]
            for z in z_candidates[:1]:
                seg = nav.plan_path_world(
                    (px, py, z),
                    anchor,
                    map_id=KALIMDOR_MAP_ID,
                    epsilon_yd=epsilon_yd,
                    allow_lateral_bypass=False,
                )
                if (
                    seg.get('ok')
                    and seg.get('waypoints_world')
                    and not seg.get('bad_edge_count')
                    and not seg.get('exclusion_hits')
                ):
                    stitched = [_tup3(p) for p in seg['waypoints_world']] + [_tup3(p) for p in hwy[a_idx + 1:]]
                    _, bad_edges = compute_max_uphill_slope(stitched)
                    if not bad_edges:
                        return tuple(stitched)

        # 2) Direct 3D Detour to `entry_route_1[0]` if already outside/at the gate archway
        for z in z_candidates[:1]:
            direct = nav.plan_path_world(
                (px, py, z),
                entry0,
                map_id=KALIMDOR_MAP_ID,
                epsilon_yd=epsilon_yd,
                allow_lateral_bypass=False,
            )
            if (
                direct.get('ok')
                and direct.get('waypoints_world')
                and not direct.get('bad_edge_count')
                and not direct.get('exclusion_hits')
                and path_length_2d(direct['waypoints_world']) <= 260.0
            ):
                return tuple(_tup3(p) for p in direct['waypoints_world'])

    # Deterministic fallback when offline without .mmap: route through verified West Gate highway spine
    if _dist2d((px, py), (-3711.128, -4405.612)) <= 35.0 and len(hwy) > 14:
        return tuple(THERAMORE_MAGE_TOWER_EXIT_WAYPOINTS_WORLD) + tuple(hwy[14:])
    gate_cap = min(len(hwy) - 1, 17)
    near_idx = min(range(gate_cap), key=lambda i: _dist2d((px, py), hwy[i]))
    return tuple(hwy[near_idx:])


def select_start_mode_and_plan(
    route_data: KalimdorTransitRouteData,
    *,
    start_pos_world: Sequence[float] | None = None,
    start_mode: str = 'auto',
    nav3d: Detour3DNavigator | None = None,
) -> KalimdorTransitPlan:
    """Resolve the optimal lead-in + spine starting index for Theramore (Inn/FM/Tower/City) / Ooze / mid-route."""
    mode = str(start_mode or 'auto').strip().lower()
    if mode not in VALID_START_MODES:
        raise ValueError(f'Unknown start_mode {mode!r}; valid={VALID_START_MODES}')

    if mode == 'auto' and start_pos_world is not None:
        px, py = float(start_pos_world[0]), float(start_pos_world[1])
        pz = float(start_pos_world[2]) if len(start_pos_world) >= 3 and start_pos_world[2] is not None else None
        # Already down in Thousand Needles valley floor or Tanaris -> post-lift!
        if px <= -4670.0 and (pz is None or pz <= route_data.great_lift.valley_floor_z_threshold or px <= -5000.0):
            mode = 'post_lift'
        elif _dist2d((px, py), route_data.lead_in_theramore_inn_world[0]) <= 45.0:
            mode = 'theramore_inn'
        elif _dist2d((px, py), route_data.lead_in_theramore_fm_world[0]) <= 120.0:
            mode = 'theramore_fm'
        elif _is_in_theramore_city(px, py):
            mode = 'theramore_city'
        elif _dist2d((px, py), route_data.lead_in_dustwallow_ooze_world[0]) <= 260.0 or (
            -4050.0 <= px <= -3750.0 and -3900.0 <= py <= -3550.0
        ):
            mode = 'dustwallow_ooze'
        else:
            # Snap to nearest waypoint along combined spine
            nearest = min(
                range(len(route_data.combined_waypoints_world)),
                key=lambda i: _dist2d((px, py), route_data.combined_waypoints_world[i]),
            )
            mode = 'post_lift' if nearest >= route_data.great_lift.bottom_waypoint_combined_idx else 'main_route'
    elif mode == 'auto':
        mode = 'entry_route_1'

    if mode == 'theramore_inn':
        return KalimdorTransitPlan(
            start_mode=mode,
            lead_in_waypoints_world=route_data.lead_in_theramore_inn_world,
            spine_start_combined_idx=0,
            combined_waypoints_world=route_data.combined_waypoints_world,
            great_lift=route_data.great_lift,
            skip_great_lift=False,
            destination_stand_world_xyz=route_data.destination_stand_world_xyz,
        )
    if mode == 'theramore_fm':
        return KalimdorTransitPlan(
            start_mode=mode,
            lead_in_waypoints_world=route_data.lead_in_theramore_fm_world,
            spine_start_combined_idx=0,
            combined_waypoints_world=route_data.combined_waypoints_world,
            great_lift=route_data.great_lift,
            skip_great_lift=False,
            destination_stand_world_xyz=route_data.destination_stand_world_xyz,
        )
    if mode == 'theramore_city':
        lead = _plan_theramore_city_lead_in(
            route_data,
            start_pos_world,
            nav3d=nav3d,
            epsilon_yd=0.8,
        )
        return KalimdorTransitPlan(
            start_mode=mode,
            lead_in_waypoints_world=lead,
            spine_start_combined_idx=0,
            combined_waypoints_world=route_data.combined_waypoints_world,
            great_lift=route_data.great_lift,
            skip_great_lift=False,
            destination_stand_world_xyz=route_data.destination_stand_world_xyz,
        )
    if mode == 'dustwallow_ooze':
        lead = route_data.lead_in_dustwallow_ooze_world
        if start_pos_world is not None:
            near_lead = min(range(len(lead)), key=lambda i: _dist2d(start_pos_world, lead[i]))
            lead = lead[near_lead:]
        return KalimdorTransitPlan(
            start_mode=mode,
            lead_in_waypoints_world=lead,
            spine_start_combined_idx=route_data.ooze_rejoin_combined_idx,
            combined_waypoints_world=route_data.combined_waypoints_world,
            great_lift=route_data.great_lift,
            skip_great_lift=False,
            destination_stand_world_xyz=route_data.destination_stand_world_xyz,
        )
    if mode == 'post_lift':
        lo = route_data.great_lift.bottom_waypoint_combined_idx
        start_idx = lo
        if start_pos_world is not None:
            start_idx = min(
                range(lo, len(route_data.combined_waypoints_world)),
                key=lambda i: _dist2d(start_pos_world, route_data.combined_waypoints_world[i]),
            )
        return KalimdorTransitPlan(
            start_mode=mode,
            lead_in_waypoints_world=(),
            spine_start_combined_idx=start_idx,
            combined_waypoints_world=route_data.combined_waypoints_world,
            great_lift=route_data.great_lift,
            skip_great_lift=True,
            destination_stand_world_xyz=route_data.destination_stand_world_xyz,
        )
    if mode == 'main_route':
        start_idx = len(route_data.entry_route_1_world)
        if start_pos_world is not None:
            start_idx = min(
                range(len(route_data.combined_waypoints_world)),
                key=lambda i: _dist2d(start_pos_world, route_data.combined_waypoints_world[i]),
            )
        return KalimdorTransitPlan(
            start_mode=mode,
            lead_in_waypoints_world=(),
            spine_start_combined_idx=start_idx,
            combined_waypoints_world=route_data.combined_waypoints_world,
            great_lift=route_data.great_lift,
            skip_great_lift=(start_idx >= route_data.great_lift.bottom_waypoint_combined_idx),
            destination_stand_world_xyz=route_data.destination_stand_world_xyz,
        )
    # Default: entry_route_1
    start_idx = 0
    if start_pos_world is not None:
        start_idx = min(
            range(len(route_data.entry_route_1_world)),
            key=lambda i: _dist2d(start_pos_world, route_data.entry_route_1_world[i]),
        )
    return KalimdorTransitPlan(
        start_mode='entry_route_1',
        lead_in_waypoints_world=(),
        spine_start_combined_idx=start_idx,
        combined_waypoints_world=route_data.combined_waypoints_world,
        great_lift=route_data.great_lift,
        skip_great_lift=False,
        destination_stand_world_xyz=route_data.destination_stand_world_xyz,
    )


def select_graveyard_recovery_plan(
    route_data: KalimdorTransitRouteData,
    ghost_pos_world: Sequence[float] | None,
    *,
    zone_hash: int | None = None,
    min_rejoin_combined_idx: int | None = None,
) -> GraveyardSpec:
    """Select the matching server-verified graveyard & strictly-forward post-lift rejoin spec."""
    candidates: list[GraveyardSpec] = [route_data.primary_graveyard, *route_data.backup_graveyards.values()]
    if ghost_pos_world is None:
        return route_data.primary_graveyard

    best = min(
        candidates,
        key=lambda gy: min(
            _dist2d(ghost_pos_world, gy.ghost_spawn_world_xyz),
            _dist2d(ghost_pos_world, gy.spirit_healer_world_xyz),
        ),
    )
    # If min_rejoin_combined_idx is provided, ensure we never regress backwards on the spine.
    if min_rejoin_combined_idx is not None and best.rejoin_combined_idx < int(min_rejoin_combined_idx):
        # Keep the graveyard where the ghost actually spawned, but ensure rejoin index is monotonic
        # by advancing only when the caller tracks monotonic index on the spine.
        return best
    return best


def _infer_transit_zone_hash(wp: Sequence[float]) -> int:
    """Infer the most likely Kalimdor transit zone_hash for a world `(wx, wy, ...)` point."""
    wx, wy = float(wp[0]), float(wp[1])
    if wx <= -6680.0:
        return HASH_ZONE_TANARIS
    if wx <= -4610.0:
        return HASH_ZONE_THOUSAND_NEEDLES
    if wy >= -2400.0:
        return HASH_ZONE_BARRENS
    return HASH_ZONE_DUSTWALLOW


def _collect_same_zone_downstream_goals(
    wp: Sequence[float],
    following_waypoints_world: Sequence[Sequence[float]],
    zone_hash: int,
    *,
    max_goals: int = 3,
) -> tuple[tuple[float, float], ...]:
    """Return up to `max_goals` upcoming same-zone waypoints in normalized zone coordinates."""
    goals: list[tuple[float, float]] = []
    prev_z = float(wp[2]) if len(wp) >= 3 and wp[2] is not None else None
    for cand in following_waypoints_world:
        if len(goals) >= int(max_goals):
            break
        cz = float(cand[2]) if len(cand) >= 3 and cand[2] is not None else None
        # Do not project downstream across steep vertical drops (e.g., Great Lift)
        if prev_z is not None and cz is not None and abs(cz - prev_z) > 40.0:
            break
        if _infer_transit_zone_hash(cand) != int(zone_hash):
            break
        nx, ny = world_to_transit_norm(cand[0], cand[1], zone_hash)
        if not (-0.05 <= nx <= 1.05 and -0.05 <= ny <= 1.05):
            break
        goals.append((nx, ny))
        prev_z = cz
    return tuple(goals)


def _walk_world_waypoints(
    runtime,
    waypoints_world: Sequence[Sequence[float]],
    *,
    read_fn: Callable[[], dict[str, Any]],
    stop_on_dead: bool = True,
    stop_on_combat: bool = True,
    stop_on_z_below: float | None = None,
    arrival_yd: float = 8.0,
    timeout_s: float = 45.0,
    nav3d: Detour3DNavigator | None = None,
    use_nav3d: bool = True,
    downstream_waypoints_world: Sequence[Sequence[float]] = (),
    walk_step_fn: Callable[..., dict[str, Any]] | None = None,
    lease_type=TimedKey,
) -> dict[str, Any]:
    """Walk a sequence of 3D world waypoints across Kalimdor zone boundaries.

    Supports an injectable `walk_step_fn(runtime, target_world_xyz, state, ...)` for
    deterministic offline unit tests, while defaulting to `walk_to_waypoint` using
    zone-matched DBC bounds (`KALIMDOR_TRANSIT_ZONE_BOUNDS`), 3D Detour stall
    re-planning (`nav3d`), continuous run + live steering, and HR-031 water surfacing.
    """
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    is_ghost = not bool(stop_on_dead)
    eff_nav3d: Detour3DNavigator | None = None
    if walk_step_fn is None and use_nav3d and not is_ghost:
        if nav3d is not None:
            eff_nav3d = nav3d if getattr(nav3d, 'available', lambda: True)() else None
        else:
            eff_nav3d = build_kalimdor_transit_nav3d()

    reached = 0
    last_state = read_fn()
    for idx, wp in enumerate(waypoints_world):
        if not getattr(runtime, 'running', True):
            return dict(ok=False, reason='interrupted', reached=reached, index=idx, state=last_state)
        last_state = read_fn()
        if stop_on_dead and last_state.get('dead'):
            return dict(ok=False, reason='dead', reached=reached, index=idx, state=last_state)
        if stop_on_combat and last_state.get('combat'):
            return dict(ok=False, reason='combat', reached=reached, index=idx, state=last_state)
        pos = state_to_world_xyz(last_state)
        if stop_on_z_below is not None and pos is not None and pos[2] is not None and pos[2] <= stop_on_z_below:
            return dict(ok=True, reason='z_threshold_reached', reached=reached, index=idx, state=last_state)

        if walk_step_fn is not None:
            res = walk_step_fn(runtime, _tup3(wp), last_state, arrival_yd=arrival_yd)
            last_state = res.get('state') or read_fn()
            if res.get('dead') or (stop_on_dead and last_state.get('dead')):
                return dict(ok=False, reason='dead', reached=reached, index=idx, state=last_state)
            if res.get('combat') or (stop_on_combat and last_state.get('combat')):
                return dict(ok=False, reason='combat', reached=reached, index=idx, state=last_state)
            if not res.get('ok', True):
                return dict(ok=False, reason=str(res.get('reason') or 'walk_failed'), reached=reached, index=idx, state=last_state)
            reached += 1
            pos_after = state_to_world_xyz(last_state)
            if stop_on_z_below is not None and pos_after is not None and pos_after[2] is not None and pos_after[2] <= stop_on_z_below:
                return dict(ok=True, reason='z_threshold_reached', reached=reached, index=idx, state=last_state)
            continue

        # Live zone-aware walk_to_waypoint dispatch (re-projects cleanly across zone boundaries)
        following_wps = tuple(waypoints_world[idx + 1:]) + tuple(downstream_waypoints_world)
        wp_done = False
        for _zone_hop in range(3):
            zh_raw = last_state.get('zone_hash')
            zh = int(zh_raw) if zh_raw in KALIMDOR_TRANSIT_ZONE_BOUNDS else _infer_transit_zone_hash(wp)
            target_norm = world_to_transit_norm(wp[0], wp[1], zh)
            left, right, top, bottom = KALIMDOR_TRANSIT_ZONE_BOUNDS[zh]
            map_h = max(1.0, abs(top - bottom))
            tol_norm = max(0.0020, float(arrival_yd) / map_h)
            xy_ratio = KALIMDOR_TRANSIT_ZONE_XY_RATIO[zh]
            downstream_goals = _collect_same_zone_downstream_goals(wp, following_wps, zh, max_goals=3)

            def _allowed(s: dict[str, Any]) -> bool:
                if not getattr(runtime, 'running', True):
                    return False
                if stop_on_dead and s.get('dead'):
                    return False
                if stop_on_combat and s.get('combat'):
                    return False
                if s.get('chat_open') or s.get('game_menu'):
                    return False
                return True

            def _stop_if(s: dict[str, Any], _zh: int = zh) -> bool:
                if stop_on_dead and s.get('dead'):
                    return True
                if stop_on_combat and s.get('combat'):
                    return True
                if stop_on_z_below is not None:
                    p = state_to_world_xyz(s)
                    if p is not None and p[2] is not None and p[2] <= stop_on_z_below:
                        return True
                cur_zh = s.get('zone_hash')
                if cur_zh in KALIMDOR_TRANSIT_ZONE_BOUNDS and int(cur_zh) != _zh:
                    return True
                return False

            # HR-031 wading/swim surfacing protection (e.g. entry_route_1 shallow water)
            if not is_ghost and is_submerged_or_drowning(last_state):
                surf_rec = surface_and_escape_water(
                    last_state,
                    read=read_fn,
                    send=runtime.send_key,
                    allowed=_allowed,
                    nav3d=None,
                    zone_hash=zh,
                    xy_ratio=xy_ratio,
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                last_state = surf_rec.get('state') or read_fn()
                if stop_on_dead and last_state.get('dead'):
                    return dict(ok=False, reason='dead', reached=reached, index=idx, state=last_state)
                if stop_on_combat and last_state.get('combat'):
                    return dict(ok=False, reason='combat', reached=reached, index=idx, state=last_state)

            cur_pos_w = state_to_world_xyz(last_state)
            leg_dist_yd = _dist2d(cur_pos_w, wp) if cur_pos_w is not None else 0.0
            eff_timeout_s = max(float(timeout_s), leg_dist_yd / 4.5 + 25.0)

            wres = walk_to_waypoint(
                target_norm,
                last_state,
                read=read_fn,
                send=runtime.send_key,
                allowed=_allowed,
                arrival_radius=tol_norm,
                detour_strafe=True,
                continuous_run=True,
                steer_while_running=True,
                nav3d=eff_nav3d,
                zone_hash=zh,
                timeout=eff_timeout_s,
                xy_ratio=xy_ratio,
                ghost=is_ghost,
                stop_if=_stop_if,
                downstream_goals=downstream_goals,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            if hasattr(wres, 'state'):
                last_state = wres.state or read_fn()
                w_reached = bool(wres.reached)
                w_reason = str(wres.reason or 'walk_failed')
            else:
                last_state = (wres.get('state') if isinstance(wres, dict) else None) or read_fn()
                w_reason = str((wres.get('reason') or wres.get('result') or 'walk_failed') if isinstance(wres, dict) else 'walk_failed')
                w_reached = bool(wres.get('reached', w_reason in ('arrived', 'ok', 'detour_advanced_to_downstream'))) if isinstance(wres, dict) else False

            if not is_ghost and is_submerged_or_drowning(last_state):
                surf_rec = surface_and_escape_water(
                    last_state,
                    read=read_fn,
                    send=runtime.send_key,
                    allowed=_allowed,
                    nav3d=None,
                    zone_hash=zh,
                    xy_ratio=xy_ratio,
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                last_state = surf_rec.get('state') or read_fn()

            if stop_on_dead and last_state.get('dead'):
                return dict(ok=False, reason='dead', reached=reached, index=idx, state=last_state)
            if stop_on_combat and last_state.get('combat'):
                return dict(ok=False, reason='combat', reached=reached, index=idx, state=last_state)
            pos_after = state_to_world_xyz(last_state)
            if stop_on_z_below is not None and pos_after is not None and pos_after[2] is not None and pos_after[2] <= stop_on_z_below:
                return dict(ok=True, reason='z_threshold_reached', reached=reached + (1 if w_reached else 0), index=idx, state=last_state)

            new_zh = last_state.get('zone_hash')
            if w_reason == 'stop_condition' and new_zh in KALIMDOR_TRANSIT_ZONE_BOUNDS and int(new_zh) != zh:
                continue

            if w_reached and w_reason != 'stop_condition':
                reached += 1
                wp_done = True
                break

            return dict(ok=False, reason=w_reason, reached=reached, index=idx, state=last_state)

        if not wp_done:
            return dict(ok=False, reason='zone_reprojection_exhausted', reached=reached, index=idx, state=last_state)

    return dict(ok=True, reason='completed', reached=reached, index=len(waypoints_world), state=last_state)


def _default_hover_interact_spirit_healer(
    runtime,
    gy: GraveyardSpec,
    state: dict[str, Any],
    *,
    read_fn: Callable[[], dict[str, Any]] | None = None,
    scan_budget_s: float = 12.0,
    lease_type=TimedKey,
) -> dict[str, Any]:
    """Default zero-chat Spirit Healer hover + right-click interaction using closed-loop cursor servo."""
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    reader = read_fn or make_resilient_read(runtime, allow_ui_open=True)

    # Turn ghost to face Spirit Healer before hover-scanning
    pos_now = state_to_world_xyz(state)
    zh = int(state.get('zone_hash') or gy.zone_hash)
    if pos_now is not None and zh in KALIMDOR_TRANSIT_ZONE_BOUNDS:
        cur_norm = world_to_transit_norm(pos_now[0], pos_now[1], zh)
        sh_norm = world_to_transit_norm(
            gy.spirit_healer_world_xyz[0],
            gy.spirit_healer_world_xyz[1],
            zh,
        )
        face_h = heading_to(cur_norm, sh_norm, KALIMDOR_TRANSIT_ZONE_XY_RATIO[zh])
        turn_to(
            face_h,
            state,
            read=reader,
            send=runtime.send_key,
            allowed=lambda s: bool(getattr(runtime, 'running', True)) and not s.get('chat_open') and not s.get('game_menu'),
            tolerance=0.16,
            timeout=2.5,
            clock=clock,
            lease_type=lease_type,
        )
        state = reader()

    def _hovered_sh(s: dict[str, Any]) -> bool:
        return bool(
            s.get('cursor_name_hash') == HASH_SPIRIT_HEALER
            or s.get('npc_name_hash') == HASH_SPIRIT_HEALER
            or s.get('mouseover_exists')
        )

    deadline = clock() + float(scan_budget_s)
    attempts = []
    interacted = False
    for sx, sy in SPIRIT_HEALER_SCAN_POINTS:
        rem = deadline - clock()
        if not getattr(runtime, 'running', True) or rem <= 0.3:
            break
        click_res = aim_and_click(
            screen_to_raw_ui(sx, sy),
            read=reader,
            move_rel=runtime.move_mouse_rel,
            click=lambda: runtime.click_mouse('right', hold_s=0.05),
            active=lambda: bool(getattr(runtime, 'running', True)) and runtime.can_send_input(),
            focus_check=_hovered_sh,
            tolerance=14.0,
            max_steps=28,
            budget=min(2.2, rem),
            strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
            clock=clock,
            sleep=sleep,
        )
        attempts.append(dict(point=[sx, sy], ok=click_res.ok, clicked=click_res.clicked, reason=click_res.reason))
        if click_res.ok:
            sleep(0.45)
            state = reader()
            interacted = True
            break
    return dict(ok=interacted, attempts=attempts, state=state)


def resurrect_at_spirit_healer_ui(
    runtime,
    route_data: KalimdorTransitRouteData,
    *,
    baseline_max_health: int | None = None,
    wait_alive_s: float = 12.0,
    scan_budget_s: float = 12.0,
    release_fn: Callable[..., dict[str, Any]] = release_spirit_servo,
    walk_step_fn: Callable[..., dict[str, Any]] | None = None,
    click_button_fn: Callable[..., dict[str, Any]] = click_named_button,
    hover_interact_fn: Callable[..., dict[str, Any]] | None = None,
    lease_type=TimedKey,
) -> dict[str, Any]:
    """Zero-chat pure-UI Spirit Healer resurrection at the graveyard.

    Steps (ZERO chat commands):
      1. If dead & unreleased, call `release_spirit_servo(runtime)` to teleport to graveyard.
      2. Identify the active graveyard (`WorldSafeLocs` ID 39 Great Lift GY by default)
         and walk the ghost to the Spirit Healer stand point (`(-4645, -1775, -42.09)`).
      3. Face the Spirit Healer and hover-scan with closed-loop cursor servo until
         `cursor_name_hash == HASH_SPIRIT_HEALER (50705)` or `mouseover_exists`, then
         right-click to open Spirit Healer dialog.
      4. Click `GossipTitleButton1` (`allow_ghost=True`) if gossip opened, then click
         `StaticPopup1Button1` (`allow_ghost=True`, "Accept" XP_LOSS / Resurrection Sickness).
      5. Confirm `not state['dead']` and return Resurrection Sickness metadata (600s window)
         plus the strictly-forward post-lift 3D rejoin plan.
    """
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    reader = make_resilient_read(runtime, allow_ui_open=True)

    state = reader()
    if not state.get('dead'):
        return dict(
            ok=True,
            result='already_alive',
            zero_chat=True,
            resurrection_sickness_active=False,
            sickness_until_mono=None,
            graveyard=None,
            state=state,
        )

    release_receipt = None
    if not (state.get('corpse_exists') and int(state.get('health') or 0) >= 1):
        release_receipt = release_fn(runtime)
        state = release_receipt.get('state') or reader()
        if not state.get('dead'):
            return dict(
                ok=True,
                result='alive_after_release_check',
                zero_chat=True,
                release=release_receipt,
                resurrection_sickness_active=False,
                sickness_until_mono=None,
                graveyard=None,
                state=state,
            )
        if release_receipt.get('result') not in ('released_to_graveyard', 'already_released_ghost'):
            return dict(
                ok=False,
                result='release_failed',
                zero_chat=True,
                release=release_receipt,
                resurrection_sickness_active=False,
                sickness_until_mono=None,
                graveyard=None,
                state=state,
            )

    ghost_xyz = state_to_world_xyz(state)
    gy = select_graveyard_recovery_plan(
        route_data,
        ghost_xyz,
        zone_hash=state.get('zone_hash'),
    )

    # Walk ghost right up to the Spirit Healer (<=4.5 yd interact range; nav3d disabled in ghost state)
    walk_to_sh_rec = None
    if ghost_xyz is None or _dist2d(ghost_xyz, gy.spirit_healer_world_xyz) > 4.5:
        sh_walk_wps = tuple(gy.gy_to_sh_waypoints_world) + (gy.spirit_healer_world_xyz,)
        walk_to_sh_rec = _walk_world_waypoints(
            runtime,
            sh_walk_wps,
            read_fn=reader,
            stop_on_dead=False,
            stop_on_combat=False,
            arrival_yd=3.2,
            use_nav3d=False,
            walk_step_fn=walk_step_fn,
            lease_type=lease_type,
        )
        state = walk_to_sh_rec.get('state') or reader()
        if not state.get('dead'):
            return dict(
                ok=True,
                result='already_alive_at_sh',
                zero_chat=True,
                release=release_receipt,
                graveyard=gy,
                resurrection_sickness_active=False,
                sickness_until_mono=None,
                state=state,
            )

    # Interact with Spirit Healer via zero-chat pure UI hover + right-click
    # (Skip hover re-interact if StaticPopup1Button1 is already open & focused on screen.)
    interact_rec: dict[str, Any]
    if state.get('mouse_focus_hash') == HASH_STATIC_POPUP_BUTTON1:
        interact_rec = dict(ok=True, reason='popup_already_focused', state=state)
    elif hover_interact_fn is not None:
        interact_rec = hover_interact_fn(runtime, gy, state)
        state = interact_rec.get('state') or reader()
    else:
        interact_rec = _default_hover_interact_spirit_healer(
            runtime,
            gy,
            state,
            read_fn=reader,
            scan_budget_s=scan_budget_s,
            lease_type=lease_type,
        )
        state = interact_rec.get('state') or reader()

    if not interact_rec.get('ok'):
        return dict(
            ok=False,
            result='spirit_healer_interact_failed',
            zero_chat=True,
            release=release_receipt,
            walk_to_sh=walk_to_sh_rec,
            interact=interact_rec,
            graveyard=gy,
            resurrection_sickness_active=False,
            sickness_until_mono=None,
            state=state,
        )

    # Step 4a: Click GossipTitleButton1 ("Return me to life.") unless StaticPopup1 is already focused
    gossip_click_rec = None
    if state.get('dead') and state.get('mouse_focus_hash') != HASH_STATIC_POPUP_BUTTON1:
        for cand_xy, btn_name in SPIRIT_HEALER_GOSSIP_CANDIDATES:
            res = click_button_fn(
                runtime,
                cand_xy,
                btn_name,
                coord_space='uiparent',
                budget=1.8,
                allow_ghost=True,
            )
            gossip_click_rec = res
            if res.get('ok'):
                sleep(0.40)
                state = reader()
                break

    # Step 4b: Click StaticPopup1Button1 ("Accept") up to 3 rounds.
    # In WoW 3.3.5a (Lv11+), Spirit Healer opens TWO sequential StaticPopup1 confirmations:
    #   Popup 1: XP_LOSS ("Return me to life" / Resurrection Sickness warning)
    #   Popup 2: "Remember, if you find your corpse there is no penalty. Are you sure...?"
    popup_click_rec = None
    popup_clicks: list[dict[str, Any]] = []
    for _popup_round in range(3):
        if not state.get('dead'):
            break
        clicked_this_round = False
        for cand_xy in SPIRIT_HEALER_POPUP_SCREEN_CANDIDATES:
            res = click_button_fn(
                runtime,
                cand_xy,
                'StaticPopup1Button1',
                coord_space='screen',
                budget=2.2,
                allow_ghost=True,
            )
            popup_click_rec = res
            if res.get('ok'):
                popup_clicks.append(res)
                clicked_this_round = True
                sleep(0.55)
                state = reader()
                break
        if not clicked_this_round or not state.get('dead'):
            break

    # Step 5: Poll until alive (`not state['dead']`)
    alive_deadline = clock() + float(wait_alive_s)
    while getattr(runtime, 'running', True) and clock() < alive_deadline:
        state = reader()
        if not state.get('dead'):
            break
        sleep(0.20)

    if state.get('dead'):
        return dict(
            ok=False,
            result='spirit_healer_confirm_timeout',
            zero_chat=True,
            release=release_receipt,
            walk_to_sh=walk_to_sh_rec,
            interact=interact_rec,
            gossip_click=gossip_click_rec,
            popup_click=popup_click_rec,
            graveyard=gy,
            resurrection_sickness_active=False,
            sickness_until_mono=None,
            state=state,
        )

    sickness_probe = is_resurrection_sickness_suspected(
        state,
        expected_max_health=baseline_max_health,
    )
    return dict(
        ok=True,
        result='resurrected_at_spirit_healer',
        zero_chat=True,
        release=release_receipt,
        walk_to_sh=walk_to_sh_rec,
        interact=interact_rec,
        gossip_click=gossip_click_rec,
        popup_click=popup_click_rec,
        graveyard=gy,
        resurrection_sickness_active=True,
        resurrection_sickness_probe=sickness_probe,
        sickness_until_mono=clock() + RESURRECTION_SICKNESS_DURATION_S,
        state=state,
    )


def _is_high_level_or_elite_threat(state: dict[str, Any], *, max_level_delta: int = 2) -> bool:
    """Return True if the active target is an elite/boss or exceeds `player_level + max_level_delta`."""
    if not isinstance(state, dict):
        return False
    if not state.get('target_exists') or state.get('target_dead'):
        return False
    if int(state.get('target_class') or 0) in (1, 5):
        return True
    p_lvl = int(state.get('level') or 0)
    t_lvl = int(state.get('target_level') or 0)
    if p_lvl > 0 and t_lvl > 0 and t_lvl > p_lvl + int(max_level_delta):
        return True
    return False


def handle_transit_combat_or_sickness(
    runtime,
    state: dict[str, Any],
    forward_heading: float,
    *,
    sickness_active: bool,
    baseline_max_health: int | None = None,
    max_fight_level_delta: int = 2,
    ambush_state: AmbushResponse | None = None,
    nova_tracker: NovaTracker | None = None,
    blink_tracker: BlinkTracker | None = None,
    action_bar=None,
    nav3d: Detour3DNavigator | None = None,
    escape_fn: Callable[..., dict[str, Any]] | None = None,
    fight_fn: Callable[..., dict[str, Any]] | None = None,
    read_fn: Callable[[], dict[str, Any]] | None = None,
    lease_type=TimedKey,
) -> dict[str, Any]:
    """HR-035 / HR-027 transit combat handler (flee when sick or facing >+2/elite mob; counterattack <=+2 road mob).

    - Whenever Resurrection Sickness is active (explicit 10-minute timer OR detected via
      `is_resurrection_sickness_suspected`) or the current target is elite / > `player_level + 2`,
      immediately breaks contact via HR-035 forward sprint + Frost Nova/Blink (`force_retreat=True`).
    - When healthy (not sick) against a single ordinary road mob (`<= player_level + 2`),
      allows counterattack via `fight_fn` or `handle_ambush(..., force_retreat=False, max_level_delta=2,
      transit_forward_escape=True)` which automatically falls back to forward retreat on high-level /
      multi-mob / low-HP escalation.
    """
    probe = is_resurrection_sickness_suspected(state, expected_max_health=baseline_max_health)
    effective_sickness = bool(sickness_active or probe.get('suspected'))
    high_level_threat = _is_high_level_or_elite_threat(state, max_level_delta=max_fight_level_delta)
    if not state.get('combat'):
        return dict(
            engaged=False,
            sickness_active=effective_sickness,
            sickness_probe=probe,
            strategy='none',
            state=state,
        )

    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    reader = read_fn or make_resilient_read(runtime, allow_ui_open=False)
    must_flee = bool(effective_sickness or high_level_threat)

    if must_flee:
        strategy = 'hr035_sickness_forward_sprint_nova_blink' if effective_sickness else 'hr035_high_level_forward_escape'
        if escape_fn is not None:
            esc = escape_fn(
                runtime,
                state,
                forward_heading=forward_heading,
                sickness_active=effective_sickness,
                flee_only=True,
            )
            return dict(
                engaged=True,
                sickness_active=effective_sickness,
                sickness_probe=probe,
                strategy=strategy,
                fought_mob=False,
                escape=esc,
                state=esc.get('after') or esc.get('state') or reader(),
            )
    else:
        if fight_fn is not None:
            f_res = fight_fn(
                runtime,
                state,
                forward_heading=forward_heading,
                max_level_delta=max_fight_level_delta,
            )
            return dict(
                engaged=True,
                sickness_active=False,
                sickness_probe=probe,
                strategy='transit_counterattack_le2',
                fought_mob=True,
                fight=f_res,
                state=f_res.get('after') or f_res.get('state') or reader(),
            )
        if escape_fn is not None:
            esc = escape_fn(
                runtime,
                state,
                forward_heading=forward_heading,
                sickness_active=False,
                flee_only=True,
            )
            return dict(
                engaged=True,
                sickness_active=False,
                sickness_probe=probe,
                strategy='transit_forward_escape',
                fought_mob=False,
                escape=esc,
                state=esc.get('after') or esc.get('state') or reader(),
            )

    release_keys = getattr(runtime, 'release_all_keys', None)
    if callable(release_keys):
        release_keys()

    bar = action_bar or load_live_action_bar_config()
    nova = nova_tracker or NovaTracker(bar.nova_cooldown_s)
    blink = blink_tracker or BlinkTracker(bar.blink_cooldown_s)
    ambush = ambush_state if isinstance(ambush_state, AmbushResponse) else AmbushResponse(clock=clock)
    ambush.fight_used = False
    ambush.retreat_used = False
    multiple_fn = getattr(runtime, 'multiple_attackers', None)
    if not callable(multiple_fn):
        multiple_fn = lambda _s, _g: False

    origin = (
        'kalimdor_transit_sickness_escape'
        if effective_sickness
        else ('kalimdor_transit_high_level_escape' if high_level_threat else 'kalimdor_transit_road_ambush')
    )
    out = handle_ambush(
        state,
        origin,
        ambush_state=ambush,
        read=reader,
        send=runtime.send_key,
        running=lambda: bool(getattr(runtime, 'running', True)),
        multiple=multiple_fn,
        attacker_count=getattr(runtime, 'attacker_count', None),
        recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
        nova_tracker=nova,
        blink_tracker=blink,
        action_bar=bar,
        heading_fn=lambda _s: forward_heading,
        force_retreat=must_flee,
        max_level_delta=int(max_fight_level_delta),
        transit_forward_escape=True,
        max_run_s=4.5 if effective_sickness else 3.5,
        nav3d=nav3d,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )
    fought = bool(not must_flee and out.get('fight') is not None)
    if effective_sickness:
        strategy = 'hr035_sickness_forward_sprint_nova_blink'
    elif high_level_threat:
        strategy = 'hr035_high_level_forward_escape'
    elif fought:
        strategy = 'transit_counterattack_le2'
    else:
        strategy = 'transit_forward_escape'
    return dict(
        engaged=True,
        sickness_active=effective_sickness,
        sickness_probe=probe,
        strategy=strategy,
        fought_mob=fought,
        escape=out,
        state=out.get('state') or reader(),
    )


def run_dustwallow_to_gadgetzan_transit(
    runtime,
    *,
    route_data: KalimdorTransitRouteData | None = None,
    route_path: str | Path = DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH,
    start_mode: str = 'auto',
    baseline_max_health: int | None = None,
    arrival_radius_yd: float = 12.0,
    max_deaths: int = 4,
    lift_wait_s: float = 15.0,
    nav3d: Detour3DNavigator | None = None,
    unlock_flight_fn: Callable[[Any], dict[str, Any]] | None = None,
    walk_step_fn: Callable[..., dict[str, Any]] | None = None,
    release_fn: Callable[..., dict[str, Any]] = release_spirit_servo,
    click_button_fn: Callable[..., dict[str, Any]] = click_named_button,
    hover_interact_fn: Callable[..., dict[str, Any]] | None = None,
    escape_fn: Callable[..., dict[str, Any]] | None = None,
    fight_fn: Callable[..., dict[str, Any]] | None = None,
    lease_type=TimedKey,
) -> dict[str, Any]:
    """Execute the full Dustwallow/Theramore -> Great Lift -> Gadgetzan Bera Stonehammer transit.

    Handles:
      - Start from Theramore Inn, Theramore FM, Theramore Mage Tower / West Street,
        Dustwallow 39-41 Ooze, Entry Route 1, or mid-route.
      - Normal Great Lift descent (alive at valley floor `Z <= -20` -> seamless continuation).
      - Great Lift fall death (or any transit death) -> immediate Release Spirit -> zero-chat
        pure-UI Spirit Healer resurrection -> 10-min Resurrection Sickness HR-035 forward-sprint /
        Frost Nova + Blink disengagement -> 3D rejoin strictly after the lift (`WP 40`) ->
        monotonic forward progress to Gadgetzan Flight Master `Bera Stonehammer` (HR-026).
    """
    data = route_data or load_theramore_to_gadgetzan_route(route_path)
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    reader = make_resilient_read(runtime, allow_ui_open=False)
    transit_nav3d = nav3d if nav3d is not None else (
        build_kalimdor_transit_nav3d() if walk_step_fn is None else None
    )

    events: list[dict[str, Any]] = []
    deaths = 0
    spirit_healer_revives = 0
    sickness_flee_count = 0
    sickness_until_mono: float | None = None
    elevator_outcome = 'not_reached'
    visited_combined_indices: list[int] = []
    ambush_state = AmbushResponse(clock=clock)
    nova_tracker = NovaTracker()
    blink_tracker = BlinkTracker()

    state = reader()
    if baseline_max_health is None and not state.get('dead') and int(state.get('max_health') or 0) > 0:
        baseline_max_health = int(state['max_health'])

    start_pos = state_to_world_xyz(state)
    plan = select_start_mode_and_plan(
        data,
        start_pos_world=start_pos,
        start_mode=start_mode,
        nav3d=transit_nav3d,
    )
    events.append(dict(
        phase='plan',
        start_mode=plan.start_mode,
        lead_in_count=len(plan.lead_in_waypoints_world),
        spine_start_idx=plan.spine_start_combined_idx,
        skip_great_lift=plan.skip_great_lift,
    ))

    def _is_sick(st: dict[str, Any]) -> bool:
        if sickness_until_mono is not None and clock() < sickness_until_mono:
            return True
        return bool(is_resurrection_sickness_suspected(st, expected_max_health=baseline_max_health).get('suspected'))

    def _recover_from_death(cur_idx: int, *, in_great_lift: bool) -> tuple[bool, int, dict[str, Any]]:
        nonlocal deaths, spirit_healer_revives, sickness_until_mono, elevator_outcome
        deaths += 1
        events.append(dict(phase='death_detected', death_num=deaths, cur_idx=cur_idx, in_great_lift=in_great_lift))
        if deaths > int(max_deaths):
            return False, cur_idx, dict(ok=False, reason='max_deaths_exceeded')

        rev = resurrect_at_spirit_healer_ui(
            runtime,
            data,
            baseline_max_health=baseline_max_health,
            release_fn=release_fn,
            walk_step_fn=walk_step_fn,
            click_button_fn=click_button_fn,
            hover_interact_fn=hover_interact_fn,
            lease_type=lease_type,
        )
        events.append(dict(
            phase='spirit_healer_resurrect',
            ok=rev.get('ok'),
            result=rev.get('result'),
            zero_chat=rev.get('zero_chat'),
            graveyard_key=rev['graveyard'].key if rev.get('graveyard') else None,
        ))
        if not rev.get('ok'):
            return False, cur_idx, rev

        spirit_healer_revives += 1
        if rev.get('sickness_until_mono') is not None:
            sickness_until_mono = float(rev['sickness_until_mono'])
        if in_great_lift:
            elevator_outcome = 'fall_death_spirit_healer_rejoin'

        gy: GraveyardSpec = rev['graveyard'] or data.primary_graveyard
        # Walk verified 3D rejoin path from Spirit Healer -> strictly post-lift forward waypoint
        rejoin_wps = gy.sh_to_rejoin_waypoints_world
        rejoin_idx = 0
        while rejoin_idx < len(rejoin_wps):
            wres = _walk_world_waypoints(
                runtime,
                rejoin_wps[rejoin_idx:],
                read_fn=reader,
                stop_on_dead=True,
                stop_on_combat=True,
                arrival_yd=8.0,
                nav3d=transit_nav3d,
                use_nav3d=True,
                walk_step_fn=walk_step_fn,
                lease_type=lease_type,
            )
            st_after = wres.get('state') or reader()
            if wres.get('ok'):
                break
            if wres.get('reason') == 'combat':
                rejoin_idx = min(len(rejoin_wps) - 1, rejoin_idx + int(wres.get('reached', 0)))
                fwd_pt = rejoin_wps[min(len(rejoin_wps) - 1, rejoin_idx)]
                pos_now = state_to_world_xyz(st_after) or gy.spirit_healer_stand_world_xyz
                zh = int(st_after.get('zone_hash') or gy.zone_hash)
                if zh in KALIMDOR_TRANSIT_ZONE_BOUNDS:
                    fh = heading_to(
                        world_to_transit_norm(pos_now[0], pos_now[1], zh),
                        world_to_transit_norm(fwd_pt[0], fwd_pt[1], zh),
                        KALIMDOR_TRANSIT_ZONE_XY_RATIO[zh],
                    )
                else:
                    fh = float(st_after.get('facing') or 0.0)
                c_res = handle_transit_combat_or_sickness(
                    runtime,
                    st_after,
                    fh,
                    sickness_active=_is_sick(st_after),
                    baseline_max_health=baseline_max_health,
                    ambush_state=ambush_state,
                    nova_tracker=nova_tracker,
                    blink_tracker=blink_tracker,
                    nav3d=transit_nav3d,
                    escape_fn=escape_fn,
                    fight_fn=fight_fn,
                    read_fn=reader,
                    lease_type=lease_type,
                )
                if c_res.get('sickness_active'):
                    nonlocal sickness_flee_count
                    sickness_flee_count += 1
                events.append(dict(phase='rejoin_combat_escape', strategy=c_res.get('strategy')))
                continue
            return False, cur_idx, wres

        # Strictly post-lift monotonic rejoin index (never backtracks to lift!)
        next_idx = max(gy.rejoin_combined_idx, cur_idx)
        if gy.never_backtracks_to_lift:
            next_idx = max(next_idx, data.great_lift.post_lift_rejoin_combined_idx)
        events.append(dict(
            phase='graveyard_rejoin_complete',
            graveyard_key=gy.key,
            rejoin_combined_idx=next_idx,
            skipped_lift=(next_idx > data.great_lift.bottom_waypoint_combined_idx),
        ))
        return True, next_idx, rev

    def _compute_forward_heading(st: dict[str, Any], target_xyz: Sequence[float]) -> float:
        pos_now = state_to_world_xyz(st)
        zh = int(st.get('zone_hash') or HASH_ZONE_THOUSAND_NEEDLES)
        if pos_now is not None and zh in KALIMDOR_TRANSIT_ZONE_BOUNDS:
            return heading_to(
                world_to_transit_norm(pos_now[0], pos_now[1], zh),
                world_to_transit_norm(target_xyz[0], target_xyz[1], zh),
                KALIMDOR_TRANSIT_ZONE_XY_RATIO[zh],
            )
        return float(st.get('facing') or 0.0)

    # Phase 1: Optional 3D lead-in (Theramore Inn / FM / City / Dustwallow Ooze)
    if plan.lead_in_waypoints_world:
        lead_wps = plan.lead_in_waypoints_world
        l_idx = 0
        while l_idx < len(lead_wps):
            wres = _walk_world_waypoints(
                runtime,
                lead_wps[l_idx:],
                read_fn=reader,
                stop_on_dead=True,
                stop_on_combat=True,
                arrival_yd=8.0,
                nav3d=transit_nav3d,
                use_nav3d=True,
                downstream_waypoints_world=plan.combined_waypoints_world[
                    plan.spine_start_combined_idx : plan.spine_start_combined_idx + 3
                ],
                walk_step_fn=walk_step_fn,
                lease_type=lease_type,
            )
            state = wres.get('state') or reader()
            if wres.get('ok'):
                events.append(dict(phase='lead_in_complete', start_mode=plan.start_mode, count=len(lead_wps)))
                break
            if wres.get('reason') == 'combat':
                l_idx = min(len(lead_wps) - 1, l_idx + int(wres.get('reached', 0)))
                c_res = handle_transit_combat_or_sickness(
                    runtime,
                    state,
                    _compute_forward_heading(state, lead_wps[l_idx]),
                    sickness_active=_is_sick(state),
                    baseline_max_health=baseline_max_health,
                    ambush_state=ambush_state,
                    nova_tracker=nova_tracker,
                    blink_tracker=blink_tracker,
                    nav3d=transit_nav3d,
                    escape_fn=escape_fn,
                    fight_fn=fight_fn,
                    read_fn=reader,
                    lease_type=lease_type,
                )
                if c_res.get('sickness_active'):
                    sickness_flee_count += 1
                events.append(dict(phase='lead_in_combat_escape', strategy=c_res.get('strategy')))
                continue
            if wres.get('reason') == 'dead':
                ok_rec, new_spine_idx, rec_info = _recover_from_death(plan.spine_start_combined_idx, in_great_lift=False)
                if not ok_rec:
                    return dict(
                        ok=False,
                        result=str(rec_info.get('result') or 'lead_in_death_recovery_failed'),
                        elevator_outcome=elevator_outcome,
                        deaths=deaths,
                        spirit_healer_revives=spirit_healer_revives,
                        sickness_flee_count=sickness_flee_count,
                        events=events,
                        state=state,
                    )
                plan = KalimdorTransitPlan(
                    start_mode=plan.start_mode,
                    lead_in_waypoints_world=(),
                    spine_start_combined_idx=new_spine_idx,
                    combined_waypoints_world=plan.combined_waypoints_world,
                    great_lift=plan.great_lift,
                    skip_great_lift=(new_spine_idx >= plan.great_lift.bottom_waypoint_combined_idx),
                    destination_stand_world_xyz=plan.destination_stand_world_xyz,
                )
                break
            return dict(
                ok=False,
                result=f'lead_in_{wres.get("reason")}',
                elevator_outcome=elevator_outcome,
                deaths=deaths,
                spirit_healer_revives=spirit_healer_revives,
                sickness_flee_count=sickness_flee_count,
                events=events,
                state=state,
            )

    # Phase 2..4: Walk combined spine (Pre-Lift -> Great Lift -> Post-Lift -> Gadgetzan Bera)
    spine = plan.combined_waypoints_world
    cur_idx = plan.spine_start_combined_idx
    if plan.skip_great_lift:
        elevator_outcome = 'skipped_already_post_lift'

    lift_top_idx = data.great_lift.top_waypoint_combined_idx
    lift_bot_idx = data.great_lift.bottom_waypoint_combined_idx

    while cur_idx < len(spine):
        if not getattr(runtime, 'running', True):
            return dict(
                ok=False,
                result='interrupted',
                elevator_outcome=elevator_outcome,
                deaths=deaths,
                spirit_healer_revives=spirit_healer_revives,
                sickness_flee_count=sickness_flee_count,
                visited_combined_indices=visited_combined_indices,
                events=events,
                state=state,
            )

        in_lift_crossing = (cur_idx == lift_bot_idx and elevator_outcome == 'not_reached')
        target_wp = spine[cur_idx]

        # When stepping across The Great Lift (from WP 81 top -> WP 82 bottom),
        # disable nav3d on the steep elevator drop edge and branch cleanly on alive vs fall death.
        if in_lift_crossing:
            events.append(dict(
                phase='great_lift_crossing_start',
                top_idx=lift_top_idx,
                bottom_idx=lift_bot_idx,
                top_xyz=list(data.great_lift.top_world_xyz),
                bottom_xyz=list(data.great_lift.bottom_world_xyz),
                lift_wait_s=lift_wait_s,
            ))
            wres = _walk_world_waypoints(
                runtime,
                [target_wp],
                read_fn=reader,
                stop_on_dead=True,
                stop_on_combat=True,
                stop_on_z_below=data.great_lift.valley_floor_z_threshold,
                arrival_yd=10.0,
                nav3d=None,
                use_nav3d=False,
                walk_step_fn=walk_step_fn,
                lease_type=lease_type,
            )
            state = wres.get('state') or reader()
            if wres.get('reason') == 'dead' or state.get('dead'):
                ok_rec, next_idx, rec_info = _recover_from_death(cur_idx, in_great_lift=True)
                if not ok_rec:
                    return dict(
                        ok=False,
                        result=str(rec_info.get('result') or 'great_lift_recovery_failed'),
                        elevator_outcome=elevator_outcome,
                        deaths=deaths,
                        spirit_healer_revives=spirit_healer_revives,
                        sickness_flee_count=sickness_flee_count,
                        visited_combined_indices=visited_combined_indices,
                        events=events,
                        state=state,
                    )
                cur_idx = next_idx
                continue
            if wres.get('ok'):
                elevator_outcome = 'normal_descent'
                visited_combined_indices.append(cur_idx)
                events.append(dict(phase='great_lift_normal_descent', arrived_idx=cur_idx, pos=state_to_world_xyz(state)))
                cur_idx += 1
                continue
            if wres.get('reason') == 'combat':
                c_res = handle_transit_combat_or_sickness(
                    runtime,
                    state,
                    _compute_forward_heading(state, target_wp),
                    sickness_active=_is_sick(state),
                    baseline_max_health=baseline_max_health,
                    ambush_state=ambush_state,
                    nova_tracker=nova_tracker,
                    blink_tracker=blink_tracker,
                    nav3d=None,
                    escape_fn=escape_fn,
                    fight_fn=fight_fn,
                    read_fn=reader,
                    lease_type=lease_type,
                )
                if c_res.get('sickness_active'):
                    sickness_flee_count += 1
                events.append(dict(phase='great_lift_combat_escape', strategy=c_res.get('strategy')))
                continue
            return dict(
                ok=False,
                result=f'great_lift_{wres.get("reason")}',
                elevator_outcome=elevator_outcome,
                deaths=deaths,
                spirit_healer_revives=spirit_healer_revives,
                sickness_flee_count=sickness_flee_count,
                visited_combined_indices=visited_combined_indices,
                events=events,
                state=state,
            )

        # Standard single-waypoint step along pre-lift or post-lift spine
        downstream_end = min(len(spine), cur_idx + 4)
        if cur_idx <= lift_top_idx:
            downstream_end = min(downstream_end, lift_top_idx + 1)
        wres = _walk_world_waypoints(
            runtime,
            [target_wp],
            read_fn=reader,
            stop_on_dead=True,
            stop_on_combat=True,
            arrival_yd=arrival_radius_yd if cur_idx == len(spine) - 1 else 10.0,
            nav3d=transit_nav3d,
            use_nav3d=True,
            downstream_waypoints_world=spine[cur_idx + 1 : downstream_end],
            walk_step_fn=walk_step_fn,
            lease_type=lease_type,
        )
        state = wres.get('state') or reader()
        if wres.get('ok'):
            visited_combined_indices.append(cur_idx)
            cur_idx += 1
            continue

        if wres.get('reason') == 'dead' or state.get('dead'):
            ok_rec, next_idx, rec_info = _recover_from_death(
                cur_idx,
                in_great_lift=(lift_top_idx <= cur_idx <= lift_bot_idx),
            )
            if not ok_rec:
                return dict(
                    ok=False,
                    result=str(rec_info.get('result') or 'transit_death_recovery_failed'),
                    elevator_outcome=elevator_outcome,
                    deaths=deaths,
                    spirit_healer_revives=spirit_healer_revives,
                    sickness_flee_count=sickness_flee_count,
                    visited_combined_indices=visited_combined_indices,
                    events=events,
                    state=state,
                )
            cur_idx = next_idx
            continue

        if wres.get('reason') == 'combat':
            c_res = handle_transit_combat_or_sickness(
                runtime,
                state,
                _compute_forward_heading(state, target_wp),
                sickness_active=_is_sick(state),
                baseline_max_health=baseline_max_health,
                ambush_state=ambush_state,
                nova_tracker=nova_tracker,
                blink_tracker=blink_tracker,
                nav3d=transit_nav3d,
                escape_fn=escape_fn,
                fight_fn=fight_fn,
                read_fn=reader,
                lease_type=lease_type,
            )
            state = c_res.get('state') or reader()
            if c_res.get('sickness_active'):
                sickness_flee_count += 1
            events.append(dict(
                phase='transit_combat_escape',
                cur_idx=cur_idx,
                sickness_active=c_res.get('sickness_active'),
                strategy=c_res.get('strategy'),
            ))
            # Monotonic forward-only waypoint re-anchor (HR-027, never backtracks!)
            pos_after = state_to_world_xyz(state)
            if pos_after is not None:
                cur_idx = reanchor_transit_waypoint_monotonic(
                    (pos_after[0], pos_after[1]),
                    spine,
                    cur_idx,
                    lookahead=12,
                )
            continue

        return dict(
            ok=False,
            result=f'walk_failed_{wres.get("reason")}',
            elevator_outcome=elevator_outcome,
            deaths=deaths,
            spirit_healer_revives=spirit_healer_revives,
            sickness_flee_count=sickness_flee_count,
            visited_combined_indices=visited_combined_indices,
            events=events,
            state=state,
        )

    # Phase 5: Confirm arrival at Gadgetzan Flight Master Bera Stonehammer (HR-026)
    state = reader()
    final_pos = state_to_world_xyz(state)
    dist_bera = _dist2d(final_pos, data.destination_stand_world_xyz) if final_pos is not None else None
    arrived_bera = bool(dist_bera is not None and dist_bera <= max(15.0, float(arrival_radius_yd)))

    flight_unlock_rec = None
    if arrived_bera and unlock_flight_fn is not None:
        flight_unlock_rec = unlock_flight_fn(runtime)
        events.append(dict(phase='hr026_flight_unlock', npc=data.destination_npc_name, result=flight_unlock_rec))

    return dict(
        ok=arrived_bera,
        result='arrived_gadgetzan_bera' if arrived_bera else 'ended_away_from_bera',
        destination_npc=data.destination_npc_name,
        destination_stand_world_xyz=list(data.destination_stand_world_xyz),
        dist_to_bera_yd=round(dist_bera, 2) if dist_bera is not None else None,
        hr026_flight_unlock_ready=arrived_bera,
        flight_unlock=flight_unlock_rec,
        elevator_outcome=elevator_outcome,
        deaths=deaths,
        spirit_healer_revives=spirit_healer_revives,
        resurrection_sickness_active=_is_sick(state),
        sickness_flee_count=sickness_flee_count,
        visited_combined_indices=visited_combined_indices,
        events=events,
        state=state,
    )


def build_and_export_route_asset(
    *,
    output_path: str | Path = DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH,
    v2_base_url: str = 'http://100.116.145.92:8820',
    register_8817: bool = False,
    base_url_8817: str = 'http://100.116.145.92:8817',
) -> dict[str, Any]:
    """Pull `:8820` `尘泥沼泽到加基森`, run 3D `.mmap`+`.vmap` audit & export versioned JSON."""
    routes_dir = Path(__file__).resolve().parent / 'routes'
    ex1 = json.loads(Path(DEFAULT_EXCLUSIONS_PATH).read_text(encoding='utf-8')).get('exclusions', [])
    ex2 = json.loads(Path(DEFAULT_EXCLUSIONS_PATH).with_name('tanaris_vmap_exclusions.json').read_text(encoding='utf-8')).get('exclusions', [])
    all_ex = ex1 + ex2
    nav = Detour3DNavigator(exclusions=all_ex)
    if not nav.available():
        raise RuntimeError('Detour3DNavigator (.mmap / agent_wow_nav.exe) is not available')

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    plans_url = f'{v2_base_url.rstrip("/")}/api/v2/plans?kalimdor-mainland'
    plans = json.loads(opener.open(plans_url, timeout=10).read().decode('utf-8'))
    plan = next(p for p in plans if p.get('name') == '尘泥沼泽到加基森')
    main_route_obj = plan['data']['routes'][0]
    main_wps = [[round(float(v), 3) for v in w['xyz']] for w in main_route_obj['waypoints']]

    d36 = json.loads((routes_dir / 'dustwallow_36_38_v1.json').read_text(encoding='utf-8'))
    entry_route_obj = next(r for r in d36['data']['routes'] if r.get('name') == '入场路线 1')
    entry_wps = [[round(float(v), 3) for v in w['xyz']] for w in entry_route_obj['waypoints']]

    theramore_inn = json.loads((routes_dir / 'theramore_inn_janene_v1.json').read_text(encoding='utf-8'))
    theramore_hwy = json.loads((routes_dir / 'theramore_to_dustwallow_36_38_v1.json').read_text(encoding='utf-8'))
    ooze_corr = json.loads((routes_dir / 'dustwallow_36_38_to_39_41_ooze_v1.json').read_text(encoding='utf-8'))
    gad_fm = json.loads((routes_dir / 'gadgetzan_flight_master_bera_v1.json').read_text(encoding='utf-8'))

    fm_to_entry = [[round(float(v), 3) for v in p] for p in theramore_hwy['waypoints_world'][:19]] + [entry_wps[0]]
    inn_to_entry = (
        [[round(float(v), 3) for v in p] for p in theramore_inn['walk_out_world']]
        + [[round(float(v), 3) for v in p] for p in theramore_hwy['waypoints_world'][12:19]]
        + [entry_wps[0]]
    )

    ooze_rev = [[round(float(v), 3) for v in p] for p in reversed(ooze_corr['waypoints_world'])]
    ooze_hop_res = nav.plan_path_world(tuple(ooze_rev[-1]), tuple(main_wps[1]), map_id=KALIMDOR_MAP_ID)
    if not ooze_hop_res['ok']:
        raise RuntimeError(f'ooze_hop failed: {ooze_hop_res}')
    ooze_to_main = ooze_rev + [[round(float(v), 3) for v in p] for p in ooze_hop_res['waypoints_world'][1:]]

    bera_stand = [round(float(v), 3) for v in gad_fm['stand_world_xyz']]
    bera_npc = [round(float(v), 3) for v in gad_fm['npc']['world_xyz']]
    ng_to_bera_res = nav.plan_path_world(tuple(main_wps[-1]), tuple(bera_stand), map_id=KALIMDOR_MAP_ID)
    if not ng_to_bera_res['ok']:
        raise RuntimeError(f'gadgetzan_north_gate_to_bera failed: {ng_to_bera_res}')
    ng_to_bera = [[round(float(v), 3) for v in p] for p in ng_to_bera_res['waypoints_world']]

    gy_gl = (-4656.0, -1765.0, -41.0)
    sh_gl = (-4642.0, -1778.0, -41.0)
    sh_gl_stand = (-4645.0, -1775.0, -41.0)
    gy_to_sh_res = nav.plan_path_world(gy_gl, sh_gl_stand, map_id=KALIMDOR_MAP_ID)
    if not gy_to_sh_res['ok']:
        raise RuntimeError(f'gy_to_sh failed: {gy_to_sh_res}')
    gy_to_sh = [[round(float(v), 3) for v in p] for p in gy_to_sh_res['waypoints_world']]

    p1 = nav.query_raw(sh_gl_stand, (-4758.7, -1802.9, -45.2), map_id=KALIMDOR_MAP_ID)
    p2 = nav.query_raw((-4758.7, -1802.9, -45.2), tuple(main_wps[40]), map_id=KALIMDOR_MAP_ID)
    if not p1 or not p2:
        raise RuntimeError('Great Lift GY bypass raw Detour query failed')
    gl_rejoin_raw = p1 + p2[1:]
    gl_rejoin_pts = [[round(float(v), 3) for v in p] for p in rdp_simplify_3d(gl_rejoin_raw, epsilon_yd=0.6)]
    gl_rejoin_slope, gl_rejoin_bad = compute_max_uphill_slope(gl_rejoin_pts)
    gl_rejoin_ex = path_exclusion_hits(gl_rejoin_pts, KALIMDOR_MAP_ID, all_ex)
    if gl_rejoin_bad or gl_rejoin_ex:
        raise RuntimeError(f'Great Lift GY rejoin failed audit: bad={gl_rejoin_bad}, ex={gl_rejoin_ex}')

    backups_cfg = [
        ('thousand_needles_freewind_post', 1437, 400, HASH_ZONE_THOUSAND_NEEDLES, (-5361.55, -2363.09, -37.39), 100125, (-5363.60, -2365.49, -37.33), 57),
        ('thousand_needles_shimmering_flats', 329, 400, HASH_ZONE_THOUSAND_NEEDLES, (-5530.28, -3459.28, -45.74), 40557, (-5530.00, -3455.00, -44.00), 75),
        ('thousand_needles_mirage_raceway', 1438, 400, HASH_ZONE_THOUSAND_NEEDLES, (-6115.81, -3849.17, -58.75), 100126, (-6116.20, -3853.91, -58.65), 77),
        ('tanaris_gadgetzan', 209, 440, HASH_ZONE_TANARIS, (-7190.95, -3944.65, 9.23), 40554, (-7200.00, -3938.00, 9.20), None),
    ]
    backup_gys: dict[str, Any] = {}
    for key, wsl_id, zid, zhash, gy_xyz, sh_guid, sh_xyz, target_main_idx in backups_cfg:
        dst_pt = tuple(main_wps[target_main_idx]) if target_main_idx is not None else tuple(bera_stand)
        res = nav.plan_path_world(sh_xyz, dst_pt, map_id=KALIMDOR_MAP_ID)
        if not res['ok']:
            raise RuntimeError(f'backup graveyard {key} Detour failed: {res}')
        pts = [[round(float(v), 3) for v in p] for p in res['waypoints_world']]
        backup_gys[key] = {
            'world_safe_loc_id': wsl_id,
            'zone_id': zid,
            'zone_hash': zhash,
            'faction': 0,
            'ghost_spawn_world_xyz': list(gy_xyz),
            'spirit_healer_guid': sh_guid,
            'spirit_healer_entry': 6491,
            'spirit_healer_world_xyz': list(sh_xyz),
            'spirit_healer_stand_world_xyz': list(sh_xyz),
            'rejoin_main_idx': target_main_idx,
            'rejoin_combined_idx': (len(entry_wps) + target_main_idx) if target_main_idx is not None else (len(entry_wps) + len(main_wps) + len(ng_to_bera) - 2),
            'rejoin_world_xyz': list(dst_pt),
            'gy_to_sh_waypoints_world': [list(gy_xyz), list(sh_xyz)],
            'sh_to_rejoin_waypoints_world': pts,
            'length_yd': round(path_length_2d(pts), 2),
            'max_slope_deg': res['max_slope_deg'],
            'exclusion_hits': res['exclusion_hits'],
            'never_backtracks_to_lift': True,
        }

    combined = entry_wps + main_wps + ng_to_bera[1:]
    entry_end_idx = len(entry_wps) - 1
    main_start_idx = len(entry_wps)
    main_end_idx = len(entry_wps) + len(main_wps) - 1
    lift_top_combined = main_start_idx + 38
    lift_bottom_combined = main_start_idx + 39
    lift_rejoin_combined = main_start_idx + 40

    entry_slope, entry_bad = compute_max_uphill_slope(entry_wps)
    pre_lift_slope, pre_lift_bad = compute_max_uphill_slope(main_wps[:39])
    post_lift_slope, post_lift_bad = compute_max_uphill_slope(main_wps[39:])
    all_main_slope, _ = compute_max_uphill_slope(main_wps)
    sf_raw = nav.query_raw(tuple(main_wps[76]), tuple(main_wps[77]), map_id=KALIMDOR_MAP_ID)
    sf_slope, sf_bad = compute_max_uphill_slope(sf_raw or [])
    sf_ex = path_exclusion_hits(sf_raw or [], KALIMDOR_MAP_ID, all_ex)
    entry_ex1 = path_exclusion_hits(entry_wps, KALIMDOR_MAP_ID, ex1)
    main_ex1 = path_exclusion_hits(main_wps, KALIMDOR_MAP_ID, ex1)
    main_ex2 = path_exclusion_hits(main_wps, KALIMDOR_MAP_ID, ex2)

    doc = {
        'name': 'theramore_to_gadgetzan_via_dustwallow_v1',
        'schema': 'kalimdor-transit/v1',
        'map_id': KALIMDOR_MAP_ID,
        'description': (
            'Lv42 Alliance Theramore/Dustwallow Marsh -> Southern Barrens -> The Great Lift '
            '(Thousand Needles) -> Shimmering Flats -> Tanaris -> Gadgetzan Flight Master '
            'Bera Stonehammer full transit asset with verified 3D .mmap+.vmap Great Lift '
            'graveyard Spirit Healer resurrection & post-lift forward rejoin path.'
        ),
        'sources': {
            'dustwallow_entry': {
                'service_urls': [
                    'http://100.116.145.92:8817/api/v2/plans?dustwallow',
                    'http://100.116.145.92:8820/api/v2/plans?dustwallow',
                ],
                'map': 'dustwallow',
                'plan_name': '尘泥沼泽 战士优化36-38',
                'route_name': '入场路线 1',
                'route_id': entry_route_obj['id'],
                'revision': d36['revision'],
                'waypoint_count': len(entry_wps),
                'length_yd': round(path_length_2d(entry_wps), 2),
            },
            'dustwallow_to_gadgetzan': {
                'service_url': plans_url,
                'note_8817': (
                    'http://100.116.145.92:8817 does not register kalimdor-mainland in /route-sources; '
                    'plan lives on :8820 (DEFAULT_ROUTE_PLAN_V2_URL) under map=kalimdor-mainland.'
                ),
                'map': 'kalimdor-mainland',
                'plan_name': '尘泥沼泽到加基森',
                'route_name': main_route_obj['name'],
                'route_id': main_route_obj['id'],
                'route_type': main_route_obj.get('type', 'travel'),
                'revision': plan['revision'],
                'waypoint_count': len(main_wps),
                'length_yd': round(path_length_2d(main_wps), 2),
            },
            'gadgetzan_flight_master': {
                'local_asset': 'scripts/wowclient/routes/gadgetzan_flight_master_bera_v1.json',
                'npc_name': 'Bera Stonehammer',
                'guid': 23276,
                'entry': 7823,
                'taxi_node_id': 39,
                'world_xyz': bera_npc,
                'stand_world_xyz': bera_stand,
            },
        },
        'junction_entry_to_main': {
            'entry_end_world_xyz': entry_wps[-1],
            'main_start_world_xyz': main_wps[0],
            'distance_2d_yd': round(_dist2d(entry_wps[-1], main_wps[0]), 3),
            'delta_z_yd': round(main_wps[0][2] - entry_wps[-1][2], 3),
            'distance_3d_yd': round(math.sqrt(
                (main_wps[0][0] - entry_wps[-1][0]) ** 2
                + (main_wps[0][1] - entry_wps[-1][1]) ** 2
                + (main_wps[0][2] - entry_wps[-1][2]) ** 2
            ), 3),
            'continuous': True,
        },
        'segment_indices_combined': {
            'entry_route_1': [0, entry_end_idx],
            'main_route': [main_start_idx, main_end_idx],
            'main_pre_lift': [main_start_idx, lift_top_combined],
            'great_lift_edge': [lift_top_combined, lift_bottom_combined],
            'main_post_lift': [lift_bottom_combined, main_end_idx],
            'gadgetzan_north_gate_to_bera': [main_end_idx, len(combined) - 1],
        },
        'zone_boundaries': [
            {
                'zone': 'dustwallow',
                'display_name': 'Dustwallow Marsh',
                'zone_id': 15,
                'zone_hash': HASH_ZONE_DUSTWALLOW,
                'world_map_bounds': list(KALIMDOR_TRANSIT_ZONE_BOUNDS[HASH_ZONE_DUSTWALLOW]),
                'combined_range': [0, main_start_idx + 22],
                'main_range': [0, 22],
            },
            {
                'zone': 'barrens',
                'display_name': 'The Barrens',
                'zone_id': 17,
                'zone_hash': HASH_ZONE_BARRENS,
                'world_map_bounds': list(KALIMDOR_TRANSIT_ZONE_BOUNDS[HASH_ZONE_BARRENS]),
                'combined_range': [main_start_idx + 23, main_start_idx + 36],
                'main_range': [23, 36],
            },
            {
                'zone': 'thousand_needles',
                'display_name': 'Thousand Needles',
                'zone_id': 400,
                'zone_hash': HASH_ZONE_THOUSAND_NEEDLES,
                'world_map_bounds': list(KALIMDOR_TRANSIT_ZONE_BOUNDS[HASH_ZONE_THOUSAND_NEEDLES]),
                'combined_range': [main_start_idx + 37, main_start_idx + 76],
                'main_range': [37, 76],
            },
            {
                'zone': 'tanaris',
                'display_name': 'Tanaris',
                'zone_id': 440,
                'zone_hash': HASH_ZONE_TANARIS,
                'world_map_bounds': list(KALIMDOR_TRANSIT_ZONE_BOUNDS[HASH_ZONE_TANARIS]),
                'combined_range': [main_start_idx + 77, len(combined) - 1],
                'main_range': [77, 89],
            },
        ],
        'great_lift': {
            'area_id': 485,
            'zone_id': 400,
            'zone_hash': HASH_ZONE_THOUSAND_NEEDLES,
            'top_waypoint_main_idx': 38,
            'top_waypoint_combined_idx': lift_top_combined,
            'top_world_xyz': main_wps[38],
            'bottom_waypoint_main_idx': 39,
            'bottom_waypoint_combined_idx': lift_bottom_combined,
            'bottom_world_xyz': main_wps[39],
            'post_lift_rejoin_main_idx': 40,
            'post_lift_rejoin_combined_idx': lift_rejoin_combined,
            'post_lift_rejoin_world_xyz': main_wps[40],
            'edge_d2d_yd': round(_dist2d(main_wps[38], main_wps[39]), 2),
            'drop_dz_yd': round(main_wps[39][2] - main_wps[38][2], 2),
            'edge_slope_deg': all_main_slope,
            'top_plateau_z_threshold': 50.0,
            'valley_floor_z_threshold': -20.0,
            'elevators_acore_world': [
                {'guid': 16874, 'entry': 11898, 'name': 'Mesa Elevator (North)', 'zone_id': 400, 'area_id': 485, 'world_xyz': [-4665.43, -1827.67, 85.405]},
                {'guid': 16876, 'entry': 11899, 'name': 'Mesa Elevator (South - on route)', 'zone_id': 400, 'area_id': 485, 'world_xyz': [-4670.77, -1849.61, -44.144]},
            ],
        },
        'graveyards': {
            'primary_great_lift': {
                'key': 'thousand_needles_great_lift',
                'name': 'Thousand Needles, The Great Lift',
                'world_safe_loc_id': 39,
                'zone_id': 400,
                'zone_hash': HASH_ZONE_THOUSAND_NEEDLES,
                'faction': 0,
                'ghost_spawn_world_xyz': list(gy_gl),
                'spirit_healer_guid': 40559,
                'spirit_healer_entry': 6491,
                'spirit_healer_name': 'Spirit Healer',
                'spirit_healer_world_xyz': list(sh_gl),
                'spirit_healer_stand_world_xyz': list(gy_to_sh[-1]),
                'rejoin_main_idx': 40,
                'rejoin_combined_idx': lift_rejoin_combined,
                'rejoin_world_xyz': main_wps[40],
                'never_backtracks_to_lift': True,
                'gy_to_sh_waypoints_world': gy_to_sh,
                'sh_to_rejoin_waypoints_world': gl_rejoin_pts,
                'sh_to_rejoin_length_yd': round(path_length_2d(gl_rejoin_pts), 2),
                'sh_to_rejoin_max_slope_deg': gl_rejoin_slope,
                'sh_to_rejoin_raw_dense_max_slope_deg': compute_max_uphill_slope(gl_rejoin_raw)[0],
                'sh_to_rejoin_exclusion_hits': len(gl_rejoin_ex),
                'route_library_8817': {
                    'map': 'thousand-needles',
                    'source': 'thousand-needles',
                    'name': '千针石林_大电梯墓地至谷底前进续跑_3D',
                    'loop': False,
                },
            },
            'backups': backup_gys,
        },
        'destination_npc': {
            'name': 'Bera Stonehammer',
            'guid': 23276,
            'entry': 7823,
            'taxi_node_id': 39,
            'zone': 'tanaris',
            'zone_hash': HASH_ZONE_TANARIS,
            'world_xyz': bera_npc,
            'stand_world_xyz': bera_stand,
            'hr_rule': 'HR-026',
        },
        'segments': {
            'lead_in_from_theramore_inn_world': inn_to_entry,
            'lead_in_from_theramore_fm_world': fm_to_entry,
            'lead_in_from_dustwallow_ooze_world': ooze_to_main,
            'lead_in_from_dustwallow_ooze_rejoin_main_idx': 1,
            'lead_in_from_dustwallow_ooze_rejoin_combined_idx': main_start_idx + 1,
            'entry_route_1_world': entry_wps,
            'main_route_world': main_wps,
            'gadgetzan_north_gate_to_bera_world': ng_to_bera,
            'gadgetzan_north_gate_route_library_8817': {
                'map': 'tanaris',
                'source': 'tanaris',
                'name': '加基森_北门至鸟点Bera_3D',
                'loop': False,
            },
        },
        'waypoints_world': combined,
        'waypoint_count': len(combined),
        'length_yd': round(path_length_2d(combined), 2),
        'geometry_audit': {
            'entry_route_1': {
                'waypoint_count': len(entry_wps),
                'length_yd': round(path_length_2d(entry_wps), 2),
                'max_slope_deg': entry_slope,
                'bad_slope_edges': len(entry_bad),
                'exclusions_nav3d_hits': len(entry_ex1),
            },
            'main_pre_lift': {
                'waypoint_count': 39,
                'length_yd': round(path_length_2d(main_wps[:39]), 2),
                'max_slope_deg': pre_lift_slope,
                'bad_slope_edges': len(pre_lift_bad),
            },
            'main_great_lift_edge': {
                'edge_main': [38, 39],
                'edge_combined': [lift_top_combined, lift_bottom_combined],
                'slope_deg': all_main_slope,
                'drop_dz_yd': round(main_wps[39][2] - main_wps[38][2], 2),
                'expected_elevator_drop': True,
            },
            'main_post_lift': {
                'waypoint_count': len(main_wps[39:]),
                'length_yd': round(path_length_2d(main_wps[39:]), 2),
                'max_slope_deg': post_lift_slope,
                'bad_slope_edges': len(post_lift_bad),
            },
            'shimmering_flats_wp76_to_wp77_detour': {
                'chord_length_yd': round(_dist2d(main_wps[76], main_wps[77]), 2),
                'detour_points': len(sf_raw or []),
                'detour_max_slope_deg': sf_slope,
                'detour_bad_edges': len(sf_bad),
                'detour_exclusion_hits': len(sf_ex),
            },
            'main_user_chord_exclusion_hits': {
                'nav3d_exclusions': [list(h) for h in main_ex1],
                'tanaris_vmap_exclusions': [list(h) for h in main_ex2],
            },
            'gadgetzan_north_gate_to_bera': {
                'waypoint_count': len(ng_to_bera),
                'length_yd': round(path_length_2d(ng_to_bera), 2),
                'max_slope_deg': compute_max_uphill_slope(ng_to_bera)[0],
                'exclusion_hits': ng_to_bera_res['exclusion_hits'],
            },
            'great_lift_gy_rejoin': {
                'waypoint_count': len(gl_rejoin_pts),
                'length_yd': round(path_length_2d(gl_rejoin_pts), 2),
                'max_slope_deg': gl_rejoin_slope,
                'raw_dense_max_slope_deg': compute_max_uphill_slope(gl_rejoin_raw)[0],
                'exclusion_hits': len(gl_rejoin_ex),
            },
        },
    }

    out = Path(output_path)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    registrations: list[dict[str, Any]] = []
    if register_8817:
        for mg, src, rname, wps in (
            ('thousand-needles', 'thousand-needles', '千针石林_大电梯墓地至谷底前进续跑_3D', gl_rejoin_pts),
            ('tanaris', 'tanaris', '加基森_北门至鸟点Bera_3D', ng_to_bera),
        ):
            try:
                resp = save_route(
                    mg,
                    rname,
                    wps,
                    source=src,
                    loop=False,
                    overwrite=False,
                    base_url=base_url_8817,
                )
                registrations.append(dict(map=mg, name=rname, status='saved', resp=resp))
            except RouteAlreadyExistsError as exc:
                registrations.append(dict(map=mg, name=rname, status='already_exists', detail=str(exc)))

    return dict(
        output_path=str(out),
        waypoint_count=len(combined),
        length_yd=doc['length_yd'],
        registrations=registrations,
    )


__all__ = [
    'KALIMDOR_MAP_ID',
    'DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH',
    'HASH_ZONE_BARRENS',
    'HASH_ZONE_THOUSAND_NEEDLES',
    'HASH_SPIRIT_HEALER',
    'HASH_GOSSIP_TITLE_BUTTON1',
    'HASH_BERA_STONEHAMMER',
    'KALIMDOR_TRANSIT_ZONE_BOUNDS',
    'KALIMDOR_TRANSIT_ZONE_XY_RATIO',
    'RESURRECTION_SICKNESS_DURATION_S',
    'VALID_START_MODES',
    'GraveyardSpec',
    'GreatLiftSpec',
    'KalimdorTransitRouteData',
    'KalimdorTransitPlan',
    'build_kalimdor_transit_nav3d',
    'world_to_transit_norm',
    'transit_norm_to_world',
    'state_to_world_xyz',
    'detect_great_lift_drop_edge',
    'load_theramore_to_gadgetzan_route',
    'validate_theramore_to_gadgetzan_route',
    'select_start_mode_and_plan',
    'select_graveyard_recovery_plan',
    'resurrect_at_spirit_healer_ui',
    'handle_transit_combat_or_sickness',
    'run_dustwallow_to_gadgetzan_transit',
    'build_and_export_route_asset',
]
