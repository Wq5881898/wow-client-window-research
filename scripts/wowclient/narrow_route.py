"""Unified indoor / narrow-ramp route data registry and step executor (Stage R4-B).

Loads declarative indoor/ramp routes from `routes/indoor_routes_v1.json`,
resolves per-step Z-gated arrival tolerances and strafe rules, guards portal
discontinuities so they are never walked as XY lines, and runs a pure,
mockable step-by-step executor with bounded per-step retries.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Callable, Iterator, Sequence

from .navigation import project_segment


_ROUTES_PATH = Path(__file__).parent / 'routes' / 'indoor_routes_v1.json'


@dataclass(frozen=True)
class PortalEdge:
    """Explicit non-walkable portal transition between two waypoint indices."""

    from_idx: int
    to_idx: int
    bidirectional: bool = False
    note: str = ''


@dataclass(frozen=True)
class ZGate:
    """Optional altitude-gated override for arrival radius and detour strafing."""

    z_min: float | None = None
    z_max: float | None = None
    detour_strafe: bool = False
    arrival_radius_yd: float | None = None

    def matches(self, z: float | None) -> bool:
        if z is None:
            return False
        if self.z_min is not None and z < self.z_min:
            return False
        if self.z_max is not None and z > self.z_max:
            return False
        return True


@dataclass(frozen=True)
class IndoorRouteSpec:
    """Declarative specification for a segmented indoor or narrow-ramp route."""

    key: str
    display_name: str
    map_id: int
    zone_hash: int
    waypoints_world: tuple[tuple[float, float, float | None], ...]
    default_arrival_radius_yd: float
    default_detour_strafe: bool = False
    z_gates: tuple[ZGate, ...] = ()
    portal_edges: tuple[PortalEdge, ...] = ()
    max_retries_per_step: int = 2


_CACHE: dict[str, IndoorRouteSpec] | None = None


def _parse_waypoint(raw_wp) -> tuple[float, float, float | None]:
    if not isinstance(raw_wp, (list, tuple)) or len(raw_wp) not in (2, 3):
        raise ValueError(f'invalid waypoint entry: {raw_wp!r}')
    x = float(raw_wp[0])
    y = float(raw_wp[1])
    z = None if len(raw_wp) < 3 or raw_wp[2] is None else float(raw_wp[2])
    return (x, y, z)


def _parse_z_gate(raw_gate: dict) -> ZGate:
    z_min = raw_gate.get('z_min')
    z_max = raw_gate.get('z_max')
    radius = raw_gate.get('arrival_radius_yd')
    return ZGate(
        z_min=None if z_min is None else float(z_min),
        z_max=None if z_max is None else float(z_max),
        detour_strafe=bool(raw_gate.get('detour_strafe', False)),
        arrival_radius_yd=None if radius is None else float(radius),
    )


def _parse_portal_edge(raw_edge: dict, waypoint_count: int) -> PortalEdge:
    from_idx = int(raw_edge['from_idx'])
    to_idx = int(raw_edge['to_idx'])
    if not (0 <= from_idx < waypoint_count and 0 <= to_idx < waypoint_count):
        raise ValueError(
            f'portal edge ({from_idx}, {to_idx}) out of range for {waypoint_count} waypoints'
        )
    return PortalEdge(
        from_idx=from_idx,
        to_idx=to_idx,
        bidirectional=bool(raw_edge.get('bidirectional', False)),
        note=str(raw_edge.get('note', '')),
    )


def load_indoor_routes(force_reload: bool = False) -> dict[str, IndoorRouteSpec]:
    """Load and cache `routes/indoor_routes_v1.json` as `{route_key: IndoorRouteSpec}`."""
    global _CACHE
    if _CACHE is not None and not force_reload:
        return dict(_CACHE)
    raw = json.loads(_ROUTES_PATH.read_text(encoding='utf-8'))
    if raw.get('schema_version') != 1:
        raise ValueError(
            f"unsupported indoor_routes_v1 schema_version: {raw.get('schema_version')!r}"
        )
    out: dict[str, IndoorRouteSpec] = {}
    for key, item in (raw.get('routes') or {}).items():
        norm_key = str(key).strip().lower()
        waypoints = tuple(_parse_waypoint(wp) for wp in item['waypoints_world'])
        if len(waypoints) < 2:
            raise ValueError(f'indoor route {norm_key!r} must have at least 2 waypoints')
        z_gates = tuple(_parse_z_gate(g) for g in (item.get('z_gates') or ()))
        portal_edges = tuple(
            _parse_portal_edge(pe, len(waypoints)) for pe in (item.get('portal_edges') or ())
        )
        max_retries = int(item.get('max_retries_per_step', 2))
        if max_retries < 1:
            raise ValueError(f'max_retries_per_step must be >= 1 for {norm_key!r}')
        out[norm_key] = IndoorRouteSpec(
            key=norm_key,
            display_name=str(item.get('display_name') or norm_key),
            map_id=int(item['map_id']),
            zone_hash=int(item['zone_hash']),
            waypoints_world=waypoints,
            default_arrival_radius_yd=float(item['default_arrival_radius_yd']),
            default_detour_strafe=bool(item.get('default_detour_strafe', False)),
            z_gates=z_gates,
            portal_edges=portal_edges,
            max_retries_per_step=max_retries,
        )
    _CACHE = out
    return dict(out)


def list_indoor_routes() -> tuple[str, ...]:
    """Return sorted keys of all registered indoor/narrow-ramp routes."""
    return tuple(sorted(load_indoor_routes()))


def get_indoor_route(key: str) -> IndoorRouteSpec:
    """Resolve an `IndoorRouteSpec` by route key (case-insensitive)."""
    reg = load_indoor_routes()
    norm = str(key or '').strip().lower()
    if norm not in reg:
        raise KeyError(f'unknown indoor route {key!r}; known: {sorted(reg)}')
    return reg[norm]


def resolve_step_constraints(
    spec: IndoorRouteSpec,
    wp_xyz: Sequence[float | None] | None,
) -> tuple[float, bool]:
    """Return `(arrival_radius_yd, detour_strafe)` for `wp_xyz`, applying matching `z_gates`."""
    z_val: float | None = None
    if wp_xyz is not None and len(wp_xyz) >= 3 and wp_xyz[2] is not None:
        z_val = float(wp_xyz[2])
    if z_val is not None:
        for gate in spec.z_gates:
            if gate.matches(z_val):
                radius = (
                    gate.arrival_radius_yd
                    if gate.arrival_radius_yd is not None
                    else spec.default_arrival_radius_yd
                )
                return (float(radius), bool(gate.detour_strafe))
    return (float(spec.default_arrival_radius_yd), bool(spec.default_detour_strafe))


def is_portal_edge(
    spec: IndoorRouteSpec,
    from_idx: int,
    to_idx: int,
) -> PortalEdge | None:
    """Return the `PortalEdge` connecting `from_idx` and `to_idx`, or `None` if walkable."""
    for edge in spec.portal_edges:
        if edge.from_idx == from_idx and edge.to_idx == to_idx:
            return edge
        if edge.from_idx == to_idx and edge.to_idx == from_idx:
            return edge
    return None


def segment_heading_world(
    start_xyz: Sequence[float | None],
    end_xyz: Sequence[float | None],
) -> float:
    """World-coordinate heading (radians in `[0, 2pi)`) from `start_xyz` to `end_xyz`."""
    return math.atan2(
        float(end_xyz[1]) - float(start_xyz[1]),
        float(end_xyz[0]) - float(start_xyz[0]),
    ) % math.tau


def segment_progress_world(
    point_xy: Sequence[float],
    start_xyz: Sequence[float | None],
    end_xyz: Sequence[float | None],
) -> tuple[float, float, float]:
    """Project `point_xy` onto world segment `start_xyz -> end_xyz`; returns `(along, cross, length)`."""
    return project_segment(
        (float(point_xy[0]), float(point_xy[1])),
        (float(start_xyz[0]), float(start_xyz[1])),
        (float(end_xyz[0]), float(end_xyz[1])),
    )


def _validate_index(idx: int, count: int, name: str) -> int:
    if isinstance(idx, bool) or not isinstance(idx, int):
        raise ValueError(f'{name} must be an integer, got {idx!r}')
    if not (0 <= idx < count):
        raise ValueError(f'{name}={idx} out of range [0, {count - 1}]')
    return idx


def iter_route_steps(
    spec: IndoorRouteSpec,
    direction: str = 'forward',
    start_idx: int | None = None,
    end_idx: int | None = None,
) -> Iterator[
    tuple[
        int,
        int,
        tuple[float, float, float | None],
        tuple[float, float, float | None],
        bool,
    ]
]:
    """Yield `(from_idx, to_idx, start_xyz, end_xyz, is_portal)` along `spec`."""
    if direction not in ('forward', 'reverse'):
        raise ValueError(f"invalid direction {direction!r}; expected 'forward' or 'reverse'")
    count = len(spec.waypoints_world)
    if count == 0:
        raise ValueError(f'route {spec.key!r} has no waypoints')

    if direction == 'forward':
        s = 0 if start_idx is None else _validate_index(start_idx, count, 'start_idx')
        e = count - 1 if end_idx is None else _validate_index(end_idx, count, 'end_idx')
        if s > e:
            raise ValueError(
                f'start_idx ({s}) must be <= end_idx ({e}) for forward traversal'
            )
        indices = range(s, e)
        delta = 1
    else:
        s = count - 1 if start_idx is None else _validate_index(start_idx, count, 'start_idx')
        e = 0 if end_idx is None else _validate_index(end_idx, count, 'end_idx')
        if s < e:
            raise ValueError(
                f'start_idx ({s}) must be >= end_idx ({e}) for reverse traversal'
            )
        indices = range(s, e, -1)
        delta = -1

    for from_idx in indices:
        to_idx = from_idx + delta
        start_xyz = spec.waypoints_world[from_idx]
        end_xyz = spec.waypoints_world[to_idx]
        portal = is_portal_edge(spec, from_idx, to_idx) is not None
        yield (from_idx, to_idx, start_xyz, end_xyz, portal)


def _step_succeeded(result) -> bool:
    if isinstance(result, dict):
        return bool(result.get('ok', False))
    return bool(result)


def follow_indoor_route(
    spec: IndoorRouteSpec,
    step_fn: Callable,
    *,
    direction: str = 'forward',
    start_idx: int | None = None,
    end_idx: int | None = None,
    max_retries_per_step: int | None = None,
    portal_fn: Callable | None = None,
) -> dict:
    """Execute an `IndoorRouteSpec` step-by-step via injectable `step_fn` and `portal_fn`.

    Pure, mockable executor: never touches live WoW directly. Stops immediately
    on any unguarded portal edge or exhausted step retry budget.
    """
    retries = (
        spec.max_retries_per_step
        if max_retries_per_step is None
        else int(max_retries_per_step)
    )
    if retries < 1:
        raise ValueError(f'max_retries_per_step must be >= 1, got {retries!r}')

    steps = list(
        iter_route_steps(
            spec,
            direction=direction,
            start_idx=start_idx,
            end_idx=end_idx,
        )
    )
    total_steps = len(steps)
    if steps:
        last_idx = steps[0][0]
    else:
        count = len(spec.waypoints_world)
        if direction == 'forward':
            last_idx = 0 if start_idx is None else start_idx
        else:
            last_idx = count - 1 if start_idx is None else start_idx

    completed_steps = 0
    attempts_by_step: dict[tuple[int, int], int] = {}

    for from_idx, to_idx, start_xyz, end_xyz, is_portal in steps:
        if is_portal:
            edge = is_portal_edge(spec, from_idx, to_idx)
            assert edge is not None
            is_reverse_of_edge = from_idx == edge.to_idx and to_idx == edge.from_idx
            if is_reverse_of_edge and not edge.bidirectional:
                return {
                    'ok': False,
                    'route_key': spec.key,
                    'direction': direction,
                    'completed_steps': completed_steps,
                    'total_steps': total_steps,
                    'last_idx': last_idx,
                    'reason': 'portal_one_way_blocked',
                    'failed_step': (from_idx, to_idx),
                    'attempts': 0,
                    'attempts_by_step': attempts_by_step,
                }
            if portal_fn is None:
                return {
                    'ok': False,
                    'route_key': spec.key,
                    'direction': direction,
                    'completed_steps': completed_steps,
                    'total_steps': total_steps,
                    'last_idx': last_idx,
                    'reason': 'portal_transition_required',
                    'failed_step': (from_idx, to_idx),
                    'attempts': 0,
                    'attempts_by_step': attempts_by_step,
                }
            portal_result = portal_fn(edge, direction)
            attempts_by_step[(from_idx, to_idx)] = 1
            if not _step_succeeded(portal_result):
                return {
                    'ok': False,
                    'route_key': spec.key,
                    'direction': direction,
                    'completed_steps': completed_steps,
                    'total_steps': total_steps,
                    'last_idx': last_idx,
                    'reason': 'portal_failed',
                    'failed_step': (from_idx, to_idx),
                    'attempts': 1,
                    'attempts_by_step': attempts_by_step,
                }
            completed_steps += 1
            last_idx = to_idx
            continue

        arrival_radius_yd, detour_strafe = resolve_step_constraints(spec, end_xyz)
        step_ok = False
        attempts = 0
        for attempt in range(1, retries + 1):
            attempts = attempt
            result = step_fn(
                from_idx,
                to_idx,
                start_xyz,
                end_xyz,
                arrival_radius_yd=arrival_radius_yd,
                detour_strafe=detour_strafe,
            )
            if _step_succeeded(result):
                step_ok = True
                break
        attempts_by_step[(from_idx, to_idx)] = attempts
        if not step_ok:
            return {
                'ok': False,
                'route_key': spec.key,
                'direction': direction,
                'completed_steps': completed_steps,
                'total_steps': total_steps,
                'last_idx': last_idx,
                'reason': 'step_failed',
                'failed_step': (from_idx, to_idx),
                'attempts': attempts,
                'attempts_by_step': attempts_by_step,
            }
        completed_steps += 1
        last_idx = to_idx

    return {
        'ok': True,
        'route_key': spec.key,
        'direction': direction,
        'completed_steps': completed_steps,
        'total_steps': total_steps,
        'last_idx': last_idx,
        'reason': 'ok',
        'failed_step': None,
        'attempts': 0,
        'attempts_by_step': attempts_by_step,
    }
