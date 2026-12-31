"""Unified multi-hop & cross-continent transit router for Alliance Human Mage 1-60 (Phase 2B).

Composes the verified travel primitives into one declarative graph planner and
pure mockable executor:
- `travel.flight_graph`: same-continent Flight Master legs (`FLIGHT_MASTER_PROFILES`)
- `deeprun_tram`: Stormwind <-> Ironforge Deeprun Tram (map 369)
- `boat_transit`: Menethil Harbor <-> Theramore Isle cross-continent boat
  (solves `flight_graph.plan_flight` `requires_boat=True`)
- `kalimdor_transit` / `travel.overland`: verified overland corridors across
  Elwynn, Westfall, Duskwood, STV, Wetlands, Dustwallow, Tanaris, WPL, Winterspring
- `receipts`: canonical 3-state `ActionReceipt` (`ok` | `degraded` | `failed`)
  and 6-state `TerminalState`

Safety contracts:
- HR-005: combat/death check before Step-0 and before/after every leg; unresolved
  combat or player death aborts immediately with `TerminalState.RECOVERY_REQUIRED`.
- HR-027: Step-0 combat self-defense gate & strictly monotonic forward progress.
- HR-037: overland legs carry `forward_escape=True`; blocked or missing-handler
  legs abort immediately with `TerminalState.BLOCKED` (never infinite retries).
"""
from __future__ import annotations

from dataclasses import dataclass
import heapq
import inspect
from typing import Any, Callable, Iterable, Mapping

from ..constants import (
    HASH_ZONE_DARKSHORE,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_FELWOOD,
    HASH_ZONE_IRONFORGE,
    HASH_ZONE_STORMWIND,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
)
from ..receipts import ActionReceipt, SubcheckReceipt, TerminalState
from ..town_service import FlightUnlockTracker
from .flight_graph import FlightLeg, list_continent_flight_nodes, plan_flight, resolve_flight_node


VALID_LEG_KINDS: tuple[str, ...] = ('hearth', 'flight', 'tram', 'boat', 'overland')

_RECOVERY_REASONS: frozenset[str] = frozenset({
    'player_dead',
    'player_dead_after_leg',
    'combat_unresolved',
    'combat_guard_failed',
    'combat_abort_no_guard',
    'combat_unresolved_timeout',
    'corpse_recovery_failed',
    'recovery_failed',
})


@dataclass(frozen=True)
class TransitNode:
    """Canonical node in the Alliance 1-60 multi-hop transit graph."""

    key: str
    map_id: int
    zone_hash: int | None = None
    flight_master_key: str | None = None
    town_hub_key: str | None = None
    is_field: bool = False


@dataclass(frozen=True)
class TransitLeg:
    """Single executable transit leg in a multi-hop `TransitPlan`."""

    kind: str  # 'hearth' | 'flight' | 'tram' | 'boat' | 'overland'
    from_node: str
    to_node: str
    required_flight_unlocks: tuple[str, ...] = ()
    map_id: int | None = None
    route_ref: str | None = None
    direction: str | None = None
    flight_leg: FlightLeg | None = None
    forward_escape: bool = False
    notes: str = ''
    cost: float = 1.0

    def __post_init__(self) -> None:
        if self.kind not in VALID_LEG_KINDS:
            raise ValueError(
                f'invalid transit leg kind {self.kind!r}; expected one of {VALID_LEG_KINDS}'
            )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'kind': self.kind,
            'from_node': self.from_node,
            'to_node': self.to_node,
            'required_flight_unlocks': list(self.required_flight_unlocks),
            'cost': float(self.cost),
        }
        if self.map_id is not None:
            out['map_id'] = int(self.map_id)
        if self.route_ref:
            out['route_ref'] = self.route_ref
        if self.direction:
            out['direction'] = self.direction
        if self.flight_leg is not None:
            out['flight_leg'] = {
                'from_key': self.flight_leg.from_key,
                'to_key': self.flight_leg.to_key,
                'from_node_id': self.flight_leg.from_node_id,
                'to_node_id': self.flight_leg.to_node_id,
                'map_id': self.flight_leg.map_id,
                'node_name': self.flight_leg.node_name,
            }
        if self.forward_escape:
            out['forward_escape'] = True
        if self.notes:
            out['notes'] = self.notes
        return out


@dataclass(frozen=True)
class TransitPlan:
    """Declarative multi-hop transit plan from `from_node` to `to_node`."""

    ok: bool
    from_node: str | None
    to_node: str | None
    legs: tuple[TransitLeg, ...] = ()
    reason: str = 'ok'
    mode: str = 'transit'  # 'transit' | 'return_to_hub'
    total_cost: float = 0.0
    cross_continent: bool = False
    uses_hearth: bool = False
    uses_boat: bool = False
    uses_tram: bool = False
    required_flight_unlocks: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            'ok': bool(self.ok),
            'from_node': self.from_node,
            'to_node': self.to_node,
            'legs': [leg.to_dict() for leg in self.legs],
            'reason': self.reason,
            'mode': self.mode,
            'total_cost': float(self.total_cost),
            'cross_continent': bool(self.cross_continent),
            'uses_hearth': bool(self.uses_hearth),
            'uses_boat': bool(self.uses_boat),
            'uses_tram': bool(self.uses_tram),
            'required_flight_unlocks': list(self.required_flight_unlocks),
        }


