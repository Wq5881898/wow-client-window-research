"""HR-024: Reusable 3D Deeprun Tram Navigation (map_id=369).

Loads validated 3D `.mmap` route data directly from
`scripts/wowclient/routes/elwynn_goldshire_to_ironforge_v1.json`
(`deeprun_tram_map369`: portals AT 2173/2171/2166/2175,
`platform_boarding_paths_world`, `tunnel_walk_waypoints_world`) so Stormwind <->
Ironforge transit NEVER relies on ad-hoc screenshots or raw `keybd_event`.

Key guarantees:
  1. Both directions: Stormwind -> Ironforge (`sw_to_if`) and Ironforge -> Stormwind (`if_to_sw`).
  2. Pre-motion UI hygiene: dismisses Lua Error / popup / chat / game-menu focus
     BEFORE sending any movement key; fails explicitly if focus remains blocked.
  3. Canonical scan-code key dispatch: uses `rt.key_down`/`rt.key_up` or
     `rt.send_key` (or `lab_driver5` `MapVirtualKeyW` + `SendInput`) — NEVER
     raw `keybd_event(..., 0, ...)` without scan codes. Always releases keys in
     `finally` (HR-019(d)).
  4. Exact 3D platform boarding path from portal spawn (`(68.3, 2490.91)` or
     `(69.25, 10.26)`) to boarding point (`(16.5, 2490.91)` / `(16.5, 10.5)`),
     deterministic tram ride / disembark, and straight-line exit to `AT 2166`
     `(76.03, 10.5)` or `AT 2171` `(80.16, 2490.88)`.
  5. Deterministic 3D trench-ramp recovery (`(10.4, 44.0, -13.8) -> (27.66, 36.38, -4.19)
     -> (40.8, 14.4, -4.2) -> (76.03, 10.5, -4.2)` on the Ironforge end, and the
     symmetric validated Stormwind ramp on the Stormwind end, plus full tunnel
     recovery if dropped mid-tunnel) whenever `z <= TRENCH_Z_THRESHOLD`.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Sequence

from .constants import (
    VK_ESCAPE,
    VK_LEFT,
    VK_RETURN,
    VK_RIGHT,
    VK_W,
    is_forbidden_chord,
)


DEEPRUN_TRAM_MAP_ID: int = 369
VALID_DIRECTIONS: tuple[str, ...] = ('sw_to_if', 'if_to_sw')
VALID_TRACKS: tuple[str, ...] = ('east', 'west')
VALID_TRANSIT_MODES: tuple[str, ...] = ('tram_ride', 'tunnel_walk')

TRENCH_Z_THRESHOLD: float = -8.0
SW_STATION_Y: float = 2490.91
IF_STATION_Y: float = 10.5
STATION_MIDPOINT_Y: float = 1250.0

# Exact validated 3D trench-ramp recovery paths derived from `tunnel_walk_waypoints_world`.
IF_TRENCH_RAMP_RECOVERY_WORLD: tuple[tuple[float, float, float], ...] = (
    (10.4, 44.0, -13.8),
    (27.66, 36.38, -4.19),
    (40.8, 14.4, -4.2),
    (76.03, 10.5, -4.2),
)

SW_TRENCH_RAMP_RECOVERY_WORLD: tuple[tuple[float, float, float], ...] = (
    (10.67, 2457.07, -13.8),
    (27.2, 2463.47, -5.53),
    (32.35, 2472.15, -3.61),
    (40.8, 2486.4, -4.2),
    (68.3, 2490.91, -4.2),
    (80.16, 2490.88, -1.86),
)

_DEFAULT_ROUTE_PATH = Path(__file__).parent / 'routes' / 'elwynn_goldshire_to_ironforge_v1.json'


@dataclass(frozen=True)
class TramPortalSpec:
    """Validated AreaTrigger portal metadata for Deeprun Tram (map 0 <-> map 369)."""

    key: str
    areatrigger_id: int
    name: str
    source_map_id: int
    trigger_center_world: tuple[float, float, float]
    trigger_shape: str
    trigger_radius_yd: float | None
    target_map_id: int
    target_world_xyz: tuple[float, float, float]
    target_orientation_rad: float


@dataclass(frozen=True)
class DeeprunTramData:
    """Loaded `deeprun_tram_map369` 3D `.mmap` geometry & portal definitions."""

    map_id: int
    zone: str
    portals: dict[str, TramPortalSpec]
    platform_boarding_paths_world: dict[str, tuple[tuple[float, float, float], ...]]
    tunnel_walk_waypoints_world: tuple[tuple[float, float, float], ...]
    east_track_x_approx: float
    west_track_x_approx: float


@dataclass(frozen=True)
class DeeprunTramPlan:
    """Complete deterministic 3D transit plan for one direction through Deeprun Tram."""

    direction: str
    track: str
    mode: str
    entry_portal: TramPortalSpec
    exit_portal: TramPortalSpec
    boarding_path_world: tuple[tuple[float, float, float], ...]
    boarding_point_world: tuple[float, float, float]
    exit_path_world: tuple[tuple[float, float, float], ...]
    trench_recovery_path_world: tuple[tuple[float, float, float], ...]
    tunnel_walk_path_world: tuple[tuple[float, float, float], ...]
    expected_origin_y: float
    expected_arrival_y: float
    expected_exit_map_id: int


_CACHE: dict[Path, DeeprunTramData] = {}


def _to_xyz(raw: Sequence[float]) -> tuple[float, float, float]:
    if len(raw) < 3:
        raise ValueError(f'expected 3D world coordinate [x, y, z], got {raw!r}')
    return (float(raw[0]), float(raw[1]), float(raw[2]))


def load_deeprun_tram_data(
    *,
    route_path: Path | str | None = None,
    force_reload: bool = False,
) -> DeeprunTramData:
    """Load and cache `deeprun_tram_map369` from `elwynn_goldshire_to_ironforge_v1.json`."""
    path = Path(route_path) if route_path is not None else _DEFAULT_ROUTE_PATH
    resolved = path.resolve()
    if not force_reload and resolved in _CACHE:
        return _CACHE[resolved]

    raw = json.loads(resolved.read_text(encoding='utf-8'))
    tram = raw.get('deeprun_tram_map369')
    if not isinstance(tram, dict):
        raise ValueError(f'missing deeprun_tram_map369 section in {resolved}')

    map_id = int(tram.get('map_id', DEEPRUN_TRAM_MAP_ID))
    if map_id != DEEPRUN_TRAM_MAP_ID:
        raise ValueError(f'expected Deeprun Tram map_id=369, got {map_id}')

    raw_portals = tram.get('portals') or {}
    required_portals = (
        'stormwind_to_tram',
        'tram_to_stormwind',
        'tram_to_ironforge',
        'ironforge_to_tram',
    )
    portals: dict[str, TramPortalSpec] = {}
    for pkey in required_portals:
        item = raw_portals.get(pkey)
        if not isinstance(item, dict):
            raise ValueError(f'missing portal {pkey!r} in {resolved}')
        rad = item.get('trigger_radius_yd')
        portals[pkey] = TramPortalSpec(
            key=pkey,
            areatrigger_id=int(item['areatrigger_id']),
            name=str(item['name']),
            source_map_id=int(item['source_map_id']),
            trigger_center_world=_to_xyz(item['trigger_center_world']),
            trigger_shape=str(item.get('trigger_shape', 'sphere')),
            trigger_radius_yd=None if rad is None else float(rad),
            target_map_id=int(item['target_map_id']),
            target_world_xyz=_to_xyz(item['target_world_xyz']),
            target_orientation_rad=float(item.get('target_orientation_rad', 0.0)),
        )

    raw_paths = tram.get('platform_boarding_paths_world') or {}
    platform_paths: dict[str, tuple[tuple[float, float, float], ...]] = {}
    for name, pts in raw_paths.items():
        parsed = tuple(_to_xyz(p) for p in pts)
        if len(parsed) < 2:
            raise ValueError(f'platform path {name!r} must have at least 2 waypoints')
        platform_paths[str(name)] = parsed

    tunnel_pts = tuple(_to_xyz(p) for p in (tram.get('tunnel_walk_waypoints_world') or ()))
    if len(tunnel_pts) < 2:
        raise ValueError('tunnel_walk_waypoints_world must have at least 2 waypoints')

    transports = tram.get('tram_transports') or {}
    data = DeeprunTramData(
        map_id=map_id,
        zone=str(tram.get('zone', 'deeprun_tram')),
        portals=portals,
        platform_boarding_paths_world=platform_paths,
        tunnel_walk_waypoints_world=tunnel_pts,
        east_track_x_approx=float(transports.get('east_track_x_approx', 4.5)),
        west_track_x_approx=float(transports.get('west_track_x_approx', -45.4)),
    )
    _CACHE[resolved] = data
    return data


def world_dist_2d(a_xyz: Sequence[float], b_xyz: Sequence[float]) -> float:
    """Horizontal distance in yards between two WoW world coordinates."""
    return math.hypot(float(b_xyz[0]) - float(a_xyz[0]), float(b_xyz[1]) - float(a_xyz[1]))


def world_dist_3d(a_xyz: Sequence[float], b_xyz: Sequence[float]) -> float:
    """Euclidean 3D distance in yards between two WoW world coordinates."""
    return math.sqrt(
        (float(b_xyz[0]) - float(a_xyz[0])) ** 2
        + (float(b_xyz[1]) - float(a_xyz[1])) ** 2
        + (float(b_xyz[2]) - float(a_xyz[2])) ** 2
    )


def world_heading_to(origin_xyz: Sequence[float], goal_xyz: Sequence[float]) -> float:
    """WoW world facing angle in `[0, 2*pi)` (+X=0 North, +Y=pi/2 West, -X=pi South)."""
    dx = float(goal_xyz[0]) - float(origin_xyz[0])
    dy = float(goal_xyz[1]) - float(origin_xyz[1])
    return math.atan2(dy, dx) % math.tau


def _angle_diff(target_rad: float, current_rad: float) -> float:
    """Signed shortest angular error in `(-pi, pi]` from `current_rad` to `target_rad`."""
    return (float(target_rad) - float(current_rad) + math.pi) % math.tau - math.pi


def is_in_track_trench(
    pos_xyz: Sequence[float] | None,
    *,
    z_threshold: float = TRENCH_Z_THRESHOLD,
) -> bool:
    """Return True when world Z indicates the player dropped into the tram track trench."""
    if pos_xyz is None or len(pos_xyz) < 3 or pos_xyz[2] is None:
        return False
    return float(pos_xyz[2]) <= float(z_threshold)


def extract_world_xyz(state: dict | None) -> tuple[float, float, float] | None:
    """Extract `(world_x, world_y, world_z)` from a telemetry or server snapshot dict."""
    if not isinstance(state, dict):
        return None
    raw = state.get('world_xyz')
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return (float(raw[0]), float(raw[1]), float(raw[2]))
    if all(state.get(k) is not None for k in ('world_x', 'world_y', 'world_z')):
        return (float(state['world_x']), float(state['world_y']), float(state['world_z']))
    return None


def is_in_deeprun_tram(state: dict | None) -> bool:
    """Return True when `state` indicates the character is currently in Deeprun Tram (map 369)."""
    if not isinstance(state, dict):
        return False
    if state.get('map_id') is not None:
        return int(state['map_id']) == DEEPRUN_TRAM_MAP_ID
    zone = str(state.get('zone', '') or '').strip().lower()
    if zone in ('deeprun_tram', 'deeprun tram'):
        return True
    return False


def plan_deeprun_tram_transit(
    direction: str = 'sw_to_if',
    *,
    track: str = 'east',
    mode: str = 'tram_ride',
    data: DeeprunTramData | None = None,
) -> DeeprunTramPlan:
    """Build a deterministic 3D transit plan for Stormwind <-> Ironforge via map 369."""
    norm_dir = str(direction or '').strip().lower()
    if norm_dir not in VALID_DIRECTIONS:
        raise ValueError(f'invalid direction {direction!r}; expected one of {VALID_DIRECTIONS}')
    norm_track = str(track or '').strip().lower()
    if norm_track not in VALID_TRACKS:
        raise ValueError(f'invalid track {track!r}; expected one of {VALID_TRACKS}')
    norm_mode = str(mode or '').strip().lower()
    if norm_mode not in VALID_TRANSIT_MODES:
        raise ValueError(f'invalid mode {mode!r}; expected one of {VALID_TRANSIT_MODES}')

    tram = data if data is not None else load_deeprun_tram_data()
    sw_board_key = f'sw_entry_to_{norm_track}_track_platform'
    if_exit_key = f'if_{norm_track}_track_platform_to_exit'
    sw_board_pts = tram.platform_boarding_paths_world[sw_board_key]
    if_exit_pts = tram.platform_boarding_paths_world[if_exit_key]

    if norm_dir == 'sw_to_if':
        entry_portal = tram.portals['stormwind_to_tram']
        exit_portal = tram.portals['tram_to_ironforge']
        boarding_path = sw_board_pts
        exit_path = if_exit_pts
        trench_path = IF_TRENCH_RAMP_RECOVERY_WORLD
        tunnel_path = tram.tunnel_walk_waypoints_world
        origin_y = SW_STATION_Y
        arrival_y = IF_STATION_Y
    else:
        entry_portal = tram.portals['ironforge_to_tram']
        exit_portal = tram.portals['tram_to_stormwind']
        # Ironforge spawn AT 2175 is (69.25, 10.26, -4.30); walk straight to platform
        # boarding point along the reversed validated Ironforge exit corridor.
        if_spawn = (
            round(entry_portal.target_world_xyz[0], 2),
            round(entry_portal.target_world_xyz[1], 2),
            -4.2,
        )
        # Drop the outer AT 2166 portal point (76.03) behind spawn and start at spawn.
        reversed_if = tuple(reversed(if_exit_pts[:-1]))
        boarding_path = (if_spawn,) + reversed_if

        # Stormwind exit AT 2171 is at (80.16, 2490.88, -1.86) just beyond spawn (68.3, 2490.91).
        sw_exit_pt = (
            round(exit_portal.trigger_center_world[0], 2),
            round(exit_portal.trigger_center_world[1], 2),
            round(exit_portal.trigger_center_world[2], 2),
        )
        exit_path = tuple(reversed(sw_board_pts)) + (sw_exit_pt,)
        trench_path = SW_TRENCH_RAMP_RECOVERY_WORLD
        tunnel_path = tuple(reversed(tram.tunnel_walk_waypoints_world)) + (sw_exit_pt,)
        origin_y = IF_STATION_Y
        arrival_y = SW_STATION_Y

    return DeeprunTramPlan(
        direction=norm_dir,
        track=norm_track,
        mode=norm_mode,
        entry_portal=entry_portal,
        exit_portal=exit_portal,
        boarding_path_world=boarding_path,
        boarding_point_world=boarding_path[-1],
        exit_path_world=exit_path,
        trench_recovery_path_world=trench_path,
        tunnel_walk_path_world=tunnel_path,
        expected_origin_y=origin_y,
        expected_arrival_y=arrival_y,
        expected_exit_map_id=exit_portal.target_map_id,
    )


def build_trench_recovery_path(
    pos_xyz: Sequence[float],
    direction: str = 'sw_to_if',
    *,
    data: DeeprunTramData | None = None,
) -> tuple[tuple[float, float, float], ...]:
    """Build a deterministic 3D trench-ramp recovery path from `pos_xyz` to the target exit.

    - Near Ironforge end (`sw_to_if`, `y <= 100`): uses the validated 4-point ramp
      `(10.4, 44.0, -13.8) -> (27.66, 36.38, -4.19) -> (40.8, 14.4, -4.2) -> (76.03, 10.5, -4.2)`.
    - Near Stormwind end (`if_to_sw`, `y >= 2400`): uses the validated Stormwind ramp
      `(10.67, 2457.07, -13.8) -> ... -> (80.16, 2490.88, -1.86)`.
    - Mid-tunnel: follows validated `.mmap` `tunnel_walk_waypoints_world` from the
      nearest forward tunnel waypoint onto the destination station ramp.
    """
    norm_dir = str(direction or '').strip().lower()
    if norm_dir not in VALID_DIRECTIONS:
        raise ValueError(f'invalid direction {direction!r}; expected one of {VALID_DIRECTIONS}')

    tram = data if data is not None else load_deeprun_tram_data()
    cur_y = float(pos_xyz[1])

    if norm_dir == 'sw_to_if':
        if cur_y <= 100.0:
            return IF_TRENCH_RAMP_RECOVERY_WORLD
        # Mid-tunnel heading south (decreasing Y) toward Ironforge ramp.
        tunnel = tram.tunnel_walk_waypoints_world
        # Keep tunnel floor points ahead of current Y up to ramp foot (y > 44.0), then exact ramp.
        ahead = tuple(pt for pt in tunnel if 44.0 < pt[1] <= cur_y + 10.0)
        return ahead + IF_TRENCH_RAMP_RECOVERY_WORLD

    if cur_y >= 2400.0:
        return SW_TRENCH_RAMP_RECOVERY_WORLD
    # Mid-tunnel heading north (increasing Y) toward Stormwind ramp.
    rev_tunnel = tuple(reversed(tram.tunnel_walk_waypoints_world))
    ahead = tuple(pt for pt in rev_tunnel if cur_y - 10.0 <= pt[1] < 2457.0)
    return ahead + SW_TRENCH_RAMP_RECOVERY_WORLD


# ---------------------------------------------------------------------------
# Canonical scan-code key dispatch & pre-motion UI hygiene (HR-024 / HR-019(d))
# ---------------------------------------------------------------------------

def send_canonical_key(
    rt: Any,
    vk: int,
    down: bool,
    *,
    require_fresh: bool = True,
) -> None:
    """Send a single key press/release via canonical scan-code helpers ONLY.

    Supports:
      1. `rt.key_down(vk)` / `rt.key_up(vk)` when exposed by a runtime/driver.
      2. `rt.send_key(vk, down, require_fresh=...)` (`wowclient.ClientRuntime`,
         which maps hardware scan codes via `MapVirtualKeyW` + `SendInput`).
      3. Direct `lab_driver5` scan-code `SendInput` fallback when a `lab_driver5`
         module is passed explicitly.

    NEVER uses raw `keybd_event(..., 0, ...)` without hardware scan codes.
    """
    if is_forbidden_chord(vk):
        raise ValueError(f'forbidden key chord: {vk!r}')
    if rt is None:
        raise RuntimeError('runtime/driver required for canonical key input')

    if down and hasattr(rt, 'key_down') and callable(rt.key_down):
        rt.key_down(vk)
        return
    if (not down) and hasattr(rt, 'key_up') and callable(rt.key_up):
        rt.key_up(vk)
        return

    send_fn = getattr(rt, 'send_key', None)
    if callable(send_fn):
        try:
            send_fn(vk, bool(down), require_fresh=require_fresh)
        except TypeError:
            send_fn(vk, bool(down))
        return

    # Optional `lab_driver5` module fallback using MapVirtualKeyW + SendInput scan codes.
    if hasattr(rt, 'SendInput') and hasattr(rt, 'INPUT') and hasattr(rt, 'KEYBDINPUT') and hasattr(rt, 'u'):
        vk_int = int(vk)
        map_fn = getattr(rt.u, 'MapVirtualKeyW', None)
        if not callable(map_fn):
            raise RuntimeError('lab_driver5 missing MapVirtualKeyW; refusing scan-codeless input')
        scan = int(map_fn(vk_int, 0)) & 0xFF
        inp = rt.INPUT()
        inp.type = 1
        inp.union.ki = rt.KEYBDINPUT(vk_int, scan, 0 if down else 2, 0, None)
        if rt.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp)) != 1:
            raise RuntimeError(f'SendInput failed for vk={vk_int:#x} down={down}')
        return

    raise RuntimeError(
        'runtime does not expose canonical key_down/key_up, send_key, or lab_driver5 SendInput'
    )


def tap_canonical_key(
    rt: Any,
    vk: int,
    *,
    duration_s: float = 0.06,
    require_fresh: bool = True,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """Press and release `vk` via canonical scan-code helpers, always releasing in `finally`."""
    sleep_fn = sleep if sleep is not None else getattr(rt, 'sleep', time.sleep)
    send_canonical_key(rt, vk, True, require_fresh=require_fresh)
    try:
        if duration_s > 0:
            sleep_fn(float(duration_s))
    finally:
        send_canonical_key(rt, vk, False, require_fresh=False)


def _ui_blockers(state: dict | None) -> tuple[str, ...]:
    """Return tuple of active UI focus blockers present in `state`."""
    if not isinstance(state, dict):
        return ()
    blockers: list[str] = []
    if state.get('lua_error_open') or state.get('script_errors_open'):
        blockers.append('lua_error')
    if state.get('popup_open'):
        blockers.append('popup')
    if state.get('chat_open'):
        blockers.append('chat')
    if state.get('game_menu'):
        blockers.append('game_menu')
    return tuple(blockers)


def _read_state(rt: Any, read_state_fn: Callable[[], dict | None] | None) -> dict:
    if read_state_fn is not None:
        st = read_state_fn()
        return dict(st) if isinstance(st, dict) else {}
    if rt is not None and hasattr(rt, 'read') and callable(rt.read):
        try:
            st = rt.read(allow_ui_open=True)
        except TypeError:
            st = rt.read()
        return dict(st) if isinstance(st, dict) else {}
    return {}


def ensure_pre_motion_ui_hygiene(
    rt: Any = None,
    *,
    read_state_fn: Callable[[], dict | None] | None = None,
    dismiss_lua_error_fn: Callable[[dict], Any] | None = None,
    dismiss_popup_fn: Callable[[dict], Any] | None = None,
    max_attempts: int = 3,
    sleep: Callable[[float], None] | None = None,
) -> dict:
    """Dismiss Lua Error, popup, chat focus, or game menu BEFORE sending movement keys.

    Guarantees movement keys are never swallowed by chat input or an open Lua
    Error / popup dialog. Returns `ok=False, reason='ui_focus_blocked'` if a
    blocking overlay remains open after `max_attempts`.
    """
    sleep_fn = sleep if sleep is not None else getattr(rt, 'sleep', time.sleep)
    state = _read_state(rt, read_state_fn)
    blockers = _ui_blockers(state)
    if not blockers:
        return dict(
            ok=True,
            cleared=True,
            attempts=0,
            actions=(),
            blockers=(),
            reason='ui_clean',
            state=state,
        )

    actions: list[str] = []
    attempts = 0
    chat_esc_tried = False
    limit = max(1, int(max_attempts))

    while blockers and attempts < limit:
        attempts += 1
        if 'lua_error' in blockers:
            if dismiss_lua_error_fn is not None:
                dismiss_lua_error_fn(state)
                actions.append('dismiss_lua_error_cb')
            elif rt is not None:
                tap_canonical_key(rt, VK_ESCAPE, require_fresh=False, sleep=sleep_fn)
                actions.append('esc_for_lua_error')
            else:
                break
        elif 'popup' in blockers:
            if dismiss_popup_fn is not None:
                dismiss_popup_fn(state)
                actions.append('dismiss_popup_cb')
            elif rt is not None:
                tap_canonical_key(rt, VK_ESCAPE, require_fresh=False, sleep=sleep_fn)
                actions.append('esc_for_popup')
            else:
                break
        elif 'chat' in blockers:
            if rt is None:
                break
            if not chat_esc_tried:
                chat_esc_tried = True
                tap_canonical_key(rt, VK_ESCAPE, require_fresh=False, sleep=sleep_fn)
                actions.append('esc_for_chat')
            else:
                tap_canonical_key(rt, VK_RETURN, require_fresh=False, sleep=sleep_fn)
                actions.append('enter_for_chat')
        elif 'game_menu' in blockers:
            if rt is None:
                break
            tap_canonical_key(rt, VK_ESCAPE, require_fresh=False, sleep=sleep_fn)
            actions.append('esc_for_game_menu')

        sleep_fn(0.05)
        state = _read_state(rt, read_state_fn)
        blockers = _ui_blockers(state)

    if blockers:
        return dict(
            ok=False,
            cleared=False,
            attempts=attempts,
            actions=tuple(actions),
            blockers=blockers,
            reason='ui_focus_blocked',
            state=state,
        )
    return dict(
        ok=True,
        cleared=True,
        attempts=attempts,
        actions=tuple(actions),
        blockers=(),
        reason='ui_dismissed',
        state=state,
    )


# ---------------------------------------------------------------------------
# 3D world-space waypoint walker & full Deeprun Tram transit state machine
# ---------------------------------------------------------------------------

def _resolve_pos(
    state: dict,
    read_world_xyz_fn: Callable[[dict], Sequence[float] | None] | None,
) -> tuple[float, float, float] | None:
    if read_world_xyz_fn is not None:
        raw = read_world_xyz_fn(state)
        if raw is not None and len(raw) >= 3:
            return (float(raw[0]), float(raw[1]), float(raw[2]))
    return extract_world_xyz(state)


def walk_world_waypoints_3d(
    rt: Any,
    waypoints_world: Sequence[tuple[float, float, float]],
    *,
    read_state_fn: Callable[[], dict | None] | None = None,
    read_world_xyz_fn: Callable[[dict], Sequence[float] | None] | None = None,
    arrival_radius_yd: float = 2.5,
    heading_tolerance_rad: float = 0.14,
    stop_if: Callable[[dict], bool] | None = None,
    trench_guard: bool = False,
    step_hold_s: float = 0.30,
    turn_pulse_s: float = 0.08,
    max_steps: int = 160,
    dismiss_lua_error_fn: Callable[[dict], Any] | None = None,
    dismiss_popup_fn: Callable[[dict], Any] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> dict:
    """Walk an ordered sequence of 3D world waypoints inside Deeprun Tram using canonical keys.

    Runs `ensure_pre_motion_ui_hygiene` BEFORE pressing any movement key, turns
    with canonical `VK_LEFT`/`VK_RIGHT`, moves forward with `VK_W`, and ALWAYS
    releases any held key in `finally` (HR-019(d)).
    """
    pts = tuple(_to_xyz(p) for p in waypoints_world)
    if not pts:
        return dict(ok=True, reason='empty_waypoints', reached_idx=-1, steps=0, state={})

    hygiene = ensure_pre_motion_ui_hygiene(
        rt,
        read_state_fn=read_state_fn,
        dismiss_lua_error_fn=dismiss_lua_error_fn,
        dismiss_popup_fn=dismiss_popup_fn,
        sleep=sleep,
    )
    if not hygiene['ok']:
        return dict(
            ok=False,
            reason=hygiene['reason'],
            ui_hygiene=hygiene,
            reached_idx=-1,
            steps=0,
            state=hygiene['state'],
        )

    sleep_fn = sleep if sleep is not None else getattr(rt, 'sleep', time.sleep)
    state = hygiene['state']
    wp_idx = 0
    steps = 0
    held_keys: set[int] = set()

    def _key_down(vk: int) -> None:
        send_canonical_key(rt, vk, True)
        held_keys.add(vk)

    def _key_up(vk: int) -> None:
        if vk in held_keys:
            try:
                send_canonical_key(rt, vk, False, require_fresh=False)
            finally:
                held_keys.discard(vk)

    try:
        while wp_idx < len(pts) and steps < max(1, int(max_steps)):
            if stop_if is not None and stop_if(state):
                return dict(
                    ok=True,
                    reason='stop_condition',
                    reached_idx=wp_idx,
                    steps=steps,
                    ui_hygiene=hygiene,
                    state=state,
                )

            pos = _resolve_pos(state, read_world_xyz_fn)
            if pos is None:
                return dict(
                    ok=False,
                    reason='missing_world_xyz',
                    reached_idx=wp_idx - 1,
                    steps=steps,
                    ui_hygiene=hygiene,
                    state=state,
                )

            if trench_guard and is_in_track_trench(pos):
                return dict(
                    ok=False,
                    reason='dropped_into_trench',
                    reached_idx=wp_idx - 1,
                    steps=steps,
                    pos_xyz=pos,
                    ui_hygiene=hygiene,
                    state=state,
                )

            # Advance through any waypoints already within arrival radius.
            while wp_idx < len(pts) and world_dist_2d(pos, pts[wp_idx]) <= float(arrival_radius_yd):
                wp_idx += 1
            if wp_idx >= len(pts):
                return dict(
                    ok=True,
                    reason='arrived',
                    reached_idx=len(pts) - 1,
                    steps=steps,
                    ui_hygiene=hygiene,
                    state=state,
                )

            goal = pts[wp_idx]
            facing = float(state.get('facing', 0.0) or 0.0)
            desired = world_heading_to(pos, goal)
            err = _angle_diff(desired, facing)
            steps += 1

            if abs(err) > float(heading_tolerance_rad):
                _key_up(VK_W)
                turn_vk = VK_LEFT if err > 0.0 else VK_RIGHT
                pulse = min(float(turn_pulse_s), max(0.03, abs(err) / 3.14 * 0.25))
                _key_down(turn_vk)
                try:
                    sleep_fn(pulse)
                finally:
                    _key_up(turn_vk)
            else:
                dist = world_dist_2d(pos, goal)
                hold = min(float(step_hold_s), max(0.06, dist / 7.0))
                _key_down(VK_W)
                try:
                    sleep_fn(hold)
                finally:
                    _key_up(VK_W)

            state = _read_state(rt, read_state_fn)
            # Re-verify UI didn't pop open mid-walk.
            if _ui_blockers(state):
                _key_up(VK_W)
                re_hygiene = ensure_pre_motion_ui_hygiene(
                    rt,
                    read_state_fn=read_state_fn,
                    dismiss_lua_error_fn=dismiss_lua_error_fn,
                    dismiss_popup_fn=dismiss_popup_fn,
                    sleep=sleep_fn,
                )
                if not re_hygiene['ok']:
                    return dict(
                        ok=False,
                        reason=re_hygiene['reason'],
                        reached_idx=wp_idx - 1,
                        steps=steps,
                        ui_hygiene=re_hygiene,
                        state=re_hygiene['state'],
                    )
                state = re_hygiene['state']

        if stop_if is not None and stop_if(state):
            return dict(
                ok=True,
                reason='stop_condition',
                reached_idx=wp_idx,
                steps=steps,
                ui_hygiene=hygiene,
                state=state,
            )

        return dict(
            ok=False,
            reason='max_steps_exceeded',
            reached_idx=wp_idx - 1,
            steps=steps,
            ui_hygiene=hygiene,
            state=state,
        )
    finally:
        for vk in tuple(held_keys):
            _key_up(vk)


def _call_ok(res: Any) -> bool:
    if isinstance(res, dict):
        return bool(res.get('ok', False))
    return bool(res)


def navigate_deeprun_tram(
    rt: Any = None,
    direction: str = 'sw_to_if',
    *,
    track: str = 'east',
    mode: str = 'tram_ride',
    read_state_fn: Callable[[], dict | None] | None = None,
    read_world_xyz_fn: Callable[[dict], Sequence[float] | None] | None = None,
    walk_waypoints_fn: Callable[..., dict | bool] | None = None,
    wait_for_tram_fn: Callable[[DeeprunTramPlan, dict], dict | bool] | None = None,
    board_tram_fn: Callable[[DeeprunTramPlan, dict], dict | bool] | None = None,
    wait_for_arrival_fn: Callable[[DeeprunTramPlan, dict], dict | bool] | None = None,
    dismiss_lua_error_fn: Callable[[dict], Any] | None = None,
    dismiss_popup_fn: Callable[[dict], Any] | None = None,
    data: DeeprunTramData | None = None,
    arrival_y_tolerance: float = 60.0,
    ride_timeout_s: float = 180.0,
    poll_s: float = 0.5,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] | None = None,
) -> dict:
    """Reusable, deterministic 3D Deeprun Tram navigator (both directions + trench recovery).

    Flow:
      0. Pre-motion UI hygiene (`ensure_pre_motion_ui_hygiene`) — clears Lua Error,
         popup, chat focus, or game menu before any movement.
      1. If already outside map 369 (`map_id == 0`), returns `already_exited_tram`.
      2. If in the track trench (`z <= -8.0`), runs deterministic 3D trench-ramp
         recovery (`build_trench_recovery_path`) directly to the exit portal.
      3. In `'tunnel_walk'` mode, walks the full validated `.mmap` tunnel path.
      4. In `'tram_ride'` mode (default):
         a) Walks exact 3D platform boarding path from portal spawn to boarding point
            (`(16.5, 2490.91)` or `(16.5, 10.5)`).
         b) Waits for tram, boards deterministically, rides until arrival near
            `plan.expected_arrival_y` (`10.5` or `2490.91`).
         c) If ever dropped into the track trench during boarding, ride, or disembark,
            automatically recovers via 3D trench-ramp path to exit portal.
         d) Walks straight-line exit path into `AT 2166` `(76.03, 10.5)` or
            `AT 2171` `(80.16, 2490.88)`.
    """
    tram_data = data if data is not None else load_deeprun_tram_data()
    plan = plan_deeprun_tram_transit(direction, track=track, mode=mode, data=tram_data)
    sleep_fn = sleep if sleep is not None else getattr(rt, 'sleep', time.sleep)
    phases: list[str] = []

    def _exited_tram(st: dict) -> bool:
        return st.get('map_id') is not None and int(st['map_id']) == plan.expected_exit_map_id

    def _walk(
        waypoints: tuple[tuple[float, float, float], ...],
        *,
        label: str,
        trench_guard: bool = False,
        stop_on_exit: bool = False,
    ) -> dict:
        if walk_waypoints_fn is not None:
            res = walk_waypoints_fn(
                waypoints,
                label=label,
                trench_guard=trench_guard,
                stop_on_exit=stop_on_exit,
            )
            if isinstance(res, dict):
                return res
            return dict(ok=bool(res), reason='ok' if res else f'{label}_failed')
        return walk_world_waypoints_3d(
            rt,
            waypoints,
            read_state_fn=read_state_fn,
            read_world_xyz_fn=read_world_xyz_fn,
            stop_if=(_exited_tram if stop_on_exit else None),
            trench_guard=trench_guard,
            dismiss_lua_error_fn=dismiss_lua_error_fn,
            dismiss_popup_fn=dismiss_popup_fn,
            sleep=sleep_fn,
        )

    def _run_trench_recovery(cur_pos: tuple[float, float, float]) -> dict:
        rec_path = build_trench_recovery_path(cur_pos, direction=plan.direction, data=tram_data)
        phases.append('trench_ramp_recovery')
        rec_res = _walk(
            rec_path,
            label='trench_ramp_recovery',
            trench_guard=False,
            stop_on_exit=True,
        )
        final_st = _read_state(rt, read_state_fn)
        ok = _call_ok(rec_res) or _exited_tram(final_st)
        return dict(
            ok=ok,
            direction=plan.direction,
            track=plan.track,
            mode=plan.mode,
            reason='exited_via_trench_ramp_recovery' if ok else (rec_res.get('reason') or 'trench_recovery_failed'),
            phases_completed=tuple(phases),
            ui_hygiene=hygiene,
            trench_recovery_used=True,
            trench_recovery_path=rec_path,
            exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
            final_state=final_st,
        )

    # 0. Pre-motion UI hygiene BEFORE any movement key.
    hygiene = ensure_pre_motion_ui_hygiene(
        rt,
        read_state_fn=read_state_fn,
        dismiss_lua_error_fn=dismiss_lua_error_fn,
        dismiss_popup_fn=dismiss_popup_fn,
        sleep=sleep_fn,
    )
    phases.append('ui_hygiene')
    if not hygiene['ok']:
        return dict(
            ok=False,
            direction=plan.direction,
            track=plan.track,
            mode=plan.mode,
            reason='ui_focus_blocked',
            phases_completed=tuple(phases),
            ui_hygiene=hygiene,
            trench_recovery_used=False,
            trench_recovery_path=(),
            exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
            final_state=hygiene['state'],
        )

    state = hygiene['state']
    if _exited_tram(state):
        return dict(
            ok=True,
            direction=plan.direction,
            track=plan.track,
            mode=plan.mode,
            reason='already_exited_tram',
            phases_completed=tuple(phases),
            ui_hygiene=hygiene,
            trench_recovery_used=False,
            trench_recovery_path=(),
            exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
            final_state=state,
        )

    pos = _resolve_pos(state, read_world_xyz_fn)
    if pos is not None and is_in_track_trench(pos):
        return _run_trench_recovery(pos)

    # Full tunnel walk mode (immune to tram timing desyncs).
    if plan.mode == 'tunnel_walk':
        phases.append('tunnel_walk')
        t_res = _walk(
            plan.tunnel_walk_path_world,
            label='tunnel_walk',
            trench_guard=False,
            stop_on_exit=True,
        )
        final_st = _read_state(rt, read_state_fn)
        ok = _call_ok(t_res) or _exited_tram(final_st)
        return dict(
            ok=ok,
            direction=plan.direction,
            track=plan.track,
            mode=plan.mode,
            reason='exited_via_tunnel_walk' if ok else (t_res.get('reason') or 'tunnel_walk_failed'),
            phases_completed=tuple(phases),
            ui_hygiene=hygiene,
            trench_recovery_used=False,
            trench_recovery_path=(),
            exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
            final_state=final_st,
        )

    # Tram ride mode: check whether we are still at the departure station.
    already_at_destination_end = (
        pos is not None
        and abs(pos[1] - plan.expected_arrival_y) <= float(arrival_y_tolerance)
    )

    if not already_at_destination_end:
        # 1. Walk from portal spawn to platform boarding point.
        phases.append('walk_to_boarding')
        b_res = _walk(
            plan.boarding_path_world,
            label='walk_to_boarding',
            trench_guard=True,
            stop_on_exit=False,
        )
        state = _read_state(rt, read_state_fn)
        pos = _resolve_pos(state, read_world_xyz_fn) or b_res.get('pos_xyz')
        if (b_res.get('reason') == 'dropped_into_trench') or (pos is not None and is_in_track_trench(pos)):
            assert pos is not None
            return _run_trench_recovery(pos)
        if not _call_ok(b_res):
            return dict(
                ok=False,
                direction=plan.direction,
                track=plan.track,
                mode=plan.mode,
                reason=b_res.get('reason') or 'boarding_walk_failed',
                phases_completed=tuple(phases),
                ui_hygiene=hygiene,
                trench_recovery_used=False,
                trench_recovery_path=(),
                exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
                final_state=state,
            )

        # 2. Wait for tram & board.
        if wait_for_tram_fn is not None:
            phases.append('wait_for_tram')
            w_res = wait_for_tram_fn(plan, state)
            if not _call_ok(w_res):
                return dict(
                    ok=False,
                    direction=plan.direction,
                    track=plan.track,
                    mode=plan.mode,
                    reason=(w_res.get('reason') if isinstance(w_res, dict) else None) or 'tram_wait_failed',
                    phases_completed=tuple(phases),
                    ui_hygiene=hygiene,
                    trench_recovery_used=False,
                    trench_recovery_path=(),
                    exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
                    final_state=_read_state(rt, read_state_fn),
                )

        phases.append('board_tram')
        if board_tram_fn is not None:
            bd_res = board_tram_fn(plan, _read_state(rt, read_state_fn))
            if not _call_ok(bd_res):
                st_after = _read_state(rt, read_state_fn)
                pos_after = _resolve_pos(st_after, read_world_xyz_fn)
                if pos_after is not None and is_in_track_trench(pos_after):
                    return _run_trench_recovery(pos_after)
                return dict(
                    ok=False,
                    direction=plan.direction,
                    track=plan.track,
                    mode=plan.mode,
                    reason=(bd_res.get('reason') if isinstance(bd_res, dict) else None) or 'board_tram_failed',
                    phases_completed=tuple(phases),
                    ui_hygiene=hygiene,
                    trench_recovery_used=False,
                    trench_recovery_path=(),
                    exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
                    final_state=st_after,
                )
        elif rt is not None:
            # Default canonical forward step onto east/west tram car deck.
            tap_canonical_key(rt, VK_W, duration_s=0.45, sleep=sleep_fn)

        # Check whether boarding stepped into the track trench (e.g. tram departed).
        state = _read_state(rt, read_state_fn)
        pos = _resolve_pos(state, read_world_xyz_fn)
        if pos is not None and is_in_track_trench(pos):
            return _run_trench_recovery(pos)

        # 3. Deterministic tram ride wait until destination station Y is reached.
        phases.append('ride_tram')
        if wait_for_arrival_fn is not None:
            arr_res = wait_for_arrival_fn(plan, state)
            if not _call_ok(arr_res):
                st_after = _read_state(rt, read_state_fn)
                pos_after = _resolve_pos(st_after, read_world_xyz_fn)
                if pos_after is not None and is_in_track_trench(pos_after):
                    return _run_trench_recovery(pos_after)
                return dict(
                    ok=False,
                    direction=plan.direction,
                    track=plan.track,
                    mode=plan.mode,
                    reason=(arr_res.get('reason') if isinstance(arr_res, dict) else None) or 'tram_ride_failed',
                    phases_completed=tuple(phases),
                    ui_hygiene=hygiene,
                    trench_recovery_used=False,
                    trench_recovery_path=(),
                    exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
                    final_state=st_after,
                )
        else:
            deadline = clock() + float(ride_timeout_s)
            arrived = False
            while clock() <= deadline:
                state = _read_state(rt, read_state_fn)
                pos = _resolve_pos(state, read_world_xyz_fn)
                if pos is not None and is_in_track_trench(pos):
                    return _run_trench_recovery(pos)
                if pos is not None and abs(pos[1] - plan.expected_arrival_y) <= float(arrival_y_tolerance):
                    arrived = True
                    break
                sleep_fn(float(poll_s))
            if not arrived:
                return dict(
                    ok=False,
                    direction=plan.direction,
                    track=plan.track,
                    mode=plan.mode,
                    reason='tram_ride_timeout',
                    phases_completed=tuple(phases),
                    ui_hygiene=hygiene,
                    trench_recovery_used=False,
                    trench_recovery_path=(),
                    exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
                    final_state=state,
                )

    # 4. Disembark & straight-line exit to AT 2166 (76.03, 10.5) or AT 2171 (80.16, 2490.88).
    state = _read_state(rt, read_state_fn)
    pos = _resolve_pos(state, read_world_xyz_fn)
    if pos is not None and is_in_track_trench(pos):
        return _run_trench_recovery(pos)

    phases.append('disembark_and_exit')
    ex_res = _walk(
        plan.exit_path_world,
        label='disembark_and_exit',
        trench_guard=True,
        stop_on_exit=True,
    )
    final_st = _read_state(rt, read_state_fn)
    final_pos = _resolve_pos(final_st, read_world_xyz_fn) or ex_res.get('pos_xyz')
    if (ex_res.get('reason') == 'dropped_into_trench') or (final_pos is not None and is_in_track_trench(final_pos)):
        assert final_pos is not None
        return _run_trench_recovery(final_pos)

    ok = _call_ok(ex_res) or _exited_tram(final_st)
    return dict(
        ok=ok,
        direction=plan.direction,
        track=plan.track,
        mode=plan.mode,
        reason='exited_tram' if ok else (ex_res.get('reason') or 'exit_walk_failed'),
        phases_completed=tuple(phases),
        ui_hygiene=hygiene,
        trench_recovery_used=False,
        trench_recovery_path=(),
        exit_portal_areatrigger_id=plan.exit_portal.areatrigger_id,
        final_state=final_st,
    )


__all__ = [
    'DEEPRUN_TRAM_MAP_ID',
    'IF_STATION_Y',
    'IF_TRENCH_RAMP_RECOVERY_WORLD',
    'STATION_MIDPOINT_Y',
    'SW_STATION_Y',
    'SW_TRENCH_RAMP_RECOVERY_WORLD',
    'TRENCH_Z_THRESHOLD',
    'VALID_DIRECTIONS',
    'VALID_TRACKS',
    'VALID_TRANSIT_MODES',
    'DeeprunTramData',
    'DeeprunTramPlan',
    'TramPortalSpec',
    'build_trench_recovery_path',
    'ensure_pre_motion_ui_hygiene',
    'extract_world_xyz',
    'is_in_deeprun_tram',
    'is_in_track_trench',
    'load_deeprun_tram_data',
    'navigate_deeprun_tram',
    'plan_deeprun_tram_transit',
    'send_canonical_key',
    'tap_canonical_key',
    'walk_world_waypoints_3d',
    'world_dist_2d',
    'world_dist_3d',
    'world_heading_to',
]
