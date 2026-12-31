"""Continent-aware Flight Master graph planning & pure mockable executor (Stage R4-C).

Backed directly by `town.FLIGHT_MASTER_PROFILES` and `zone_registry.load_zone_registry()`
with zero duplicated NPC or zone coordinates. Enforces HR-017 (<= 3.0 yd approach gate
before Flight Master interaction and explicit unlock tracking for unvisited flight nodes).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import heapq
from typing import Callable, Iterable

from ..town import FLIGHT_MASTER_PROFILES, resolve_flight_master_profile
from ..town_registry import FlightMasterSpec
from ..zone_registry import load_zone_registry


# Real WotLK 3.3.5a Alliance TaxiPath.dbc undirected adjacency edges
# (Eastern Kingdoms map_id=0 + Kalimdor map_id=1).
_ALLIANCE_TAXI_EDGES: tuple[tuple[str, str], ...] = (
    # Eastern Kingdoms (map_id=0)
    ('stormwind', 'ironforge'),
    ('stormwind', 'sentinel_hill'),
    ('stormwind', 'darkshire'),
    ('stormwind', 'lakeshire'),
    ('stormwind', 'rebel_camp'),
    ('stormwind', 'booty_bay'),
    ('stormwind', 'menethil'),
    ('ironforge', 'thelsamar'),
    ('ironforge', 'menethil'),
    ('ironforge', 'refuge_pointe'),
    ('ironforge', 'southshore'),
    ('ironforge', 'chillwind_camp'),
    ('ironforge', 'aerie_peak'),
    ('ironforge', 'lights_hope'),
    ('sentinel_hill', 'darkshire'),
    ('sentinel_hill', 'lakeshire'),
    ('sentinel_hill', 'rebel_camp'),
    ('sentinel_hill', 'booty_bay'),
    ('lakeshire', 'darkshire'),
    ('darkshire', 'rebel_camp'),
    ('darkshire', 'booty_bay'),
    ('rebel_camp', 'booty_bay'),
    ('thelsamar', 'menethil'),
    ('thelsamar', 'refuge_pointe'),
    ('menethil', 'refuge_pointe'),
    ('menethil', 'southshore'),
    ('refuge_pointe', 'southshore'),
    ('refuge_pointe', 'aerie_peak'),
    ('southshore', 'chillwind_camp'),
    ('southshore', 'aerie_peak'),
    ('chillwind_camp', 'aerie_peak'),
    ('chillwind_camp', 'lights_hope'),
    ('aerie_peak', 'lights_hope'),
    # Kalimdor (map_id=1)
    ('theramore', 'gadgetzan'),
    ('theramore', 'ratchet'),
    ('theramore', 'thalanaar'),
    ('theramore', 'feathermoon'),
    ('theramore', 'nijels_point'),
    ('theramore', 'auberdine'),
    ('theramore', 'talrendis_point'),
    ('gadgetzan', 'thalanaar'),
    ('gadgetzan', 'ratchet'),
    ('gadgetzan', 'feathermoon'),
    ('ratchet', 'thalanaar'),
    ('ratchet', 'astranaar'),
    ('ratchet', 'talrendis_point'),
    ('thalanaar', 'feathermoon'),
    ('feathermoon', 'nijels_point'),
    ('feathermoon', 'auberdine'),
    ('nijels_point', 'auberdine'),
    ('nijels_point', 'astranaar'),
    ('auberdine', 'ruttheran'),
    ('auberdine', 'astranaar'),
    ('auberdine', 'talonbranch_glade'),
    ('auberdine', 'moonglade'),
    ('astranaar', 'talrendis_point'),
    ('astranaar', 'talonbranch_glade'),
    ('talrendis_point', 'talonbranch_glade'),
    ('talrendis_point', 'everlook'),
    ('talonbranch_glade', 'moonglade'),
    ('talonbranch_glade', 'everlook'),
    ('moonglade', 'everlook'),
)


def _build_alliance_taxi_adjacency() -> dict[str, frozenset[str]]:
    adj: dict[str, set[str]] = {}
    for a, b in _ALLIANCE_TAXI_EDGES:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    return {k: frozenset(v) for k, v in sorted(adj.items())}


ALLIANCE_TAXI_ADJACENCY: dict[str, frozenset[str]] = _build_alliance_taxi_adjacency()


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


def find_flight_path(
    from_key: str,
    to_key: str,
    *,
    unlocked_keys: Iterable | None = None,
) -> tuple[str, ...] | None:
    """Find shortest connected WotLK 3.3.5a Alliance TaxiPath hop sequence via BFS.

    When `unlocked_keys` is provided, every intermediate node (and `to_key`) must
    belong to `unlocked_keys`; `from_key` is always allowed as the departure node.
    """
    src = str(from_key or '').strip().lower()
    dst = str(to_key or '').strip().lower()
    if not src or not dst:
        return None
    if src == dst:
        return (src,)
    if src not in ALLIANCE_TAXI_ADJACENCY or dst not in ALLIANCE_TAXI_ADJACENCY:
        return None

    allowed: set[str] | None = None
    if unlocked_keys is not None:
        allowed = _normalize_unlocked_keys(unlocked_keys)
        if dst not in allowed:
            return None
        allowed = allowed | {src}

    queue: deque[tuple[str, tuple[str, ...]]] = deque([(src, (src,))])
    visited: set[str] = {src}
    while queue:
        node, path = queue.popleft()
        for nbr in sorted(ALLIANCE_TAXI_ADJACENCY.get(node, ())):
            if nbr in visited:
                continue
            if allowed is not None and nbr not in allowed:
                continue
            next_path = path + (nbr,)
            if nbr == dst:
                return next_path
            visited.add(nbr)
            queue.append((nbr, next_path))
    return None


def suggest_bridge_nodes(
    from_key: str,
    to_key: str,
    unlocked_keys: Iterable = (),
) -> tuple[str, ...]:
    """Return minimal locked intermediate nodes to unlock to connect `from_key` -> `to_key`."""
    src = str(from_key or '').strip().lower()
    dst = str(to_key or '').strip().lower()
    if src == dst or src not in ALLIANCE_TAXI_ADJACENCY or dst not in ALLIANCE_TAXI_ADJACENCY:
        return ()

    unlocked_set = _normalize_unlocked_keys(unlocked_keys) | {src, dst}
    # Priority queue ordered by (locked_intermediates, hop_count, path_tuple).
    heap: list[tuple[int, int, tuple[str, ...]]] = [(0, 0, (src,))]
    best_cost: dict[str, tuple[int, int]] = {src: (0, 0)}

    while heap:
        locked_cnt, hops, path = heapq.heappop(heap)
        node = path[-1]
        if (locked_cnt, hops) > best_cost.get(node, (10**9, 10**9)):
            continue
        if node == dst:
            return tuple(n for n in path[1:-1] if n not in unlocked_set)
        for nbr in sorted(ALLIANCE_TAXI_ADJACENCY.get(node, ())):
            add_locked = 0 if nbr in unlocked_set else 1
            nc = (locked_cnt + add_locked, hops + 1)
            if nc < best_cost.get(nbr, (10**9, 10**9)):
                best_cost[nbr] = nc
                heapq.heappush(heap, (nc[0], nc[1], path + (nbr,)))
    return ()


def plan_flight(from_key, to_key, *, unlocked_keys=None) -> dict:
    """Plan a same-continent Alliance Flight Master taxi route.

    - Same node -> `already_at_destination` with empty legs.
    - Cross-continent (`map_id` mismatch) -> `cross_continent_requires_transport` with `requires_boat=True`.
    - Destination missing from `unlocked_keys` (when provided) -> `destination_flight_not_unlocked`
      with `unlock_required=<to_key>` (HR-017).
    - Both nodes in `ALLIANCE_TAXI_ADJACENCY` and `unlocked_keys` provided, yet no connected
      unlocked intermediate path exists -> `disconnected_flight_network` with `suggested_bridge_nodes`.
    - Otherwise -> `direct_flight_planned` with a single bookable `FlightLeg` (plus `via_nodes` / `taxi_path`).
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

    in_adj = from_spec.key in ALLIANCE_TAXI_ADJACENCY and to_spec.key in ALLIANCE_TAXI_ADJACENCY
    taxi_path: tuple[str, ...] | None = None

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
        if in_adj:
            taxi_path = find_flight_path(from_spec.key, to_spec.key, unlocked_keys=unlocked_set)
            if taxi_path is None:
                bridges = suggest_bridge_nodes(from_spec.key, to_spec.key, unlocked_set)
                return {
                    'ok': False,
                    'legs': (),
                    'requires_boat': False,
                    'reason': 'disconnected_flight_network',
                    'from_key': from_spec.key,
                    'to_key': to_spec.key,
                    'suggested_bridge_nodes': bridges,
                }
    elif in_adj:
        taxi_path = find_flight_path(from_spec.key, to_spec.key, unlocked_keys=None)

    leg = FlightLeg(
        from_key=from_spec.key,
        to_key=to_spec.key,
        from_node_id=int(from_spec.taxi_node_id),
        to_node_id=int(to_spec.taxi_node_id),
        map_id=from_map,
        node_name=to_spec.node_name,
    )
    out = {
        'ok': True,
        'legs': (leg,),
        'requires_boat': False,
        'reason': 'direct_flight_planned',
    }
    if taxi_path is not None:
        out['taxi_path'] = taxi_path
        out['via_nodes'] = taxi_path[1:-1]
    return out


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