# Canonical node table for Alliance Human Mage 1-60 (Eastern Kingdoms map_id=0, Kalimdor map_id=1).
TRANSIT_NODES: dict[str, TransitNode] = {
    # Eastern Kingdoms (map_id=0)
    'elwynn_field': TransitNode('elwynn_field', 0, HASH_ZONE_ELWYNN_FOREST, None, None, True),
    'goldshire': TransitNode('goldshire', 0, HASH_ZONE_ELWYNN_FOREST, None, 'goldshire', False),
    'stormwind': TransitNode('stormwind', 0, HASH_ZONE_STORMWIND, 'stormwind', 'stormwind', False),
    'westfall_field': TransitNode('westfall_field', 0, HASH_ZONE_WESTFALL, None, None, True),
    'sentinel_hill': TransitNode('sentinel_hill', 0, HASH_ZONE_WESTFALL, 'sentinel_hill', 'sentinel_hill', False),
    'duskwood_field': TransitNode('duskwood_field', 0, HASH_ZONE_DUSKWOOD, None, None, True),
    'darkshire': TransitNode('darkshire', 0, HASH_ZONE_DUSKWOOD, 'darkshire', 'darkshire', False),
    'rebel_camp': TransitNode('rebel_camp', 0, HASH_ZONE_STRANGLETHORN, 'rebel_camp', 'rebel_camp', False),
    'nesingwary': TransitNode('nesingwary', 0, HASH_ZONE_STRANGLETHORN, None, None, True),
    'ironforge': TransitNode('ironforge', 0, HASH_ZONE_IRONFORGE, 'ironforge', 'ironforge', False),
    'wetlands_field': TransitNode('wetlands_field', 0, HASH_ZONE_WETLANDS, None, None, True),
    'menethil': TransitNode('menethil', 0, HASH_ZONE_WETLANDS, 'menethil', 'menethil', False),
    'wpl_field': TransitNode('wpl_field', 0, HASH_ZONE_WESTERN_PLAGUELANDS, None, None, True),
    'chillwind_camp': TransitNode('chillwind_camp', 0, HASH_ZONE_WESTERN_PLAGUELANDS, 'chillwind_camp', 'chillwind_camp', False),
    # Kalimdor (map_id=1)
    'theramore': TransitNode('theramore', 1, HASH_ZONE_DUSTWALLOW, 'theramore', 'theramore', False),
    'dustwallow': TransitNode('dustwallow', 1, HASH_ZONE_DUSTWALLOW, None, None, True),
    'tanaris_field': TransitNode('tanaris_field', 1, HASH_ZONE_TANARIS, None, None, True),
    'gadgetzan': TransitNode('gadgetzan', 1, HASH_ZONE_TANARIS, 'gadgetzan', 'gadgetzan', False),
    'auberdine': TransitNode('auberdine', 1, HASH_ZONE_DARKSHORE, 'auberdine', 'auberdine', False),
    'talonbranch_glade': TransitNode('talonbranch_glade', 1, HASH_ZONE_FELWOOD, 'talonbranch_glade', 'talonbranch_glade', False),
    'winterspring_field': TransitNode('winterspring_field', 1, HASH_ZONE_WINTERSPRING, None, None, True),
    'everlook': TransitNode('everlook', 1, HASH_ZONE_WINTERSPRING, 'everlook', 'everlook', False),
}

_HUB_TO_FIELD_NODE: dict[str, str] = {
    'goldshire': 'elwynn_field',
    'sentinel_hill': 'westfall_field',
    'darkshire': 'duskwood_field',
    'rebel_camp': 'nesingwary',
    'menethil': 'wetlands_field',
    'chillwind_camp': 'wpl_field',
    'theramore': 'dustwallow',
    'gadgetzan': 'tanaris_field',
    'everlook': 'winterspring_field',
}

_FIELD_TO_DEFAULT_HUB: dict[str, str] = {
    'elwynn_field': 'goldshire',
    'westfall_field': 'sentinel_hill',
    'duskwood_field': 'darkshire',
    'nesingwary': 'rebel_camp',
    'wetlands_field': 'menethil',
    'wpl_field': 'chillwind_camp',
    'dustwallow': 'theramore',
    'tanaris_field': 'gadgetzan',
    'winterspring_field': 'everlook',
}

_ZONE_HASH_TO_HUB_NODE: dict[int, str] = {
    HASH_ZONE_ELWYNN_FOREST: 'goldshire',
    HASH_ZONE_STORMWIND: 'stormwind',
    HASH_ZONE_WESTFALL: 'sentinel_hill',
    HASH_ZONE_DUSKWOOD: 'darkshire',
    HASH_ZONE_STRANGLETHORN: 'nesingwary',
    HASH_ZONE_IRONFORGE: 'ironforge',
    HASH_ZONE_WETLANDS: 'menethil',
    HASH_ZONE_WESTERN_PLAGUELANDS: 'chillwind_camp',
    HASH_ZONE_DUSTWALLOW: 'theramore',
    HASH_ZONE_TANARIS: 'gadgetzan',
    HASH_ZONE_DARKSHORE: 'auberdine',
    HASH_ZONE_FELWOOD: 'talonbranch_glade',
    HASH_ZONE_WINTERSPRING: 'everlook',
}

_ZONE_HASH_TO_FIELD_NODE: dict[int, str] = {
    HASH_ZONE_ELWYNN_FOREST: 'elwynn_field',
    HASH_ZONE_STORMWIND: 'stormwind',
    HASH_ZONE_WESTFALL: 'westfall_field',
    HASH_ZONE_DUSKWOOD: 'duskwood_field',
    HASH_ZONE_STRANGLETHORN: 'nesingwary',
    HASH_ZONE_IRONFORGE: 'ironforge',
    HASH_ZONE_WETLANDS: 'wetlands_field',
    HASH_ZONE_WESTERN_PLAGUELANDS: 'wpl_field',
    HASH_ZONE_DUSTWALLOW: 'dustwallow',
    HASH_ZONE_TANARIS: 'tanaris_field',
    HASH_ZONE_DARKSHORE: 'auberdine',
    HASH_ZONE_FELWOOD: 'talonbranch_glade',
    HASH_ZONE_WINTERSPRING: 'winterspring_field',
}

_ZONE_HASH_TO_TOWN_HUB: dict[int, str] = {
    HASH_ZONE_ELWYNN_FOREST: 'goldshire',
    HASH_ZONE_STORMWIND: 'stormwind',
    HASH_ZONE_WESTFALL: 'sentinel_hill',
    HASH_ZONE_DUSKWOOD: 'darkshire',
    HASH_ZONE_STRANGLETHORN: 'rebel_camp',
    HASH_ZONE_IRONFORGE: 'ironforge',
    HASH_ZONE_WETLANDS: 'menethil',
    HASH_ZONE_WESTERN_PLAGUELANDS: 'chillwind_camp',
    HASH_ZONE_DUSTWALLOW: 'theramore',
    HASH_ZONE_TANARIS: 'gadgetzan',
    HASH_ZONE_DARKSHORE: 'auberdine',
    HASH_ZONE_FELWOOD: 'talonbranch_glade',
    HASH_ZONE_WINTERSPRING: 'everlook',
}

