"""Continent-aware Flight Master graph planning & pure mockable executor (Stage R4-C).

Backed directly by `town.FLIGHT_MASTER_PROFILES` and `zone_registry.load_zone_registry()`
with zero duplicated NPC or zone coordinates. Enforces HR-017 (<= 3.0 yd approach gate
before Flight Master interaction and explicit unlock tracking for unvisited flight nodes).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from ..town import FLIGHT_MASTER_PROFILES, resolve_flight_master_profile
from ..town_registry import FlightMasterSpec
from ..zone_registry import load_zone_registry


@dataclass(frozen=True)
class FlightLeg:
    """A single same-continent Flight Master taxi leg."""

    from_key: str
    to_key: str
    from_node_id: int
    to_node_id: int
    map_id: int
    node_name: str


def _call_succeeded(result) -> bool:
    if isinstance(result, dict):
        return bool(result.get('ok', False))
    return bool(result)


def resolve_flight_node(key_or_zone) -> FlightMasterSpec:
    """Resolve a `FlightMasterSpec` by profile key, alias, taxi_node_id, or zone key/hash."""
    if isinstance(key_or_zone, FlightMasterSpec):
        return key_or_zone
    try:
        return resolve_flight_master_profile(key_or_zone)
    except KeyError:
        pass

    zones = load_zone_registry()
    if isinstance(key_or_zone, int) and not isinstance(key_or_zone, bool):
        for zspec in zones.values():
            if zspec.zone_hash == key_or_zone and zspec.flight_master_key:
                return FLIGHT_MASTER_PROFILES[zspec.flight_master_key]
    else:
        norm = str(key_or_zone or '').strip().lower()
        zspec = zones.get(norm)
        if zspec is not None and zspec.flight_master_key:
            return FLIGHT_MASTER_PROFILES[zspec.flight_master_key]

    known = ', '.join(sorted(FLIGHT_MASTER_PROFILES))
    raise KeyError(f'unknown flight node or zone {key_or_zone!r}; known nodes: {known}')


def flight_node_for_zone(zone_key_or_hash) -> FlightMasterSpec | None:
    """Return the primary `FlightMasterSpec` registered for a zone in `zones_v2.json`."""
    zones = load_zone_registry()
    if isinstance(zone_key_or_hash, int) and not isinstance(zone_key_or_hash, bool):
        for zspec in zones.values():
            if zspec.zone_hash == zone_key_or_hash:
                fm_key = zspec.flight_master_key
                return FLIGHT_MASTER_PROFILES.get(fm_key) if fm_key else None
        return None
    norm = str(zone_key_or_hash or '').strip().lower()
    zspec = zones.get(norm)
    if zspec is None or not zspec.flight_master_key:
        return None
    return FLIGHT_MASTER_PROFILES.get(zspec.flight_master_key)


def list_continent_flight_nodes(map_id: int) -> tuple[FlightMasterSpec, ...]:
    """Return all registered flight master profiles on continent `map_id`, sorted by key."""
    target_map = int(map_id)
    return tuple(
        FLIGHT_MASTER_PROFILES[k]
        for k in sorted(FLIGHT_MASTER_PROFILES)
        if int(FLIGHT_MASTER_PROFILES[k].map_id) == target_map
    )


def _normalize_unlocked_keys(unlocked_keys: Iterable) -> set[str]:
    out: set[str] = set()
    for item in unlocked_keys:
        try:
            out.add(resolve_flight_node(item).key)
        except KeyError:
            norm = str(item or '').strip().lower()
            if norm:
                out.add(norm)
    return out


def same_continent(from_key, to_key) -> bool:
    """Return True if both flight nodes share the same continent `map_id`."""
    from_spec = resolve_flight_node(from_key)
    to_spec = resolve_flight_node(to_key)
    return int(from_spec.map_id) == int(to_spec.map_id)


def plan_flight(from_key, to_key, *, unlocked_keys=None) -> dict:
    """Plan a direct flight between two registered Flight Masters.

    - Same node -> `already_at_destination` with empty legs.
    - Cross-continent (`map_id` mismatch) -> `cross_continent_requires_transport` with `requires_boat=True`.
    - Destination missing from `unlocked_keys` (when provided) -> `destination_flight_not_unlocked`
      with `unlock_required=<to_key>` (HR-017).
    - Otherwise -> `direct_flight_planned` with a single `FlightLeg`.
    """
    from_spec = resolve_flight_node(from_key)
    to_spec = resolve_flight_node(to_key)

    if from_spec.key == to_spec.key:
        return {
            'ok': True,
            'legs': (),
            'requires_boat': False,
            'reason': 'already_at_destination',
        }

    from_map = int(from_spec.map_id)
    to_map = int(to_spec.map_id)
    if from_map != to_map:
        return {
            'ok': False,
            'legs': (),
            'requires_boat': True,
            'reason': 'cross_continent_requires_transport',
            'from_map_id': from_map,
            'to_map_id': to_map,
        }

    if unlocked_keys is not None:
        unlocked_set = _normalize_unlocked_keys(unlocked_keys)
        if to_spec.key not in unlocked_set:
            return {
                'ok': False,
                'legs': (),
                'requires_boat': False,
                'reason': 'destination_flight_not_unlocked',
                'unlock_required': to_spec.key,
            }

    leg = FlightLeg(
        from_key=from_spec.key,
        to_key=to_spec.key,
        from_node_id=int(from_spec.taxi_node_id),
        to_node_id=int(to_spec.taxi_node_id),
        map_id=from_map,
        node_name=to_spec.node_name,
    )
    return {
        'ok': True,
        'legs': (leg,),
        'requires_boat': False,
        'reason': 'direct_flight_planned',
    }


def _check_approach_gate(
    approach_fn: Callable | None,
    node_key: str,
    max_npc_dist_yd: float,
) -> tuple[bool, str]:
    if approach_fn is None:
        return True, 'ok'
    res = approach_fn(node_key, max_npc_dist_yd=max_npc_dist_yd)
    if not _call_succeeded(res):
        return False, 'approach_failed'
    if isinstance(res, dict) and res.get('distance_yd') is not None:
        if float(res['distance_yd']) > max_npc_dist_yd:
            return False, 'npc_too_far'
    return True, 'ok'


def execute_flight_plan(
    plan: dict,
    *,
    unlock_fn: Callable | None = None,
    fly_fn: Callable | None = None,
    approach_fn: Callable | None = None,
    max_npc_dist_yd: float = 3.0,
) -> dict:
    """Pure, mockable executor for a `plan_flight()` result enforcing HR-017.

    - Enforces `max_npc_dist_yd` (default 3.0 yd) via `approach_fn` before interacting
      with a Flight Master (both for unlocking and for flying).
    - Calls `unlock_fn(unlock_key)` when `plan['unlock_required']` is set.
    - Calls `fly_fn(leg)` for each `FlightLeg`, stopping cleanly on the first failure.
    """
    max_dist = float(max_npc_dist_yd)
    if max_dist <= 0.0:
        raise ValueError(f'max_npc_dist_yd must be > 0, got {max_npc_dist_yd!r}')

    legs = tuple(plan.get('legs') or ())
    total_legs = len(legs)
    unlock_key = plan.get('unlock_required')
    unlocked = False

    if unlock_key:
        if unlock_fn is None:
            return {
                'ok': False,
                'reason': 'unlock_fn_required',
                'requires_boat': False,
                'unlocked': False,
                'unlock_required': unlock_key,
                'completed_legs': 0,
                'total_legs': total_legs,
                'failed_leg': None,
            }
        approach_ok, approach_reason = _check_approach_gate(approach_fn, unlock_key, max_dist)
        if not approach_ok:
            return {
                'ok': False,
                'reason': approach_reason,
                'requires_boat': False,
                'unlocked': False,
                'unlock_required': unlock_key,
                'completed_legs': 0,
                'total_legs': total_legs,
                'failed_leg': None,
            }
        unlock_res = unlock_fn(unlock_key)
        if not _call_succeeded(unlock_res):
            return {
                'ok': False,
                'reason': 'unlock_failed',
                'requires_boat': False,
                'unlocked': False,
                'unlock_required': unlock_key,
                'completed_legs': 0,
                'total_legs': total_legs,
                'failed_leg': None,
            }
        unlocked = True
        if total_legs == 0:
            return {
                'ok': True,
                'reason': 'flight_node_unlocked',
                'requires_boat': False,
                'unlocked': True,
                'unlock_required': unlock_key,
                'completed_legs': 0,
                'total_legs': 0,
                'failed_leg': None,
            }

    if not unlocked and not plan.get('ok', False):
        return {
            'ok': False,
            'reason': str(plan.get('reason', 'plan_not_executable')),
            'requires_boat': bool(plan.get('requires_boat', False)),
            'unlocked': False,
            'completed_legs': 0,
            'total_legs': total_legs,
            'failed_leg': None,
        }

    if total_legs == 0:
        return {
            'ok': True,
            'reason': str(plan.get('reason', 'already_at_destination')),
            'requires_boat': False,
            'unlocked': unlocked,
            'completed_legs': 0,
            'total_legs': 0,
            'failed_leg': None,
        }

    if fly_fn is None:
        return {
            'ok': False,
            'reason': 'fly_fn_required',
            'requires_boat': False,
            'unlocked': unlocked,
            'completed_legs': 0,
            'total_legs': total_legs,
            'failed_leg': legs[0],
        }

    completed_legs = 0
    for leg in legs:
        approach_ok, approach_reason = _check_approach_gate(approach_fn, leg.from_key, max_dist)
        if not approach_ok:
            return {
                'ok': False,
                'reason': approach_reason,
                'requires_boat': False,
                'unlocked': unlocked,
                'completed_legs': completed_legs,
                'total_legs': total_legs,
                'failed_leg': leg,
            }
        fly_res = fly_fn(leg)
        if not _call_succeeded(fly_res):
            return {
                'ok': False,
                'reason': 'fly_failed',
                'requires_boat': False,
                'unlocked': unlocked,
                'completed_legs': completed_legs,
                'total_legs': total_legs,
                'failed_leg': leg,
            }
        completed_legs += 1

    return {
        'ok': True,
        'reason': 'ok',
        'requires_boat': False,
        'unlocked': unlocked,
        'completed_legs': completed_legs,
        'total_legs': total_legs,
        'failed_leg': None,
    }
