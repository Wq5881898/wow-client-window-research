"""Declarative Flight Master & Town Node Registry (extracted from `town.py` in Stage R2).

Separates Alliance Flight Master / Taxi node specifications and lookup helpers
from the interactive mouse/keyboard NPC machinery so new zones (e.g. Winterspring
Everlook, Felwood, Un'Goro) can be registered cleanly without editing `town.py`.
"""
from __future__ import annotations

from dataclasses import dataclass

from .constants import (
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


DEFAULT_FLIGHT_MASTER_SCAN_POINTS_FALLBACK = (
    (1020, 560), (960, 540), (900, 560), (1050, 520),
    (960, 480), (880, 520), (1000, 600), (920, 600),
)


@dataclass(frozen=True)
class FlightMasterSpec:
    """Declarative specification for a Flight Master / Taxi node unlock & flight location."""
    key: str
    npc_name: str
    node_name: str
    taxi_node_id: int
    zone: str = 'wetlands'
    world_xyz: tuple = ()
    npc_xy: tuple = ()
    stand_xy: tuple = ()
    face_heading: float = None
    scan_points: tuple = DEFAULT_FLIGHT_MASTER_SCAN_POINTS_FALLBACK
    approach_route: tuple = ()
    walk_out: tuple = ()
    close_candidates: tuple = ()
    escape_target_xy: tuple = (0.1010, 0.5962)
    map_id: int = 0
    zone_hash: int = None
    map_ui_xy: tuple = ()


_FLIGHT_MASTER_ALIASES = {
    'wetlands': 'menethil',
    'menethil_harbor': 'menethil',
    'stranglethorn': 'rebel_camp',
    'stv': 'rebel_camp',
    'dustwallow': 'theramore',
    'tanaris': 'gadgetzan',
    'duskwood': 'darkshire',
    'redridge': 'lakeshire',
    'westfall': 'sentinel_hill',
    'western_plaguelands': 'chillwind_camp',
    'western-plaguelands': 'chillwind_camp',
    'wpl': 'chillwind_camp',
    'chillwind': 'chillwind_camp',
    'winterspring': 'everlook',
    'darkshore': 'auberdine',
    'felwood': 'talonbranch_glade',
    'talonbranch': 'talonbranch_glade',
    'talonbranch-glade': 'talonbranch_glade',
}


def build_default_flight_master_profiles(
    *,
    default_scan_points,
    menethil_approach_route,
    menethil_walk_out,
    taxi_close_candidates,
    theramore_approach_route=(),
):
    """Build the Alliance Flight Master registry verified against local `acore_world` & `TaxiNodes.dbc`."""
    return {
        'stormwind': FlightMasterSpec(
            key='stormwind',
            npc_name='Dungar Longdrink',
            node_name='Stormwind, Elwynn',
            taxi_node_id=2,
            zone='stormwind',
            world_xyz=(-8835.76, 490.084, 109.699),
            npc_xy=(0.7095, 0.7251),
            stand_xy=(0.7100, 0.7248),
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=HASH_ZONE_STORMWIND,
        ),
        'sentinel_hill': FlightMasterSpec(
            key='sentinel_hill',
            npc_name='Thor',
            node_name='Sentinel Hill, Westfall',
            taxi_node_id=4,
            zone='westfall',
            world_xyz=(-10628.3, 1037.27, 34.192),
            npc_xy=(),
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=HASH_ZONE_WESTFALL,
        ),
        'lakeshire': FlightMasterSpec(
            key='lakeshire',
            npc_name='Ariena Stormfeather',
            node_name='Lakeshire, Redridge',
            taxi_node_id=5,
            zone='redridge',
            world_xyz=(-9435.21, -2234.88, 69.188),
            npc_xy=(),
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=None,
        ),
        'ironforge': FlightMasterSpec(
            key='ironforge',
            npc_name='Gryth Thurden',
            node_name='Ironforge, Dun Morogh',
            taxi_node_id=6,
            zone='ironforge',
            world_xyz=(-4821.1, -1152.4, 502.3),
            npc_xy=(0.5550, 0.4774),
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=HASH_ZONE_IRONFORGE,
        ),
        'menethil': FlightMasterSpec(
            key='menethil',
            npc_name='Shellei Brondir',
            node_name='Menethil Harbor, Wetlands',
            taxi_node_id=7,
            zone='wetlands',
            world_xyz=(-3793.2, -782.052, 9.09773),
            npc_xy=(0.0949, 0.5969),
            stand_xy=(0.0958, 0.5960),
            face_heading=2.16,
            scan_points=default_scan_points,
            approach_route=menethil_approach_route,
            walk_out=menethil_walk_out,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(0.1010, 0.5962),
            map_id=0,
            zone_hash=HASH_ZONE_WETLANDS,
        ),
        'darkshire': FlightMasterSpec(
            key='darkshire',
            npc_name='Felicia Maline',
            node_name='Darkshire, Duskwood',
            taxi_node_id=12,
            zone='duskwood',
            world_xyz=(-10513.8, -1258.79, 41.514),
            npc_xy=(0.7749, 0.4429),
            stand_xy=(0.77575, 0.44396),
            face_heading=0.878,
            scan_points=default_scan_points,
            approach_route=((0.7786, 0.4450), (0.77575, 0.44396)),
            close_candidates=taxi_close_candidates,
            escape_target_xy=(0.7786, 0.4450),
            map_id=0,
            zone_hash=HASH_ZONE_DUSKWOOD,
        ),
        'booty_bay': FlightMasterSpec(
            key='booty_bay',
            npc_name='Gyll',
            node_name='Booty Bay, Stranglethorn',
            taxi_node_id=19,
            zone='stranglethorn',
            world_xyz=(-14477.9, 464.101, 36.466),
            npc_xy=(0.2753, 0.7779),
            stand_xy=(0.2755, 0.7774),
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=HASH_ZONE_STRANGLETHORN,
        ),
        'theramore': FlightMasterSpec(
            key='theramore',
            npc_name='Baldruc',
            node_name='Theramore, Dustwallow Marsh',
            taxi_node_id=32,
            zone='dustwallow',
            world_xyz=(-3828.88, -4517.51, 10.744),
            npc_xy=(0.6748, 0.5130),
            stand_xy=(0.6749, 0.5142),
            scan_points=default_scan_points,
            approach_route=theramore_approach_route,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=1,
            zone_hash=HASH_ZONE_DUSTWALLOW,
        ),
        'gadgetzan': FlightMasterSpec(
            key='gadgetzan',
            npc_name='Bera Stonehammer',
            node_name='Gadgetzan, Tanaris',
            taxi_node_id=39,
            zone='tanaris',
            world_xyz=(-7224.87, -3738.21, 8.484),
            npc_xy=(0.5101, 0.2934),
            stand_xy=(0.5100, 0.2938),
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=1,
            zone_hash=HASH_ZONE_TANARIS,
        ),
        'rebel_camp': FlightMasterSpec(
            key='rebel_camp',
            npc_name='Nizzle',
            node_name='Rebel Camp, Stranglethorn Vale',
            taxi_node_id=195,
            zone='stranglethorn',
            world_xyz=(-11340.5, -219.14, 75.214),
            npc_xy=(0.3824, 0.0404),
            stand_xy=(0.3822, 0.0410),
            face_heading=None,  # dynamic: bearing stand->NPC (hardcoded 4.65 pointed away from Nizzle)
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=HASH_ZONE_STRANGLETHORN,
        ),
        'chillwind_camp': FlightMasterSpec(
            key='chillwind_camp',
            npc_name='Bibilfaz Featherwhistle',
            node_name='Chillwind Camp, Western Plaguelands',
            taxi_node_id=66,
            zone='western_plaguelands',
            world_xyz=(931.32, -1430.11, 64.67),
            npc_xy=(0.4295, 0.8495),
            stand_xy=(0.4299, 0.8497),
            face_heading=1.70,
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=0,
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
        ),
        'everlook': FlightMasterSpec(
            key='everlook',
            npc_name='Maethrya',
            node_name='Everlook, Winterspring',
            taxi_node_id=52,
            zone='winterspring',
            world_xyz=(6802.8, -4744.2, 701.7),
            npc_xy=(0.6236, 0.3656),
            stand_xy=(0.6236, 0.3656),
            face_heading=2.34,
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=1,
            zone_hash=HASH_ZONE_WINTERSPRING,
        ),
        'auberdine': FlightMasterSpec(
            key='auberdine',
            npc_name='Caylais Moonfeather',
            node_name='Auberdine, Darkshore',
            taxi_node_id=26,
            zone='darkshore',
            world_xyz=(6343.2, 561.651, 16.1047),
            npc_xy=(0.3634, 0.4558),
            stand_xy=(0.3634, 0.4558),
            face_heading=5.01,
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=1,
            zone_hash=HASH_ZONE_DARKSHORE,
        ),
        'talonbranch_glade': FlightMasterSpec(
            key='talonbranch_glade',
            npc_name='Mishellena',
            node_name='Talonbranch Glade, Felwood',
            taxi_node_id=65,
            zone='felwood',
            world_xyz=(6204.08, -1951.43, 571.581),
            npc_xy=(0.6249, 0.2424),
            stand_xy=(0.6249, 0.2424),
            face_heading=0.66,
            scan_points=default_scan_points,
            close_candidates=taxi_close_candidates,
            escape_target_xy=(),
            map_id=1,
            zone_hash=HASH_ZONE_FELWOOD,
        ),
    }


def make_registry_helpers(profiles, aliases=None):
    """Create register/get/list/resolve helpers bound to `profiles` dict."""
    alias_map = _FLIGHT_MASTER_ALIASES if aliases is None else aliases

    def register_flight_master_profile(spec):
        if not isinstance(spec, FlightMasterSpec) or not spec.key:
            raise ValueError('spec must be a FlightMasterSpec with a non-empty key')
        profiles[spec.key.lower()] = spec
        return spec

    def get_flight_master_profile(key):
        norm = str(key or '').strip().lower()
        norm = alias_map.get(norm, norm)
        if norm not in profiles:
            known = ', '.join(sorted(profiles))
            raise KeyError(f'unknown flight master profile {key!r}; known: {known}')
        return profiles[norm]

    def list_flight_master_profiles():
        return tuple(sorted(profiles))

    def resolve_flight_master_profile(profile_or_key_or_node_id):
        if isinstance(profile_or_key_or_node_id, FlightMasterSpec):
            return profile_or_key_or_node_id
        if isinstance(profile_or_key_or_node_id, int) and not isinstance(profile_or_key_or_node_id, bool):
            for spec in profiles.values():
                if int(spec.taxi_node_id) == int(profile_or_key_or_node_id):
                    return spec
            raise KeyError(f'unknown taxi_node_id {profile_or_key_or_node_id!r}')
        raw = str(profile_or_key_or_node_id or '').strip()
        if not raw:
            raise KeyError('empty flight master profile identifier')
        low = raw.lower()
        if low in profiles:
            return profiles[low]
        if low in alias_map and alias_map[low] in profiles:
            return profiles[alias_map[low]]
        if low.isdigit():
            return resolve_flight_master_profile(int(low))
        for spec in profiles.values():
            if spec.node_name.lower() == low or spec.npc_name.lower() == low:
                return spec
        matches = [spec for spec in profiles.values() if low in spec.node_name.lower()]
        if len(matches) == 1:
            return matches[0]
        known = ', '.join(sorted(profiles))
        raise KeyError(f'unknown flight master profile {profile_or_key_or_node_id!r}; known: {known}')

    return (
        register_flight_master_profile,
        get_flight_master_profile,
        list_flight_master_profiles,
        resolve_flight_master_profile,
    )


# ---------------------------------------------------------------------------
# Stage R4-A / Phase 2A: Declarative Vendor, Merchant Preset, Trainer & Town Hub registries
# ---------------------------------------------------------------------------

DEFAULT_VENDOR_SCAN_POINTS_FALLBACK = (
    (960, 520), (1020, 520), (900, 520), (960, 460),
    (1080, 540), (840, 540), (960, 580), (1140, 520),
)

# Canonical outdoor flight-master / vendor scan grid (all screen y <= 600 strictly above telemetry strip).
# Kept 1:1 with `town.DEFAULT_FLIGHT_MASTER_SCAN_POINTS` so `town_registry` has zero circular imports.
OUTDOOR_FLIGHT_MASTER_SCAN_POINTS = (
    (960, 500), (960, 440), (960, 540), (1020, 500), (900, 500),
    (1020, 440), (900, 440), (1080, 500), (840, 500), (960, 380),
    (1080, 440), (840, 440), (960, 580), (1160, 500), (760, 500),
)

KURRAN_VENDOR_SCAN_POINTS = (
    (960, 520), (1020, 520), (900, 520), (960, 460),
    (1120, 540), (840, 520), (1040, 560), (900, 560),
    (1280, 550), (1440, 550), (1560, 550), (760, 520),
    (960, 580), (1080, 580),
)

QUARTERMASTER_LEWIS_VENDOR_SCAN_POINTS = (
    (960, 520), (960, 460), (1020, 520), (900, 520),
    (1080, 520), (840, 520), (960, 580), (1040, 460),
    (880, 460), (1160, 540), (760, 540), (960, 400),
)

THARYNN_VENDOR_SCAN_POINTS = (
    (960, 520), (1020, 520), (900, 520), (960, 460),
    (1080, 540), (840, 540), (960, 580), (1140, 520),
)

WILLIAM_MACGREGOR_VENDOR_SCAN_POINTS = (
    (890, 340), (860, 340), (920, 340), (890, 380),
    (850, 380), (930, 380), (890, 300), (960, 340),
    (960, 400), (860, 420), (960, 480), (960, 520),
)

BINGUS_VENDOR_SCAN_POINTS = (
    (1025, 580), (1015, 548), (1033, 624),
)

CHILLWIND_CAMP_VENDOR_SCAN_POINTS = (
    (1060, 580), (1080, 615), (1030, 600), (1110, 580),
    (1040, 540), (1140, 600), (900, 600), (860, 580),
    (960, 615), (960, 560), (960, 520), (1020, 520),
    (900, 520), (1080, 520), (840, 520), (960, 460),
)

# Menethil Harbor repair/junk vendor Edwina Monzor scan points (pulled from cli.py).
EDWINA_VENDOR_SCAN_POINTS = (
    (1180, 620),
    (1175, 645),
    (1160, 620),
    (1200, 620),
    (1140, 600),
    (1080, 580),
    (1020, 560),
    (960, 560),
    (1060, 620),
    (1120, 650),
    (1210, 650),
)

# Gadgetzan short-goblin Krinkle Goodsteel low-Y prefix + outdoor scan points.
# Preserves all 8 existing verified hit points and adds lower-screen Goblin band
# (y=690..800, center spine first + left/right lateral offsets) so hover reliably
# locks onto short Goblin models across slight upward camera-pitch variations
# (live run sell_junk_1798678979862812600).
KRINKLE_GOBLIN_LOW_Y_SCAN_POINTS = (
    (1015, 650), (960, 650), (910, 650),
    (1015, 600), (960, 600), (910, 600),
    (1040, 680), (960, 690),
    (960, 720), (960, 755), (960, 790), (960, 800),
    (1020, 720), (900, 720),
    (1020, 755), (900, 755),
    (1010, 790), (910, 790),
    (900, 690),
)
KRINKLE_VENDOR_SCAN_POINTS = KRINKLE_GOBLIN_LOW_Y_SCAN_POINTS + OUTDOOR_FLIGHT_MASTER_SCAN_POINTS


@dataclass(frozen=True)
class VendorSpec:
    """Declarative specification for a town repair/junk vendor NPC."""
    key: str
    npc_name: str
    zone: str
    zone_hash: int
    map_id: int = 0
    can_repair: bool = True
    stationary: bool = True
    world_xyz: tuple = ()
    stand_world_xyz: tuple = ()
    npc_xy: tuple = ()
    stand_xy: tuple = ()
    face_heading: float | None = None
    scan_points: tuple = DEFAULT_VENDOR_SCAN_POINTS_FALLBACK
    gossip_menu_id: int = 0
    entry: int | None = None
    subname: str = ''
    description: str = ''


@dataclass(frozen=True)
class MerchantPreset:
    """Single-source-of-truth merchant preset for CLI `sell-junk` and `town_executors`."""
    key: str
    npc_name: str
    face_heading: float | None
    scan_points: tuple
    zone: str
    vendor_key: str | None = None
    zone_hash: int | None = None
    can_repair: bool = True
    description: str = ''


@dataclass(frozen=True)
class TrainerSpec:
    """Declarative specification for an Alliance Mage class trainer NPC."""
    key: str
    npc_name: str
    zone: str
    zone_hash: int
    map_id: int = 0
    gossip_buttons: tuple = ()
    patrolling: bool = False
    indoor_route_key: str | None = None
    world_xyz: tuple = ()
    stand_world_xyz: tuple = ()
    face_heading: float | None = None
    description: str = ''


@dataclass(frozen=True)
class TownHubSpec:
    """Aggregates verified Alliance services available at a town or camp hub."""
    key: str
    display_name: str
    zone: str
    zone_hash: int
    map_id: int = 0
    flight_master_key: str | None = None
    vendor_keys: tuple = ()
    trainer_keys: tuple = ()
    mailbox_key: str | None = None
    description: str = ''
    innkeeper_key: str | None = None
    innkeeper_npc: str | None = None
    route_assets: tuple = ()


def build_default_vendor_profiles() -> dict[str, VendorSpec]:
    """Verified Alliance vendor & repair NPCs referenced across 1-60 runs."""
    return {
        'kurran': VendorSpec(
            key='kurran',
            npc_name='Kurran Steele',
            zone='elwynn-forest',
            zone_hash=HASH_ZONE_ELWYNN_FOREST,
            map_id=0,
            can_repair=True,
            face_heading=1.10,
            scan_points=KURRAN_VENDOR_SCAN_POINTS,
            description='Goldshire inn-side blacksmith/repair vendor',
        ),
        'tharynn': VendorSpec(
            key='tharynn',
            npc_name='Tharynn Bouden',
            zone='elwynn-forest',
            zone_hash=HASH_ZONE_ELWYNN_FOREST,
            map_id=0,
            can_repair=False,
            scan_points=THARYNN_VENDOR_SCAN_POINTS,
            description='Goldshire trade supplies vendor',
        ),
        'macgregor': VendorSpec(
            key='macgregor',
            npc_name='William MacGregor',
            zone='westfall',
            zone_hash=HASH_ZONE_WESTFALL,
            map_id=0,
            can_repair=True,
            npc_xy=(0.5772, 0.5380),
            face_heading=3.25,
            scan_points=WILLIAM_MACGREGOR_VENDOR_SCAN_POINTS,
            description='Sentinel Hill outdoor repair vendor',
        ),
        'lewis': VendorSpec(
            key='lewis',
            npc_name='Quartermaster Lewis',
            zone='westfall',
            zone_hash=HASH_ZONE_WESTFALL,
            map_id=0,
            can_repair=False,
            scan_points=QUARTERMASTER_LEWIS_VENDOR_SCAN_POINTS,
            description='Sentinel Hill outdoor vendor',
        ),
        'bingus': VendorSpec(
            key='bingus',
            npc_name='Bingus',
            zone='ironforge',
            zone_hash=HASH_ZONE_IRONFORGE,
            map_id=0,
            can_repair=True,
            scan_points=BINGUS_VENDOR_SCAN_POINTS,
            description='Ironforge repair vendor',
        ),
        'edwina': VendorSpec(
            key='edwina',
            npc_name='Edwina Monzor',
            zone='wetlands',
            zone_hash=HASH_ZONE_WETLANDS,
            map_id=0,
            can_repair=True,
            stationary=True,
            face_heading=2.80,
            scan_points=EDWINA_VENDOR_SCAN_POINTS,
            description='Menethil Harbor repair & junk vendor',
        ),
        'morg': VendorSpec(
            key='morg',
            npc_name='Morg Gnarltree',
            zone='duskwood',
            zone_hash=HASH_ZONE_DUSKWOOD,
            map_id=0,
            can_repair=True,
            stationary=True,
            entry=226,
            subname='Blacksmithing Supplies',
            npc_xy=(0.740, 0.489),
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            description='Darkshire outdoor blacksmith/repair vendor (entry=226)',
        ),
        'gavin': VendorSpec(
            key='gavin',
            npc_name='Gavin Gnarltree',
            zone='duskwood',
            zone_hash=HASH_ZONE_DUSKWOOD,
            map_id=0,
            can_repair=True,
            stationary=True,
            entry=225,
            subname='Weaponsmith',
            npc_xy=(0.736, 0.500),
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            description='Darkshire outdoor weapons/repair vendor (entry=225)',
        ),
        'jaquilina': VendorSpec(
            key='jaquilina',
            npc_name='Jaquilina Dramet',
            zone='stranglethorn',
            zone_hash=HASH_ZONE_STRANGLETHORN,
            map_id=0,
            can_repair=True,
            description='Nesingwary Expedition camp repair vendor',
        ),
        'piter': VendorSpec(
            key='piter',
            npc_name='Piter Verance',
            zone='dustwallow',
            zone_hash=HASH_ZONE_DUSTWALLOW,
            map_id=1,
            can_repair=True,
            stationary=True,
            entry=4890,
            subname='Weaponsmith & Armorer',
            world_xyz=(-3708.59, -4513.15, 11.99),
            stand_world_xyz=(-3712.0, -4514.95, 12.16),
            npc_xy=(0.67393, 0.47864),
            stand_xy=(0.67428, 0.47962),
            face_heading=None,
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            description='Theramore Foothold Citadel repair & junk vendor',
        ),
        'krinkle': VendorSpec(
            key='krinkle',
            npc_name='Krinkle Goodsteel',
            zone='tanaris',
            zone_hash=HASH_ZONE_TANARIS,
            map_id=1,
            can_repair=True,
            stationary=True,
            entry=5411,
            subname='Blacksmithing Supplies',
            world_xyz=(-7200.43, -3769.82, 8.5),
            stand_world_xyz=(-7200.43, -3769.82, 8.7),
            npc_xy=(0.51465, 0.28814),
            stand_xy=(0.51465, 0.28814),
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            description='Gadgetzan repair & junk vendor (acore_world entry=5411, guid=21823)',
        ),
        'leonard': VendorSpec(
            key='leonard',
            npc_name='Leonard Porter',
            zone='western-plaguelands',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            map_id=0,
            can_repair=True,
            stationary=True,
            entry=12942,
            subname='Leatherworking Supplies',
            world_xyz=(949.885, -1435.65, 62.6731),
            stand_world_xyz=(950.226, -1432.871, 62.6731),
            npc_xy=(0.43077, 0.84306),
            stand_xy=(0.43013, 0.84294),
            face_heading=4.5903,
            scan_points=CHILLWIND_CAMP_VENDOR_SCAN_POINTS,
            description='Chillwind Camp stationary repair & junk vendor',
        ),
        'daleohm': VendorSpec(
            key='daleohm',
            npc_name='Wixxrak',
            zone='winterspring',
            zone_hash=HASH_ZONE_WINTERSPRING,
            map_id=1,
            can_repair=True,
            stationary=True,
            entry=11184,
            subname='Weaponsmith & Gunsmith',
            world_xyz=(6733.39, -4699.04, 721.453),
            stand_world_xyz=(6735.8, -4696.4, 721.81),
            npc_xy=(0.61724, 0.38027),
            stand_xy=(0.61686, 0.37976),
            face_heading=3.9725,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            gossip_menu_id=0,
            description=(
                'Everlook neutral Goblin repair & junk vendor — WotLK 3.3.5a acore_world '
                'verified NPC Wixxrak (entry=11184, guid=42271, npcflag=4480 VENDOR|AMMO|REPAIR; '
                'Cataclysm NPC Daleohm is absent from 3.3.5a and entry=11188 is non-repair Evie Whirlbrew)'
            ),
        ),
        'wixxrak': VendorSpec(
            key='wixxrak',
            npc_name='Wixxrak',
            zone='winterspring',
            zone_hash=HASH_ZONE_WINTERSPRING,
            map_id=1,
            can_repair=True,
            stationary=True,
            entry=11184,
            subname='Weaponsmith & Gunsmith',
            world_xyz=(6733.39, -4699.04, 721.453),
            stand_world_xyz=(6735.8, -4696.4, 721.81),
            npc_xy=(0.61724, 0.38027),
            stand_xy=(0.61686, 0.37976),
            face_heading=3.9725,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            gossip_menu_id=0,
            description='Everlook neutral Goblin repair & junk vendor (acore_world entry=11184, guid=42271)',
        ),
    }


def build_default_trainer_profiles() -> dict[str, TrainerSpec]:
    """Verified Alliance Mage trainers with gossip priorities and indoor route links."""
    return {
        'zaldimar': TrainerSpec(
            key='zaldimar',
            npc_name='Zaldimar Wefhellt',
            zone='elwynn-forest',
            zone_hash=HASH_ZONE_ELWYNN_FOREST,
            map_id=0,
            gossip_buttons=('GossipTitleButton1',),
            patrolling=False,
            indoor_route_key=None,
            description='Goldshire Lion\'s Pride Inn upstairs Mage trainer',
        ),
        'elsharin': TrainerSpec(
            key='elsharin',
            npc_name='Elsharin',
            zone='stormwind',
            zone_hash=HASH_ZONE_STORMWIND,
            map_id=0,
            gossip_buttons=('GossipTitleButton1',),
            patrolling=False,
            indoor_route_key='stormwind_mage_tower',
            description='Stormwind Wizard\'s Sanctum Mage trainer (portal edge 20->21)',
        ),
        'juli': TrainerSpec(
            key='juli',
            npc_name='Juli Stormkettle',
            zone='ironforge',
            zone_hash=HASH_ZONE_IRONFORGE,
            map_id=0,
            # Magecraft quest shifts training option to Button3; keep Button1/Button4 fallbacks.
            gossip_buttons=('GossipTitleButton3', 'GossipTitleButton1', 'GossipTitleButton4'),
            patrolling=False,
            indoor_route_key=None,
            description='Ironforge Hall of Mysteries Mage trainer',
        ),
        'horace': TrainerSpec(
            key='horace',
            npc_name='Horace Alder',
            zone='dustwallow',
            zone_hash=HASH_ZONE_DUSTWALLOW,
            map_id=1,
            gossip_buttons=('GossipTitleButton1',),
            patrolling=True,
            indoor_route_key='theramore_mage_tower',
            world_xyz=(-3738.56, -4442.27, 56.36),
            stand_world_xyz=(-3746.261, -4457.064, 56.256),
            description='Theramore Mage Tower top-floor patrolling Mage trainer (use Shift+V green bar)',
        ),
    }


def build_default_town_hubs() -> dict[str, TownHubSpec]:
    """Unified Alliance town & camp hub directory linking FM, vendors, trainers, and mailboxes."""
    return {
        'goldshire': TownHubSpec(
            key='goldshire',
            display_name='Goldshire',
            zone='elwynn-forest',
            zone_hash=HASH_ZONE_ELWYNN_FOREST,
            map_id=0,
            flight_master_key=None,
            vendor_keys=('kurran', 'tharynn'),
            trainer_keys=('zaldimar',),
            mailbox_key='goldshire',
            description='Starter Alliance hub in Elwynn Forest',
            innkeeper_key='goldshire',
            innkeeper_npc='Innkeeper Farley',
            route_assets=(
                ('inn', 'goldshire_inn_farley_v1.json'),
                ('blacksmith', 'goldshire_blacksmith_kurran_v1.json'),
                ('vendor', 'goldshire_vendor_tharynn_v1.json'),
                ('mailbox', 'goldshire_mailbox_v1.json'),
            ),
        ),
        'stormwind': TownHubSpec(
            key='stormwind',
            display_name='Stormwind City',
            zone='stormwind',
            zone_hash=HASH_ZONE_STORMWIND,
            map_id=0,
            flight_master_key='stormwind',
            vendor_keys=(),
            trainer_keys=('elsharin',),
            mailbox_key='stormwind_mage_quarter',
            description='Eastern Kingdoms capital hub with Wizard\'s Sanctum trainer & mailbox',
            innkeeper_key='stormwind',
            innkeeper_npc='Innkeeper Allison',
            route_assets=(
                ('flight_master', 'stormwind_flight_master_dungar_v1.json'),
                ('inn', 'stormwind_inn_allison_v1.json'),
                ('mailbox', 'stormwind_mage_quarter_mailbox_v1.json'),
                ('mage_tower', 'stormwind_mage_tower_3d_v1.json'),
                ('boat_auberdine', 'stormwind_auberdine_boat_v1.json'),
            ),
        ),
        'sentinel_hill': TownHubSpec(
            key='sentinel_hill',
            display_name='Sentinel Hill',
            zone='westfall',
            zone_hash=HASH_ZONE_WESTFALL,
            map_id=0,
            flight_master_key='sentinel_hill',
            vendor_keys=('macgregor', 'lewis'),
            trainer_keys=(),
            mailbox_key=None,
        ),
        'ironforge': TownHubSpec(
            key='ironforge',
            display_name='Ironforge',
            zone='ironforge',
            zone_hash=HASH_ZONE_IRONFORGE,
            map_id=0,
            flight_master_key='ironforge',
            vendor_keys=('bingus',),
            trainer_keys=('juli',),
            mailbox_key=None,
            description='Primary Lv58 Alliance training & flight hub near WPL',
        ),
        'menethil': TownHubSpec(
            key='menethil',
            display_name='Menethil Harbor',
            zone='wetlands',
            zone_hash=HASH_ZONE_WETLANDS,
            map_id=0,
            flight_master_key='menethil',
            vendor_keys=('edwina',),
            trainer_keys=(),
            mailbox_key=None,
            description='Wetlands Alliance port hub with Shellei Brondir (FM #7), Edwina Monzor repair vendor, Deepwater Tavern (Innkeeper Helbrek), and Theramore boat pier',
            innkeeper_key='menethil',
            innkeeper_npc='Innkeeper Helbrek',
            route_assets=(
                ('flight_master', 'menethil_flight_master_shellei_v1.json'),
                ('inn', 'menethil_inn_helbrek_v1.json'),
                ('boat', 'menethil_theramore_boat_v1.json'),
                ('fm_to_greenbelt', 'menethil_fm_to_greenbelt_v1.json'),
            ),
        ),
        'darkshire': TownHubSpec(
            key='darkshire',
            display_name='Darkshire',
            zone='duskwood',
            zone_hash=HASH_ZONE_DUSKWOOD,
            map_id=0,
            flight_master_key='darkshire',
            vendor_keys=('morg', 'gavin'),
            trainer_keys=(),
            mailbox_key=None,
            description='Duskwood Alliance hub with Felicia Maline (FM #12), Morg/Gavin Gnarltree outdoor repair vendors, Scarlet Raven Tavern (Innkeeper Trelayne), and HR-038 3D mailbox route',
            innkeeper_key='darkshire',
            innkeeper_npc='Innkeeper Trelayne',
            route_assets=(
                ('flight_master', 'darkshire_flight_master_felicia_v1.json'),
                ('inn', 'darkshire_inn_trelayne_v1.json'),
                ('mailbox', 'darkshire_mailbox_v1.json'),
            ),
        ),
        'rebel_camp': TownHubSpec(
            key='rebel_camp',
            display_name='Rebel Camp',
            zone='stranglethorn',
            zone_hash=HASH_ZONE_STRANGLETHORN,
            map_id=0,
            flight_master_key='rebel_camp',
            vendor_keys=('jaquilina',),
            trainer_keys=(),
            mailbox_key=None,
        ),
        'theramore': TownHubSpec(
            key='theramore',
            display_name='Theramore Isle',
            zone='dustwallow',
            zone_hash=HASH_ZONE_DUSTWALLOW,
            map_id=1,
            flight_master_key='theramore',
            vendor_keys=('piter',),
            trainer_keys=('horace',),
            mailbox_key='theramore',
            description='Kalimdor Alliance hub with Mage Tower trainer Horace Alder and Inn front-door mailbox',
            innkeeper_key='theramore',
            innkeeper_npc='Innkeeper Janene',
            route_assets=(
                ('flight_master', 'theramore_flight_master_baldruc_v1.json'),
                ('inn', 'theramore_inn_janene_v1.json'),
                ('vendor', 'theramore_vendor_piter_v1.json'),
                ('mailbox', 'theramore_mailbox_v1.json'),
                ('mage_tower', 'theramore_mage_tower_v1.json'),
            ),
        ),
        'gadgetzan': TownHubSpec(
            key='gadgetzan',
            display_name='Gadgetzan',
            zone='tanaris',
            zone_hash=HASH_ZONE_TANARIS,
            map_id=1,
            flight_master_key='gadgetzan',
            vendor_keys=('krinkle',),
            trainer_keys=(),
            mailbox_key='gadgetzan',
            description='Kalimdor Lv40-50 Tanaris hub with Bera Stonehammer (FM #39), Krinkle Goodsteel repair vendor, and Inn mailbox',
            innkeeper_key='gadgetzan',
            innkeeper_npc='Innkeeper Fizzgrimble',
            route_assets=(
                ('flight_master', 'gadgetzan_flight_master_bera_v1.json'),
                ('inn', 'gadgetzan_inn_fizzgrimble_v1.json'),
                ('vendor', 'gadgetzan_vendor_krinkle_v1.json'),
                ('mailbox', 'gadgetzan_mailbox_v1.json'),
                ('south_gate', 'gadgetzan_south_gate_corridor_v1.json'),
            ),
        ),
        'chillwind_camp': TownHubSpec(
            key='chillwind_camp',
            display_name='Chillwind Camp',
            zone='western-plaguelands',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            map_id=0,
            flight_master_key='chillwind_camp',
            vendor_keys=('leonard',),
            trainer_keys=(),
            mailbox_key=None,
            description='Western Plaguelands Lv50-56 Alliance hub with Bibilfaz Featherwhistle (FM #66) and Leonard Porter stationary repair vendor (entry=12942)',
            route_assets=(
                ('vendor', 'chillwind_fm_to_leonard_v1.json'),
            ),
        ),
        'everlook': TownHubSpec(
            key='everlook',
            display_name='Everlook',
            zone='winterspring',
            zone_hash=HASH_ZONE_WINTERSPRING,
            map_id=1,
            flight_master_key='everlook',
            vendor_keys=('daleohm', 'wixxrak'),
            trainer_keys=(),
            mailbox_key=None,
            description='Winterspring Lv56-60 neutral Goblin hub with Maethrya (FM #52), Wixxrak repair vendor (entry=11184, legacy key daleohm), and Everlook Inn (Innkeeper Vizzie)',
            innkeeper_key='everlook',
            innkeeper_npc='Innkeeper Vizzie',
            route_assets=(
                ('flight_master', 'winterspring_to_everlook_to_patrol1_v1.json'),
                ('vendor', 'everlook_fm_to_daleohm_v1.json'),
                ('overland_auberdine', 'auberdine_to_everlook_v1.json'),
            ),
        ),
        'auberdine': TownHubSpec(
            key='auberdine',
            display_name='Auberdine',
            zone='darkshore',
            zone_hash=HASH_ZONE_DARKSHORE,
            map_id=1,
            flight_master_key='auberdine',
            vendor_keys=(),
            trainer_keys=(),
            mailbox_key=None,
            description="Darkshore Alliance port hub with Caylais Moonfeather (FM #26), Stormwind Harbor boat ('The Bravery', TaxiPath 967), and Northern Kalimdor overland gateway to Felwood/Winterspring",
            route_assets=(
                ('boat', 'stormwind_auberdine_boat_v1.json'),
                ('overland_everlook', 'auberdine_to_everlook_v1.json'),
            ),
        ),
        'talonbranch_glade': TownHubSpec(
            key='talonbranch_glade',
            display_name='Talonbranch Glade',
            zone='felwood',
            zone_hash=HASH_ZONE_FELWOOD,
            map_id=1,
            flight_master_key='talonbranch_glade',
            vendor_keys=(),
            trainer_keys=(),
            mailbox_key=None,
            description='Felwood Alliance outpost with Mishellena (FM #65) bridging Auberdine and Timbermaw Hold Tunnel -> Everlook',
            route_assets=(
                ('overland_everlook', 'auberdine_to_everlook_v1.json'),
            ),
        ),
    }


VENDOR_PROFILES: dict[str, VendorSpec] = build_default_vendor_profiles()
TRAINER_PROFILES: dict[str, TrainerSpec] = build_default_trainer_profiles()
TOWN_HUBS: dict[str, TownHubSpec] = build_default_town_hubs()


def build_default_merchant_presets() -> dict[str, MerchantPreset]:
    """Single source of truth for `sell-junk` / `town_executors` merchant presets.

    Preserves every legacy CLI preset key (`kurran`, `lewis`, `macgregor`, `tharynn`,
    `custom`, `bingus`, `chillwind`, `leonard`, `edwina`, `piter`, `theramore`,
    `krinkle`, `gadgetzan`) plus completed hub/vendor aliases (`menethil`, `darkshire`,
    `morg`, `gavin`, `everlook`, `daleohm`, `jaquilina`, `rebel_camp`).
    """
    return {
        'kurran': MerchantPreset(
            key='kurran',
            vendor_key='kurran',
            npc_name='Kurran Steele',
            face_heading=1.10,
            scan_points=KURRAN_VENDOR_SCAN_POINTS,
            zone='elwynn',
            zone_hash=HASH_ZONE_ELWYNN_FOREST,
            can_repair=True,
            description='Goldshire blacksmith/repair vendor',
        ),
        'lewis': MerchantPreset(
            key='lewis',
            vendor_key='lewis',
            npc_name='Quartermaster Lewis',
            face_heading=None,
            scan_points=QUARTERMASTER_LEWIS_VENDOR_SCAN_POINTS,
            zone='westfall',
            zone_hash=HASH_ZONE_WESTFALL,
            can_repair=False,
            description='Sentinel Hill outdoor vendor',
        ),
        'macgregor': MerchantPreset(
            key='macgregor',
            vendor_key='macgregor',
            npc_name='William MacGregor',
            face_heading=None,
            scan_points=WILLIAM_MACGREGOR_VENDOR_SCAN_POINTS,
            zone='westfall',
            zone_hash=HASH_ZONE_WESTFALL,
            can_repair=True,
            description='Sentinel Hill outdoor repair vendor',
        ),
        'tharynn': MerchantPreset(
            key='tharynn',
            vendor_key='tharynn',
            npc_name='Tharynn Bouden',
            face_heading=None,
            scan_points=THARYNN_VENDOR_SCAN_POINTS,
            zone='elwynn',
            zone_hash=HASH_ZONE_ELWYNN_FOREST,
            can_repair=False,
            description='Goldshire trade supplies vendor',
        ),
        'custom': MerchantPreset(
            key='custom',
            vendor_key=None,
            npc_name='Kurran Steele',
            face_heading=None,
            scan_points=WILLIAM_MACGREGOR_VENDOR_SCAN_POINTS,
            zone='westfall',
            zone_hash=HASH_ZONE_WESTFALL,
            can_repair=True,
            description='Custom merchant preset (override via --npc / --zone / --face-heading)',
        ),
        'bingus': MerchantPreset(
            key='bingus',
            vendor_key='bingus',
            npc_name='Bingus',
            face_heading=None,
            scan_points=BINGUS_VENDOR_SCAN_POINTS,
            zone='ironforge',
            zone_hash=HASH_ZONE_IRONFORGE,
            can_repair=True,
            description='Ironforge repair vendor',
        ),
        'chillwind': MerchantPreset(
            key='chillwind',
            vendor_key='leonard',
            npc_name='Leonard Porter',
            face_heading=4.5903,
            scan_points=CHILLWIND_CAMP_VENDOR_SCAN_POINTS,
            zone='western-plaguelands',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            can_repair=True,
            description='Chillwind Camp stationary repair & junk vendor',
        ),
        'leonard': MerchantPreset(
            key='leonard',
            vendor_key='leonard',
            npc_name='Leonard Porter',
            face_heading=4.5903,
            scan_points=CHILLWIND_CAMP_VENDOR_SCAN_POINTS,
            zone='western-plaguelands',
            zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
            can_repair=True,
            description='Chillwind Camp stationary repair & junk vendor',
        ),
        'edwina': MerchantPreset(
            key='edwina',
            vendor_key='edwina',
            npc_name='Edwina Monzor',
            face_heading=2.80,
            scan_points=EDWINA_VENDOR_SCAN_POINTS,
            zone='wetlands',
            zone_hash=HASH_ZONE_WETLANDS,
            can_repair=True,
            description='Menethil Harbor repair & junk vendor',
        ),
        'menethil': MerchantPreset(
            key='menethil',
            vendor_key='edwina',
            npc_name='Edwina Monzor',
            face_heading=2.80,
            scan_points=EDWINA_VENDOR_SCAN_POINTS,
            zone='wetlands',
            zone_hash=HASH_ZONE_WETLANDS,
            can_repair=True,
            description='Menethil Harbor repair & junk vendor (alias of edwina)',
        ),
        'morg': MerchantPreset(
            key='morg',
            vendor_key='morg',
            npc_name='Morg Gnarltree',
            face_heading=None,
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            zone='duskwood',
            zone_hash=HASH_ZONE_DUSKWOOD,
            can_repair=True,
            description='Darkshire outdoor blacksmith/repair vendor',
        ),
        'darkshire': MerchantPreset(
            key='darkshire',
            vendor_key='morg',
            npc_name='Morg Gnarltree',
            face_heading=None,
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            zone='duskwood',
            zone_hash=HASH_ZONE_DUSKWOOD,
            can_repair=True,
            description='Darkshire outdoor blacksmith/repair vendor (alias of morg)',
        ),
        'gavin': MerchantPreset(
            key='gavin',
            vendor_key='gavin',
            npc_name='Gavin Gnarltree',
            face_heading=None,
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            zone='duskwood',
            zone_hash=HASH_ZONE_DUSKWOOD,
            can_repair=True,
            description='Darkshire outdoor weapons/repair vendor',
        ),
        'jaquilina': MerchantPreset(
            key='jaquilina',
            vendor_key='jaquilina',
            npc_name='Jaquilina Dramet',
            face_heading=None,
            scan_points=DEFAULT_VENDOR_SCAN_POINTS_FALLBACK,
            zone='stranglethorn',
            zone_hash=HASH_ZONE_STRANGLETHORN,
            can_repair=True,
            description='Nesingwary Expedition camp repair vendor',
        ),
        'rebel_camp': MerchantPreset(
            key='rebel_camp',
            vendor_key='jaquilina',
            npc_name='Jaquilina Dramet',
            face_heading=None,
            scan_points=DEFAULT_VENDOR_SCAN_POINTS_FALLBACK,
            zone='stranglethorn',
            zone_hash=HASH_ZONE_STRANGLETHORN,
            can_repair=True,
            description='Stranglethorn camp repair vendor (alias of jaquilina)',
        ),
        'piter': MerchantPreset(
            key='piter',
            vendor_key='piter',
            npc_name='Piter Verance',
            face_heading=None,
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            zone='dustwallow',
            zone_hash=HASH_ZONE_DUSTWALLOW,
            can_repair=True,
            description='Theramore Foothold Citadel repair & junk vendor',
        ),
        'theramore': MerchantPreset(
            key='theramore',
            vendor_key='piter',
            npc_name='Piter Verance',
            face_heading=None,
            scan_points=OUTDOOR_FLIGHT_MASTER_SCAN_POINTS,
            zone='dustwallow',
            zone_hash=HASH_ZONE_DUSTWALLOW,
            can_repair=True,
            description='Theramore Foothold Citadel repair & junk vendor (alias of piter)',
        ),
        'krinkle': MerchantPreset(
            key='krinkle',
            vendor_key='krinkle',
            npc_name='Krinkle Goodsteel',
            face_heading=None,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            zone='tanaris',
            zone_hash=HASH_ZONE_TANARIS,
            can_repair=True,
            description='Gadgetzan repair & junk vendor',
        ),
        'gadgetzan': MerchantPreset(
            key='gadgetzan',
            vendor_key='krinkle',
            npc_name='Krinkle Goodsteel',
            face_heading=None,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            zone='tanaris',
            zone_hash=HASH_ZONE_TANARIS,
            can_repair=True,
            description='Gadgetzan repair & junk vendor (alias of krinkle)',
        ),
        'daleohm': MerchantPreset(
            key='daleohm',
            vendor_key='daleohm',
            npc_name='Wixxrak',
            face_heading=3.9725,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            zone='winterspring',
            zone_hash=HASH_ZONE_WINTERSPRING,
            can_repair=True,
            description='Everlook neutral Goblin repair & junk vendor (WotLK 3.3.5a Wixxrak, entry=11184)',
        ),
        'wixxrak': MerchantPreset(
            key='wixxrak',
            vendor_key='wixxrak',
            npc_name='Wixxrak',
            face_heading=3.9725,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            zone='winterspring',
            zone_hash=HASH_ZONE_WINTERSPRING,
            can_repair=True,
            description='Everlook neutral Goblin repair & junk vendor (acore_world entry=11184)',
        ),
        'everlook': MerchantPreset(
            key='everlook',
            vendor_key='daleohm',
            npc_name='Wixxrak',
            face_heading=3.9725,
            scan_points=KRINKLE_VENDOR_SCAN_POINTS,
            zone='winterspring',
            zone_hash=HASH_ZONE_WINTERSPRING,
            can_repair=True,
            description='Everlook neutral Goblin repair & junk vendor (alias of daleohm/wixxrak)',
        ),
    }


MERCHANT_PRESETS: dict[str, MerchantPreset] = build_default_merchant_presets()

_MERCHANT_ALIASES: dict[str, str] = {
    'goldshire': 'kurran',
    'sentinel_hill': 'macgregor',
    'ironforge': 'bingus',
    'chillwind_camp': 'leonard',
    'wetlands': 'edwina',
    'menethil_harbor': 'edwina',
    'duskwood': 'morg',
    'dustwallow': 'piter',
    'tanaris': 'krinkle',
    'winterspring': 'daleohm',
}


def list_merchant_presets() -> tuple[str, ...]:
    """Return canonical merchant preset keys (preserving CLI choice ordering)."""
    return tuple(MERCHANT_PRESETS.keys())


def resolve_merchant_preset(
    merchant_key: str,
    *,
    npc_name: str | None = None,
    face_heading: float | None = None,
    zone: str | None = None,
) -> MerchantPreset:
    """Resolve a merchant preset by preset key, alias, vendor key, or hub key, applying optional overrides."""
    norm = str(merchant_key or '').strip().lower()
    norm = _MERCHANT_ALIASES.get(norm, norm)
    preset = MERCHANT_PRESETS.get(norm)
    if preset is None:
        if norm in VENDOR_PROFILES:
            vspec = VENDOR_PROFILES[norm]
            preset = MerchantPreset(
                key=vspec.key,
                vendor_key=vspec.key,
                npc_name=vspec.npc_name,
                face_heading=vspec.face_heading,
                scan_points=vspec.scan_points,
                zone=vspec.zone,
                zone_hash=vspec.zone_hash,
                can_repair=vspec.can_repair,
                description=vspec.description,
            )
        elif norm in TOWN_HUBS and TOWN_HUBS[norm].vendor_keys:
            return resolve_merchant_preset(
                TOWN_HUBS[norm].vendor_keys[0],
                npc_name=npc_name,
                face_heading=face_heading,
                zone=zone,
            )
        else:
            known = ', '.join(sorted(MERCHANT_PRESETS))
            raise KeyError(f'unknown merchant preset {merchant_key!r}; known: {known}')

    eff_npc = str(npc_name).strip() if npc_name else preset.npc_name
    eff_heading = face_heading if face_heading is not None else preset.face_heading
    eff_zone = str(zone).strip() if zone else preset.zone
    if (
        eff_npc == preset.npc_name
        and eff_heading == preset.face_heading
        and eff_zone == preset.zone
    ):
        return preset
    return MerchantPreset(
        key=preset.key,
        vendor_key=preset.vendor_key,
        npc_name=eff_npc,
        face_heading=eff_heading,
        scan_points=preset.scan_points,
        zone=eff_zone,
        zone_hash=preset.zone_hash,
        can_repair=preset.can_repair,
        description=preset.description,
    )


def get_vendor_profile(key: str) -> VendorSpec:
    norm = str(key or '').strip().lower()
    if norm not in VENDOR_PROFILES:
        raise KeyError(f'unknown vendor profile {key!r}; known: {sorted(VENDOR_PROFILES)}')
    return VENDOR_PROFILES[norm]


def list_vendor_profiles() -> tuple[str, ...]:
    return tuple(sorted(VENDOR_PROFILES))


def get_trainer_profile(key: str) -> TrainerSpec:
    norm = str(key or '').strip().lower()
    if norm not in TRAINER_PROFILES:
        raise KeyError(f'unknown trainer profile {key!r}; known: {sorted(TRAINER_PROFILES)}')
    return TRAINER_PROFILES[norm]


def list_trainer_profiles() -> tuple[str, ...]:
    return tuple(sorted(TRAINER_PROFILES))


def get_town_hub(key: str) -> TownHubSpec:
    norm = str(key or '').strip().lower()
    if norm not in TOWN_HUBS:
        raise KeyError(f'unknown town hub {key!r}; known: {sorted(TOWN_HUBS)}')
    return TOWN_HUBS[norm]


def list_town_hubs() -> tuple[str, ...]:
    return tuple(sorted(TOWN_HUBS))


def find_town_hub_for_zone(zone_key_or_hash) -> TownHubSpec | None:
    """Resolve the primary `TownHubSpec` for a zone key or integer `zone_hash`."""
    if isinstance(zone_key_or_hash, int) and not isinstance(zone_key_or_hash, bool):
        for hub in TOWN_HUBS.values():
            if hub.zone_hash == zone_key_or_hash:
                return hub
        return None
    norm = str(zone_key_or_hash or '').strip().lower()
    for hub in TOWN_HUBS.values():
        if hub.zone == norm or hub.key == norm:
            return hub
    return None