_LOCATION_ALIASES: dict[str, str] = {
    # Elwynn / Goldshire
    'elwynn': 'goldshire',
    'elwynn-forest': 'goldshire',
    'elwynn_forest': 'goldshire',
    'goldshire': 'goldshire',
    'elwynn-field': 'elwynn_field',
    'elwynn_field': 'elwynn_field',
    # Stormwind
    'stormwind': 'stormwind',
    'stormwind_city': 'stormwind',
    'stormwind-city': 'stormwind',
    'sw': 'stormwind',
    # Westfall / Sentinel Hill
    'westfall': 'sentinel_hill',
    'sentinel_hill': 'sentinel_hill',
    'sentinel-hill': 'sentinel_hill',
    'westfall-field': 'westfall_field',
    'westfall_field': 'westfall_field',
    # Duskwood / Darkshire
    'duskwood': 'darkshire',
    'darkshire': 'darkshire',
    'duskwood-field': 'duskwood_field',
    'duskwood_field': 'duskwood_field',
    # Stranglethorn / Rebel Camp / Nesingwary
    'rebel_camp': 'rebel_camp',
    'rebel-camp': 'rebel_camp',
    'nizzle': 'rebel_camp',
    'nesingwary': 'nesingwary',
    'stv': 'nesingwary',
    'stv_field': 'nesingwary',
    'stv-field': 'nesingwary',
    'stranglethorn': 'nesingwary',
    'stranglethorn_vale': 'nesingwary',
    'stranglethorn-vale': 'nesingwary',
    # Ironforge
    'ironforge': 'ironforge',
    'if': 'ironforge',
    # Wetlands / Menethil
    'wetlands': 'menethil',
    'menethil': 'menethil',
    'menethil_harbor': 'menethil',
    'menethil-harbor': 'menethil',
    'wetlands-field': 'wetlands_field',
    'wetlands_field': 'wetlands_field',
    # Western Plaguelands / Chillwind Camp
    'wpl': 'chillwind_camp',
    'western-plaguelands': 'chillwind_camp',
    'western_plaguelands': 'chillwind_camp',
    'chillwind': 'chillwind_camp',
    'chillwind_camp': 'chillwind_camp',
    'chillwind-camp': 'chillwind_camp',
    'wpl-field': 'wpl_field',
    'wpl_field': 'wpl_field',
    # Dustwallow Marsh / Theramore
    'theramore': 'theramore',
    'theramore_isle': 'theramore',
    'theramore-isle': 'theramore',
    'dustwallow': 'dustwallow',
    'dustwallow_marsh': 'dustwallow',
    'dustwallow-marsh': 'dustwallow',
    'dustwallow_field': 'dustwallow',
    'dustwallow-field': 'dustwallow',
    # Tanaris / Gadgetzan
    'tanaris': 'gadgetzan',
    'gadgetzan': 'gadgetzan',
    'tanaris-field': 'tanaris_field',
    'tanaris_field': 'tanaris_field',
    # Darkshore / Auberdine
    'darkshore': 'auberdine',
    'auberdine': 'auberdine',
    # Felwood / Talonbranch Glade
    'felwood': 'talonbranch_glade',
    'talonbranch': 'talonbranch_glade',
    'talonbranch_glade': 'talonbranch_glade',
    'talonbranch-glade': 'talonbranch_glade',
    # Winterspring / Everlook
    'winterspring': 'everlook',
    'everlook': 'everlook',
    'winterspring-field': 'winterspring_field',
    'winterspring_field': 'winterspring_field',
}


