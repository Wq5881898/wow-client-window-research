"""Overland & mixed-mode transit planning and pure mockable executor (Stage R4-C).

Design principle (2026-12-25):
  - Regular outdoor recovery and hub-to-zone transit default to `detour_3d`
    (`Detour3DNavigator`), replacing brittle legacy hardcoded escape corridors.
  - Where a verified dense manual 3D reference route exists (e.g. STV, Dustwallow,
    Tanaris, Winterspring), prefer `manual_3d_route` over coarse straight lines.
  - Inside narrow indoor / spiral ramp geometry (e.g. Theramore Mage Tower,
    Stormwind Mage Tower), prefer `indoor_route` dispatched to `indoor_fn`.

Enforces HR-005: runs `combat_guard_fn` before EVERY segment and aborts
immediately if combat is unhandled.
"""
from __future__ import annotations

from dataclasses import dataclass
import inspect
from typing import Callable


VALID_TRANSIT_MODES: tuple[str, ...] = ('manual_3d_route', 'detour_3d', 'indoor_route')


@dataclass(frozen=True)
class TransitSegment:
    """One contiguous segment of an overland or mixed-mode transit plan."""

    label: str
    mode: str
    waypoints_world: tuple[tuple[float, ...], ...]
    route_ref: str | None = None
    max_slope_deg: float = 44.0

    def __post_init__(self) -> None:
        if self.mode not in VALID_TRANSIT_MODES:
            raise ValueError(
                f'invalid transit mode {self.mode!r}; expected one of {VALID_TRANSIT_MODES}'
            )
        if float(self.max_slope_deg) <= 0.0:
            raise ValueError(f'max_slope_deg must be > 0, got {self.max_slope_deg!r}')


@dataclass(frozen=True)
class TransitPlan:
    """Multi-segment overland transit plan between two locations on a continent."""

    from_label: str
    to_label: str
    map_id: int
    segments: tuple[TransitSegment, ...]
    gold_reference: bool = False


def select_transit_mode(
    *,
    has_manual_3d_route: bool = False,
    indoor_route_key: str | None = None,
) -> str:
    """Choose the preferred transit execution mode.

    Precedence: `'indoor_route'` > `'manual_3d_route'` > `'detour_3d'`.
    """
    if indoor_route_key is not None and str(indoor_route_key).strip():
        return 'indoor_route'
    if has_manual_3d_route:
        return 'manual_3d_route'
    return 'detour_3d'


def build_transit_segment(
    label: str,
    waypoints_world: tuple[tuple[float, ...], ...],
    *,
    route_ref: str | None = None,
    indoor_route_key: str | None = None,
    max_slope_deg: float = 44.0,
) -> TransitSegment:
    """Build a `TransitSegment` with automatic mode selection."""
    mode = select_transit_mode(
        has_manual_3d_route=bool(route_ref),
        indoor_route_key=indoor_route_key,
    )
    resolved_ref = indoor_route_key if mode == 'indoor_route' else route_ref
    return TransitSegment(
        label=label,
        mode=mode,
        waypoints_world=tuple(waypoints_world),
        route_ref=resolved_ref,
        max_slope_deg=max_slope_deg,
    )


def _call_succeeded(result) -> bool:
    if isinstance(result, dict):
        return bool(result.get('ok', False))
    return bool(result)


def _invoke_combat_guard(combat_guard_fn: Callable, segment: TransitSegment):
    """Invoke `combat_guard_fn(segment)`, or `combat_guard_fn()` for 0-arg callables."""
    try:
        sig = inspect.signature(combat_guard_fn)
    except (TypeError, ValueError):
        return combat_guard_fn(segment)
    params = list(sig.parameters.values())
    accepts_positional = any(
        p.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for p in params
    )
    if accepts_positional:
        return combat_guard_fn(segment)
    return combat_guard_fn()


def run_overland_transit(
    plan: TransitPlan,
    *,
    walk_fn: Callable | None,
    combat_guard_fn: Callable | None = None,
    indoor_fn: Callable | None = None,
) -> dict:
    """Execute a `TransitPlan` segment-by-segment via pure injectable callbacks.

    Enforces HR-005: runs `combat_guard_fn` before EVERY segment and aborts
    immediately on guard failure so combat is never left unhandled.
    Dispatches `'indoor_route'` segments to `indoor_fn` (failing explicitly with
    `reason='indoor_fn_required'` when omitted) and `'manual_3d_route'` /
    `'detour_3d'` segments to `walk_fn`.
    """
    segments = tuple(plan.segments)
    total_segments = len(segments)
    completed_segments = 0
    modes_used: list[str] = []

    for segment in segments:
        if segment.mode not in VALID_TRANSIT_MODES:
            return {
                'ok': False,
                'completed_segments': completed_segments,
                'total_segments': total_segments,
                'failed_segment': segment.label,
                'reason': 'invalid_transit_mode',
                'modes_used': tuple(modes_used),
            }

        if combat_guard_fn is not None:
            guard_res = _invoke_combat_guard(combat_guard_fn, segment)
            if not _call_succeeded(guard_res):
                return {
                    'ok': False,
                    'completed_segments': completed_segments,
                    'total_segments': total_segments,
                    'failed_segment': segment.label,
                    'reason': 'combat_guard_failed',
                    'modes_used': tuple(modes_used),
                }

        if segment.mode == 'indoor_route':
            if indoor_fn is None:
                return {
                    'ok': False,
                    'completed_segments': completed_segments,
                    'total_segments': total_segments,
                    'failed_segment': segment.label,
                    'reason': 'indoor_fn_required',
                    'modes_used': tuple(modes_used),
                }
            seg_res = indoor_fn(segment)
            fail_reason = 'indoor_segment_failed'
        else:
            if walk_fn is None:
                return {
                    'ok': False,
                    'completed_segments': completed_segments,
                    'total_segments': total_segments,
                    'failed_segment': segment.label,
                    'reason': 'walk_fn_required',
                    'modes_used': tuple(modes_used),
                }
            seg_res = walk_fn(segment)
            fail_reason = 'segment_failed'

        if not _call_succeeded(seg_res):
            return {
                'ok': False,
                'completed_segments': completed_segments,
                'total_segments': total_segments,
                'failed_segment': segment.label,
                'reason': fail_reason,
                'modes_used': tuple(modes_used),
            }

        completed_segments += 1
        modes_used.append(segment.mode)

    return {
        'ok': True,
        'completed_segments': completed_segments,
        'total_segments': total_segments,
        'failed_segment': None,
        'reason': 'ok',
        'modes_used': tuple(modes_used),
    }