def _static_directed_edges() -> tuple[TransitLeg, ...]:
    """Static verified overland, Deeprun Tram, and cross-continent Boat edges."""
    edges: list[TransitLeg] = []

    def add_overland_bi(
        a: str,
        b: str,
        cost: float,
        route_ref: str,
        *,
        notes: str = '',
    ) -> None:
        map_id = TRANSIT_NODES[a].map_id
        edges.append(TransitLeg(
            kind='overland',
            from_node=a,
            to_node=b,
            map_id=map_id,
            route_ref=route_ref,
            forward_escape=True,
            notes=notes,
            cost=cost,
        ))
        edges.append(TransitLeg(
            kind='overland',
            from_node=b,
            to_node=a,
            map_id=map_id,
            route_ref=route_ref,
            forward_escape=True,
            notes=notes,
            cost=cost,
        ))

    # Local field <-> hub overland corridors (cost 3.0 so local return prefers walking over off-hub Hearthstone).
    add_overland_bi('elwynn_field', 'goldshire', 3.0, 'elwynn_fs_v1.json', notes='Elwynn field <-> Goldshire')
    add_overland_bi('westfall_field', 'sentinel_hill', 3.0, 'westfall_10_15_v1.json', notes='Westfall field <-> Sentinel Hill')
    add_overland_bi('duskwood_field', 'darkshire', 3.0, 'duskwood_28_29_v1.json', notes='Duskwood field <-> Darkshire')
    add_overland_bi('wetlands_field', 'menethil', 3.0, 'wetlands_25_28_v1.json', notes='Wetlands field <-> Menethil Harbor')
    add_overland_bi('wpl_field', 'chillwind_camp', 3.0, 'wpl_54_56_new2_return_chillwind_v1.json', notes='WPL field <-> Chillwind Camp')
    add_overland_bi('tanaris_field', 'gadgetzan', 3.0, 'gadgetzan_south_gate_corridor_v1.json', notes='Tanaris field <-> Gadgetzan')
    add_overland_bi('winterspring_field', 'everlook', 3.0, 'winterspring_to_everlook_to_patrol1_v1.json', notes='Winterspring field <-> Everlook')

    # Eastern Kingdoms inter-zone overland corridors
    add_overland_bi('goldshire', 'stormwind', 5.0, 'elwynn_goldshire_to_ironforge_v1.json', notes='Goldshire <-> Stormwind City')
    add_overland_bi('goldshire', 'sentinel_hill', 7.0, 'westfall_10_15_v1.json', notes='Goldshire <-> Sentinel Hill')
    add_overland_bi('goldshire', 'darkshire', 8.0, 'stormwind_to_darkshire_river_v1.json', notes='Goldshire <-> Darkshire river road')
    add_overland_bi('stormwind', 'darkshire', 8.0, 'stormwind_to_darkshire_river_v1.json', notes='Stormwind <-> Darkshire overland')
    add_overland_bi('sentinel_hill', 'darkshire', 7.0, 'stormwind_to_darkshire_river_v1.json', notes='Sentinel Hill <-> Darkshire overland')
    add_overland_bi('darkshire', 'rebel_camp', 7.0, 'stv_darkshire_rebel_nesingwary_v1.json', notes='Darkshire <-> Rebel Camp (STV border)')
    add_overland_bi('rebel_camp', 'nesingwary', 6.0, 'stv_darkshire_rebel_nesingwary_v1.json', notes='Rebel Camp <-> Nesingwary (HR-031 swim)')
    add_overland_bi('ironforge', 'menethil', 10.0, 'ironforge_tram_to_menethil_v1.json', notes='Ironforge <-> Menethil Harbor overland')
    add_overland_bi('menethil', 'chillwind_camp', 14.0, 'menethil_to_chillwind_v1.json', notes='Menethil Harbor <-> Chillwind Camp overland (Thandol Span/Arathi/Hillsbrad/Alterac)')

    # Kalimdor inter-zone overland corridors
    add_overland_bi('theramore', 'dustwallow', 5.0, 'theramore_to_dustwallow_v4_highway.json', notes='Theramore <-> Dustwallow Marsh')
    add_overland_bi('dustwallow', 'gadgetzan', 12.0, 'theramore_to_gadgetzan_via_dustwallow_v1.json', notes='Dustwallow Marsh <-> Gadgetzan via Great Lift (kalimdor_transit)')
    add_overland_bi('auberdine', 'talonbranch_glade', 9.0, 'auberdine_to_everlook_v1.json', notes='Auberdine (Darkshore) <-> Talonbranch Glade (Felwood) overland via Ashenvale')
    add_overland_bi('talonbranch_glade', 'everlook', 8.0, 'auberdine_to_everlook_v1.json', notes='Talonbranch Glade (Felwood) <-> Everlook (Winterspring) via Timbermaw Hold Tunnel (HR-037 sprint: ice_barrier_blink_nova, winterspring_gy_fallback)')
    add_overland_bi('auberdine', 'everlook', 16.0, 'auberdine_to_everlook_v1.json', notes='Auberdine (Darkshore) <-> Everlook (Winterspring) Northern Kalimdor overland via Talonbranch Glade & Timbermaw Hold Tunnel (HR-037 sprint: ice_barrier_blink_nova, winterspring_gy_fallback)')

    # Deeprun Tram (Stormwind <-> Ironforge, map 369)
    edges.append(TransitLeg(
        kind='tram',
        from_node='stormwind',
        to_node='ironforge',
        map_id=369,
        route_ref='elwynn_goldshire_to_ironforge_v1.json',
        direction='sw_to_if',
        notes='Deeprun Tram Stormwind -> Ironforge',
        cost=3.5,
    ))
    edges.append(TransitLeg(
        kind='tram',
        from_node='ironforge',
        to_node='stormwind',
        map_id=369,
        route_ref='elwynn_goldshire_to_ironforge_v1.json',
        direction='if_to_sw',
        notes='Deeprun Tram Ironforge -> Stormwind',
        cost=3.5,
    ))

    # Cross-continent Boats (solves flight_graph requires_boat=True)
    # 1. Menethil Harbor South Pier <-> Theramore Isle ('The Lady Mehley', entry=176231, TaxiPath=292)
    edges.append(TransitLeg(
        kind='boat',
        from_node='menethil',
        to_node='theramore',
        map_id=None,
        route_ref='menethil_theramore_boat_v1.json',
        direction='menethil_to_theramore',
        notes='Cross-continent boat Menethil Harbor (EK) -> Theramore Isle (Kalimdor)',
        cost=6.0,
    ))
    edges.append(TransitLeg(
        kind='boat',
        from_node='theramore',
        to_node='menethil',
        map_id=None,
        route_ref='menethil_theramore_boat_v1.json',
        direction='theramore_to_menethil',
        notes='Cross-continent boat Theramore Isle (Kalimdor) -> Menethil Harbor (EK)',
        cost=6.0,
    ))
    # 2. Stormwind Harbor <-> Auberdine South Pier ('The Bravery', entry=176310, TaxiPath=967, WotLK 3.3.5a)
    edges.append(TransitLeg(
        kind='boat',
        from_node='stormwind',
        to_node='auberdine',
        map_id=None,
        route_ref='stormwind_auberdine_boat_v1.json',
        direction='stormwind_to_auberdine',
        notes="Cross-continent boat Stormwind Harbor (EK) -> Auberdine South Pier (Darkshore, Kalimdor; 'The Bravery' TaxiPath 967)",
        cost=6.0,
    ))
    edges.append(TransitLeg(
        kind='boat',
        from_node='auberdine',
        to_node='stormwind',
        map_id=None,
        route_ref='stormwind_auberdine_boat_v1.json',
        direction='auberdine_to_stormwind',
        notes="Cross-continent boat Auberdine South Pier (Darkshore, Kalimdor) -> Stormwind Harbor (EK; 'The Bravery' TaxiPath 967)",
        cost=6.0,
    ))

    return tuple(edges)


STATIC_TRANSIT_EDGES: tuple[TransitLeg, ...] = _static_directed_edges()


def resolve_transit_node(loc: Any, *, in_field: bool = False) -> str | None:
    """Resolve a hub key, zone key, zone_hash, or alias into a canonical transit node key."""
    if loc is None:
        return None
    if isinstance(loc, TransitNode):
        key = loc.key
    elif isinstance(loc, int) and not isinstance(loc, bool):
        table = _ZONE_HASH_TO_FIELD_NODE if in_field else _ZONE_HASH_TO_HUB_NODE
        key = table.get(int(loc))
    else:
        norm = str(loc).strip().lower()
        if not norm:
            return None
        key = _LOCATION_ALIASES.get(norm)
        if key is None and norm in TRANSIT_NODES:
            key = norm
        if key is None:
            try:
                fm = resolve_flight_node(norm)
                if fm.key in TRANSIT_NODES:
                    key = fm.key
            except KeyError:
                return None

    if key is None:
        return None
    if in_field and key in _HUB_TO_FIELD_NODE:
        return _HUB_TO_FIELD_NODE[key]
    return key


def default_hub_for_location(loc: Any) -> str | None:
    """Return the default town hub node for a field location, zone key, or zone_hash."""
    if isinstance(loc, int) and not isinstance(loc, bool):
        return _ZONE_HASH_TO_TOWN_HUB.get(int(loc))
    node = resolve_transit_node(loc, in_field=False)
    if node is None:
        return None
    if node in _FIELD_TO_DEFAULT_HUB:
        return _FIELD_TO_DEFAULT_HUB[node]
    spec = TRANSIT_NODES.get(node)
    if spec and spec.town_hub_key:
        return spec.town_hub_key
    return node


def _normalize_unlocked_flights(
    unlocked_flights: FlightUnlockTracker | Iterable[str] | None,
) -> set[str] | None:
    if unlocked_flights is None:
        return None
    out: set[str] = set()
    for item in unlocked_flights:
        try:
            out.add(resolve_flight_node(item).key)
        except KeyError:
            norm = str(item or '').strip().lower()
            if norm:
                out.add(norm)
    return out


def _build_flight_edges(unlocked_set: set[str] | None) -> list[TransitLeg]:
    """Build same-continent direct Flight Master edges backed by `flight_graph`."""
    edges: list[TransitLeg] = []
    for map_id in (0, 1):
        continent_nodes = [
            spec for spec in list_continent_flight_nodes(map_id)
            if spec.key in TRANSIT_NODES
        ]
        for src in continent_nodes:
            for dst in continent_nodes:
                if src.key == dst.key:
                    continue
                if unlocked_set is not None and dst.key not in unlocked_set:
                    continue
                fplan = plan_flight(src.key, dst.key, unlocked_keys=unlocked_set)
                if not fplan.get('ok') or not fplan.get('legs'):
                    continue
                fleg = fplan['legs'][0]
                via_count = len(fplan.get('via_nodes') or ())
                src_unlock_penalty = (
                    1.5 if (unlocked_set is not None and src.key not in unlocked_set) else 0.0
                )
                flight_cost = 2.0 + 1.5 * via_count + src_unlock_penalty
                edges.append(TransitLeg(
                    kind='flight',
                    from_node=src.key,
                    to_node=dst.key,
                    required_flight_unlocks=(dst.key,),
                    map_id=map_id,
                    flight_leg=fleg,
                    notes=f'Flight Master {src.key} -> {dst.key} ({fleg.node_name})',
                    cost=flight_cost,
                ))
    return edges


def plan_transit(
    from_loc: Any,
    to_loc: Any,
    *,
    unlocked_flights: FlightUnlockTracker | Iterable[str] | None = (),
    hearth_hub: Any = None,
    hearth_ready: bool = False,
    in_field: bool = False,
    prefer_tram: bool = False,
    allow_hearth_shortcut: bool = True,
    mode: str = 'transit',
) -> TransitPlan:
    """Compute a minimum-cost multi-hop / cross-continent `TransitPlan`.

    Supports:
      - `hearth` (when `hearth_ready=True` and `hearth_hub` resolves to a node)
      - `flight` (same-continent Flight Master edges for destinations in `unlocked_flights`)
      - `tram` (Stormwind <-> Ironforge Deeprun Tram)
      - `boat` (Menethil Harbor <-> Theramore Isle cross-continent boat)
      - `overland` (verified overland corridors with HR-037 `forward_escape=True`)
    """
    start = resolve_transit_node(from_loc, in_field=in_field)
    if start is None:
        return TransitPlan(
            ok=False,
            from_node=None,
            to_node=resolve_transit_node(to_loc, in_field=False),
            legs=(),
            reason=f'unknown_origin:{from_loc!r}',
            mode=mode,
        )

    goal = resolve_transit_node(to_loc, in_field=False)
    if goal is None:
        return TransitPlan(
            ok=False,
            from_node=start,
            to_node=None,
            legs=(),
            reason=f'unknown_destination:{to_loc!r}',
            mode=mode,
        )

    cross_continent = TRANSIT_NODES[start].map_id != TRANSIT_NODES[goal].map_id

    if start == goal:
        return TransitPlan(
            ok=True,
            from_node=start,
            to_node=goal,
            legs=(),
            reason='already_at_destination',
            mode=mode,
            total_cost=0.0,
            cross_continent=False,
        )

    unlocked_set = _normalize_unlocked_flights(unlocked_flights)

    adjacency: dict[str, list[TransitLeg]] = {node: [] for node in TRANSIT_NODES}
    for edge in STATIC_TRANSIT_EDGES:
        eff_edge = edge
        if prefer_tram and edge.kind == 'tram':
            eff_edge = TransitLeg(
                kind=edge.kind,
                from_node=edge.from_node,
                to_node=edge.to_node,
                required_flight_unlocks=edge.required_flight_unlocks,
                map_id=edge.map_id,
                route_ref=edge.route_ref,
                direction=edge.direction,
                flight_leg=edge.flight_leg,
                forward_escape=edge.forward_escape,
                notes=edge.notes,
                cost=1.5,
            )
        adjacency[eff_edge.from_node].append(eff_edge)

    for f_edge in _build_flight_edges(unlocked_set):
        adjacency[f_edge.from_node].append(f_edge)

    # Optional Hearthstone leg from `start` -> `hearth_node`.
    if hearth_ready and hearth_hub is not None:
        hearth_node = resolve_transit_node(hearth_hub, in_field=False)
        if hearth_node is not None and hearth_node != start:
            if hearth_node == goal:
                adjacency[start].append(TransitLeg(
                    kind='hearth',
                    from_node=start,
                    to_node=hearth_node,
                    map_id=TRANSIT_NODES[hearth_node].map_id,
                    notes=f'Hearthstone direct to bound hub {hearth_node}',
                    cost=1.0,
                ))
            elif allow_hearth_shortcut:
                # Higher cost than local field walk (3.0) so we never burn Hearthstone
                # to a distant hub when returning locally, while still accelerating
                # long multi-hop or cross-continent trips.
                adjacency[start].append(TransitLeg(
                    kind='hearth',
                    from_node=start,
                    to_node=hearth_node,
                    map_id=TRANSIT_NODES[hearth_node].map_id,
                    notes=f'Hearthstone shortcut to bound hub {hearth_node}',
                    cost=4.5,
                ))

    # Dijkstra shortest path with deterministic tie-breaking by (cost, hop_count, kind, to_node).
    dist: dict[str, tuple[float, int]] = {start: (0.0, 0)}
    prev: dict[str, tuple[str, TransitLeg]] = {}
    heap: list[tuple[float, int, str]] = [(0.0, 0, start)]

    while heap:
        cur_cost, cur_hops, cur_node = heapq.heappop(heap)
        best = dist.get(cur_node)
        if best is not None and (cur_cost, cur_hops) > best:
            continue
        if cur_node == goal:
            break
        for leg in sorted(adjacency.get(cur_node, ()), key=lambda e: (e.cost, e.kind, e.to_node)):
            nxt_cost = round(cur_cost + float(leg.cost), 6)
            nxt_hops = cur_hops + 1
            nxt_best = dist.get(leg.to_node)
            if nxt_best is None or (nxt_cost, nxt_hops) < nxt_best:
                dist[leg.to_node] = (nxt_cost, nxt_hops)
                prev[leg.to_node] = (cur_node, leg)
                heapq.heappush(heap, (nxt_cost, nxt_hops, leg.to_node))

    if goal not in prev:
        return TransitPlan(
            ok=False,
            from_node=start,
            to_node=goal,
            legs=(),
            reason=f'no_route_found:{start}->{goal}',
            mode=mode,
            cross_continent=cross_continent,
        )

    legs_rev: list[TransitLeg] = []
    cursor = goal
    while cursor != start:
        parent, leg = prev[cursor]
        legs_rev.append(leg)
        cursor = parent
    legs = tuple(reversed(legs_rev))

    req_unlocks: list[str] = []
    for leg in legs:
        for fm_key in leg.required_flight_unlocks:
            if fm_key not in req_unlocks:
                req_unlocks.append(fm_key)

    return TransitPlan(
        ok=True,
        from_node=start,
        to_node=goal,
        legs=legs,
        reason='transit_planned',
        mode=mode,
        total_cost=round(sum(leg.cost for leg in legs), 3),
        cross_continent=cross_continent,
        uses_hearth=any(leg.kind == 'hearth' for leg in legs),
        uses_boat=any(leg.kind == 'boat' for leg in legs),
        uses_tram=any(leg.kind == 'tram' for leg in legs),
        required_flight_unlocks=tuple(req_unlocks),
    )


def plan_return_to_hub(
    from_loc: Any,
    target_hub: Any = None,
    *,
    unlocked_flights: FlightUnlockTracker | Iterable[str] | None = (),
    hearth_hub: Any = None,
    hearth_ready: bool = False,
    allow_hearth_shortcut: bool = True,
) -> TransitPlan:
    """Plan returning from a field zone (or remote location) to `target_hub` (or local hub)."""
    resolved_target = target_hub if target_hub is not None else default_hub_for_location(from_loc)
    return plan_transit(
        from_loc,
        resolved_target,
        unlocked_flights=unlocked_flights,
        hearth_hub=hearth_hub,
        hearth_ready=hearth_ready,
        in_field=True,
        allow_hearth_shortcut=allow_hearth_shortcut,
        mode='return_to_hub',
    )


def _invoke_optional_arg(fn: Callable, arg: Any) -> Any:
    """Invoke `fn(arg)` if it accepts a positional parameter, otherwise `fn()`."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(arg)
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
        return fn(arg)
    return fn()


def _resolve_leg_handler(handlers: Mapping[str, Callable], kind: str) -> Callable | None:
    aliases = {
        'hearth': ('hearth', 'hearth_fn'),
        'flight': ('flight', 'flight_fn', 'fly', 'fly_fn'),
        'tram': ('tram', 'tram_fn', 'deeprun_tram'),
        'boat': ('boat', 'boat_fn', 'boat_transit'),
        'overland': ('overland', 'overland_fn', 'walk', 'walk_fn'),
    }
    for key in aliases.get(kind, (kind,)):
        fn = handlers.get(key)
        if fn is not None:
            return fn
    return None


def _parse_handler_result(raw: Any) -> tuple[bool, str, str, list[SubcheckReceipt], TerminalState | None]:
    """Normalize a leg handler return value (`ActionReceipt`, `dict`, or `bool`).

    Returns `(ok, status, reason, extra_subchecks, terminal_state)`.
    """
    if isinstance(raw, ActionReceipt):
        return (
            raw.ok,
            raw.status,
            raw.reason or ('ok' if raw.ok else 'leg_failed'),
            list(raw.subchecks),
            raw.terminal_state if isinstance(raw.terminal_state, TerminalState) else None,
        )

    if isinstance(raw, Mapping):
        nested_receipt = raw.get('receipt')
        nested_status = ''
        extra_subchecks: list[SubcheckReceipt] = []
        if isinstance(nested_receipt, ActionReceipt):
            nested_status = nested_receipt.status
            extra_subchecks = list(nested_receipt.subchecks)
        elif isinstance(nested_receipt, Mapping):
            nested_status = str(nested_receipt.get('status') or '')
            for sc in nested_receipt.get('subchecks') or ():
                if isinstance(sc, SubcheckReceipt):
                    extra_subchecks.append(sc)
                elif isinstance(sc, Mapping) and sc.get('name'):
                    extra_subchecks.append(SubcheckReceipt(
                        name=str(sc['name']),
                        ok=bool(sc.get('ok', False)),
                        required=bool(sc.get('required', True)),
                        reason=str(sc.get('reason') or sc.get('detail') or ''),
                    ))

        raw_ts = raw.get('terminal_state')
        tstate: TerminalState | None = None
        if isinstance(raw_ts, TerminalState):
            tstate = raw_ts
        elif isinstance(raw_ts, str) and raw_ts:
            try:
                tstate = TerminalState(raw_ts)
            except ValueError:
                tstate = None

        reason = str(raw.get('reason') or raw.get('result') or '')
        if raw.get('dead') or raw.get('combat') or reason in _RECOVERY_REASONS:
            return (
                False,
                'failed',
                reason or ('player_dead' if raw.get('dead') else 'combat_unresolved'),
                extra_subchecks,
                TerminalState.RECOVERY_REQUIRED,
            )

        if nested_status == 'failed':
            ok = False
        elif nested_status in ('ok', 'degraded'):
            ok = bool(raw.get('ok', True))
        else:
            ok = bool(raw.get('ok', False))

        if not ok:
            return (
                False,
                'failed',
                reason or 'leg_failed',
                extra_subchecks,
                tstate or TerminalState.BLOCKED,
            )

        status = 'degraded' if (nested_status == 'degraded' or str(raw.get('status') or '') == 'degraded') else 'ok'
        return (True, status, reason or 'ok', extra_subchecks, tstate)

    ok = bool(raw)
    return (
        ok,
        'ok' if ok else 'failed',
        'ok' if ok else 'leg_failed',
        [],
        None if ok else TerminalState.BLOCKED,
    )


def _check_safety_gate(
    stage_label: str,
    *,
    leg: TransitLeg | None,
    read_state_fn: Callable[[], dict | None] | None,
    combat_guard_fn: Callable | None,
) -> tuple[bool, SubcheckReceipt, str]:
    """Enforce HR-005 / HR-027 combat & death safety check before/after a leg."""
    if read_state_fn is not None:
        st = read_state_fn() or {}
        if st.get('dead') or st.get('corpse_exists'):
            return (
                False,
                SubcheckReceipt(
                    name=stage_label,
                    ok=False,
                    required=True,
                    reason='player_dead',
                    detail={'dead': True, 'corpse_exists': bool(st.get('corpse_exists'))},
                ),
                'player_dead',
            )
        if st.get('combat') or st.get('under_attack'):
            if combat_guard_fn is None:
                return (
                    False,
                    SubcheckReceipt(
                        name=stage_label,
                        ok=False,
                        required=True,
                        reason='combat_abort_no_guard',
                        detail={'combat': True},
                    ),
                    'combat_abort_no_guard',
                )
            guard_res = _invoke_optional_arg(combat_guard_fn, leg if leg is not None else st)
            guard_ok, _, guard_reason, _, _ = _parse_handler_result(guard_res)
            if not guard_ok:
                return (
                    False,
                    SubcheckReceipt(
                        name=stage_label,
                        ok=False,
                        required=True,
                        reason='combat_guard_failed',
                        detail={'guard_reason': guard_reason},
                    ),
                    'combat_guard_failed',
                )
            post_st = read_state_fn() or {}
            if post_st.get('dead') or post_st.get('corpse_exists'):
                return (
                    False,
                    SubcheckReceipt(
                        name=stage_label,
                        ok=False,
                        required=True,
                        reason='player_dead',
                        detail={'dead': True},
                    ),
                    'player_dead',
                )
            if post_st.get('combat') or post_st.get('under_attack'):
                return (
                    False,
                    SubcheckReceipt(
                        name=stage_label,
                        ok=False,
                        required=True,
                        reason='combat_unresolved',
                        detail={'combat': True},
                    ),
                    'combat_unresolved',
                )
        return (
            True,
            SubcheckReceipt(name=stage_label, ok=True, required=True, reason='ok'),
            'ok',
        )

    if combat_guard_fn is not None:
        guard_res = _invoke_optional_arg(combat_guard_fn, leg)
        guard_ok, _, guard_reason, _, _ = _parse_handler_result(guard_res)
        if not guard_ok:
            return (
                False,
                SubcheckReceipt(
                    name=stage_label,
                    ok=False,
                    required=True,
                    reason='combat_guard_failed',
                    detail={'guard_reason': guard_reason},
                ),
                'combat_guard_failed',
            )
    return (
        True,
        SubcheckReceipt(name=stage_label, ok=True, required=True, reason='ok'),
        'ok',
    )


def execute_transit_leg(
    leg: TransitLeg,
    handlers: Mapping[str, Callable],
    *,
    read_state_fn: Callable[[], dict | None] | None = None,
    combat_guard_fn: Callable | None = None,
    leg_index: int = 0,
) -> ActionReceipt:
    """Execute a single `TransitLeg` and return a canonical 3-state `ActionReceipt`."""
    eff_guard = combat_guard_fn or handlers.get('combat_guard') or handlers.get('combat_guard_fn')
    leg_label = f'leg_{leg_index}_{leg.kind}_{leg.from_node}_to_{leg.to_node}'
    subchecks: list[SubcheckReceipt] = []

    safe_ok, safe_sc, safe_reason = _check_safety_gate(
        f'{leg_label}_safety_gate',
        leg=leg,
        read_state_fn=read_state_fn,
        combat_guard_fn=eff_guard,
    )
    subchecks.append(safe_sc)
    if not safe_ok:
        return ActionReceipt.build(
            f'transit_leg:{leg.kind}',
            subchecks,
            terminal_state=TerminalState.RECOVERY_REQUIRED,
            reason=safe_reason,
            details={'leg': leg.to_dict(), 'leg_index': leg_index},
        )

    fn = _resolve_leg_handler(handlers, leg.kind)
    if fn is None:
        reason = f'missing_handler:{leg.kind}'
        subchecks.append(SubcheckReceipt(
            name=leg_label,
            ok=False,
            required=True,
            reason=reason,
            detail={'kind': leg.kind},
        ))
        return ActionReceipt.build(
            f'transit_leg:{leg.kind}',
            subchecks,
            terminal_state=TerminalState.BLOCKED,
            reason=reason,
            details={'leg': leg.to_dict(), 'leg_index': leg_index},
        )

    raw_res = fn(leg)
    ok, status, reason, extra_scs, tstate = _parse_handler_result(raw_res)

    if not ok:
        subchecks.append(SubcheckReceipt(
            name=leg_label,
            ok=False,
            required=True,
            reason=reason,
            detail={'from_node': leg.from_node, 'to_node': leg.to_node, 'kind': leg.kind},
        ))
        for sc in extra_scs:
            if not sc.ok:
                subchecks.append(sc)
        eff_terminal = tstate if tstate is not None else (
            TerminalState.RECOVERY_REQUIRED if reason in _RECOVERY_REASONS else TerminalState.BLOCKED
        )
        return ActionReceipt.build(
            f'transit_leg:{leg.kind}',
            subchecks,
            terminal_state=eff_terminal,
            reason=reason,
            details={'leg': leg.to_dict(), 'leg_index': leg_index},
        )

    subchecks.append(SubcheckReceipt(
        name=leg_label,
        ok=True,
        required=True,
        reason=reason,
        detail={'from_node': leg.from_node, 'to_node': leg.to_node, 'kind': leg.kind},
    ))
    if status == 'degraded':
        degraded_optional = [sc for sc in extra_scs if not sc.ok and not sc.required]
        if degraded_optional:
            subchecks.extend(degraded_optional)
        else:
            subchecks.append(SubcheckReceipt(
                name=f'{leg_label}_optional',
                ok=False,
                required=False,
                reason=reason or 'degraded',
            ))

    # Post-leg HR-005 death/combat telemetry check.
    if read_state_fn is not None:
        post_st = read_state_fn() or {}
        if post_st.get('dead') or post_st.get('corpse_exists'):
            subchecks.append(SubcheckReceipt(
                name=f'{leg_label}_post_state',
                ok=False,
                required=True,
                reason='player_dead_after_leg',
            ))
            return ActionReceipt.build(
                f'transit_leg:{leg.kind}',
                subchecks,
                terminal_state=TerminalState.RECOVERY_REQUIRED,
                reason='player_dead_after_leg',
                details={'leg': leg.to_dict(), 'leg_index': leg_index},
            )

    return ActionReceipt.build(
        f'transit_leg:{leg.kind}',
        subchecks,
        terminal_state=TerminalState.TASK_COMPLETED,
        reason='ok' if status == 'ok' else 'degraded',
        details={'leg': leg.to_dict(), 'leg_index': leg_index},
    )


def execute_transit_plan(
    plan: TransitPlan,
    handlers: Mapping[str, Callable],
    *,
    read_state_fn: Callable[[], dict | None] | None = None,
    combat_guard_fn: Callable | None = None,
    max_legs: int | None = None,
) -> ActionReceipt:
    """Execute a multi-hop `TransitPlan` sequentially with HR-005/HR-027/HR-037 guards.

    Returns a canonical 3-state `ActionReceipt`:
      - `'ok'` / `TASK_COMPLETED`: all legs succeeded cleanly.
      - `'degraded'` / `TASK_COMPLETED`: all required legs succeeded, >=1 optional
        subcheck degraded (recorded explicitly in `receipt.subchecks`).
      - `'failed'` / `RECOVERY_REQUIRED`: combat or player death encountered.
      - `'failed'` / `BLOCKED`: invalid plan, missing handler, or blocked leg
        (aborts immediately on first failed leg — never loops endlessly).
    """
    action_name = 'return_to_hub' if plan.mode == 'return_to_hub' else 'transit_plan'
    if not plan.ok:
        return ActionReceipt.build(
            action_name,
            [SubcheckReceipt(name='plan_valid', ok=False, required=True, reason=plan.reason)],
            terminal_state=TerminalState.BLOCKED,
            reason=plan.reason,
            details={
                'from_node': plan.from_node,
                'to_node': plan.to_node,
                'completed_legs': 0,
                'total_legs': len(plan.legs),
                'failed_leg': None,
                'leg_receipts': [],
                'mode': plan.mode,
            },
        )

    legs = tuple(plan.legs)
    total_legs = len(legs)
    if total_legs == 0:
        return ActionReceipt.build(
            action_name,
            [SubcheckReceipt(name='already_at_destination', ok=True, required=True, reason='ok')],
            terminal_state=TerminalState.TASK_COMPLETED,
            reason='already_at_destination',
            details={
                'from_node': plan.from_node,
                'to_node': plan.to_node,
                'current_node': plan.to_node,
                'completed_legs': 0,
                'total_legs': 0,
                'failed_leg': None,
                'leg_receipts': [],
                'mode': plan.mode,
            },
        )

    leg_limit = int(max_legs) if max_legs is not None else max(16, total_legs)
    if total_legs > leg_limit:
        return ActionReceipt.build(
            action_name,
            [SubcheckReceipt(name='max_legs_guard', ok=False, required=True, reason='max_legs_exceeded')],
            terminal_state=TerminalState.BLOCKED,
            reason='max_legs_exceeded',
            details={
                'from_node': plan.from_node,
                'to_node': plan.to_node,
                'completed_legs': 0,
                'total_legs': total_legs,
                'max_legs': leg_limit,
                'failed_leg': None,
                'leg_receipts': [],
                'mode': plan.mode,
            },
        )

    eff_guard = combat_guard_fn or handlers.get('combat_guard') or handlers.get('combat_guard_fn')
    plan_subchecks: list[SubcheckReceipt] = []

    # HR-027 Step-0 safety gate before starting transit movement.
    step0_ok, step0_sc, step0_reason = _check_safety_gate(
        'step0_safety_gate',
        leg=None,
        read_state_fn=read_state_fn,
        combat_guard_fn=eff_guard,
    )
    plan_subchecks.append(step0_sc)
    if not step0_ok:
        return ActionReceipt.build(
            action_name,
            plan_subchecks,
            terminal_state=TerminalState.RECOVERY_REQUIRED,
            reason=step0_reason,
            details={
                'from_node': plan.from_node,
                'to_node': plan.to_node,
                'current_node': plan.from_node,
                'completed_legs': 0,
                'total_legs': total_legs,
                'failed_leg': legs[0].to_dict(),
                'leg_receipts': [],
                'mode': plan.mode,
            },
        )

    completed_legs = 0
    current_node = plan.from_node
    leg_receipts: list[dict[str, Any]] = []

    for idx, leg in enumerate(legs):
        leg_receipt = execute_transit_leg(
            leg,
            handlers,
            read_state_fn=read_state_fn,
            combat_guard_fn=eff_guard,
            leg_index=idx,
        )
        leg_receipts.append(leg_receipt.to_dict())

        if not leg_receipt.ok:
            plan_subchecks.append(SubcheckReceipt(
                name=f'leg_{idx}_{leg.kind}_{leg.from_node}_to_{leg.to_node}',
                ok=False,
                required=True,
                reason=leg_receipt.reason,
                detail={'from_node': leg.from_node, 'to_node': leg.to_node, 'kind': leg.kind},
            ))
            tstate = (
                leg_receipt.terminal_state
                if isinstance(leg_receipt.terminal_state, TerminalState)
                else TerminalState.BLOCKED
            )
            return ActionReceipt.build(
                action_name,
                plan_subchecks,
                terminal_state=tstate,
                reason=leg_receipt.reason or 'leg_failed',
                details={
                    'from_node': plan.from_node,
                    'to_node': plan.to_node,
                    'current_node': current_node,
                    'completed_legs': completed_legs,
                    'total_legs': total_legs,
                    'failed_leg': leg.to_dict(),
                    'leg_receipts': leg_receipts,
                    'mode': plan.mode,
                },
            )

        plan_subchecks.append(SubcheckReceipt(
            name=f'leg_{idx}_{leg.kind}_{leg.from_node}_to_{leg.to_node}',
            ok=True,
            required=True,
            reason=leg_receipt.reason,
            detail={'from_node': leg.from_node, 'to_node': leg.to_node, 'kind': leg.kind},
        ))
        if leg_receipt.status == 'degraded':
            for sc in leg_receipt.subchecks:
                if not sc.ok and not sc.required:
                    plan_subchecks.append(sc)

        completed_legs += 1
        current_node = leg.to_node

    final_receipt = ActionReceipt.build(
        action_name,
        plan_subchecks,
        terminal_state=TerminalState.TASK_COMPLETED,
        reason='transit_complete',
        details={
            'from_node': plan.from_node,
            'to_node': plan.to_node,
            'current_node': current_node,
            'completed_legs': completed_legs,
            'total_legs': total_legs,
            'failed_leg': None,
            'leg_receipts': leg_receipts,
            'mode': plan.mode,
        },
    )
    if final_receipt.status == 'degraded':
        final_receipt.reason = 'transit_complete_degraded'
    return final_receipt


__all__ = [
    'VALID_LEG_KINDS',
    'TransitNode',
    'TransitLeg',
    'TransitPlan',
    'TRANSIT_NODES',
    'STATIC_TRANSIT_EDGES',
    'resolve_transit_node',
    'default_hub_for_location',
    'plan_transit',
    'plan_return_to_hub',
    'execute_transit_leg',
    'execute_transit_plan',
]
