"""Zero-typing Action Bar slot verification and alignment planner.

Builds on:
  - `action_bar_profile.json` (HR-029 single source of truth for Bar 1 / Bar 2 keybinds)
  - Protocol v22 `action_slot_probe` telemetry (`action_slot_probe_slot`,
    `action_slot_probe_kind`, `action_slot_probe_id`)
  - `consumable_sync.py` & `mana_gem.py` rank tables
  - `spellbook.py` (`action_bar_slot_target`, `bind_spells_to_bar`) and
    `WowProbeTown` zero-chat bag/spellbook read-only probes

Never emits `/run` chat commands or remaps keys. Produces structured mismatches
and zero-typing alignment plans suitable for both pre-flight `parity_gate`
warnings and interactive / automated slot alignment.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any, Callable, Iterable

from .constants import (
    DEFAULT_ACTION_BAR_PROFILE_PATH,
    VK_ESCAPE,
    load_live_action_bar_config,
    parse_key_spec,
)
from .consumable_sync import (
    CONJURED_FOOD_RANKS,
    CONJURED_WATER_RANKS,
    DEFAULT_FOOD_SLOT,
    DEFAULT_WATER_SLOT,
    FOOD_ITEM_IDS,
    FOOD_RANKS_ASC,
    WATER_ITEM_IDS,
    WATER_RANKS_ASC,
)
from .mana_gem import GEMS as MANA_GEM_RANKS_RAW, GEM_IDS as MANA_GEM_ITEM_IDS
from .spellbook import (
    CONJURED_FOOD_ITEM_IDS,
    CONJURED_WATER_ITEM_IDS,
    action_bar_slot_target,
    bind_spells_to_bar,
)


# Protocol v22 `action_slot_probe_kind` encoding (WowProbeLive.lua:resolve_action_slot)
ACTION_KIND_EMPTY = 0
ACTION_KIND_ITEM = 1
ACTION_KIND_SPELL = 2
ACTION_KIND_OTHER = 3

ACTION_KIND_NAMES: dict[int, str] = {
    ACTION_KIND_EMPTY: 'empty',
    ACTION_KIND_ITEM: 'item',
    ACTION_KIND_SPELL: 'spell',
    ACTION_KIND_OTHER: 'other',
}

_KIND_STR_TO_INT: dict[str, int] = {
    'empty': ACTION_KIND_EMPTY,
    'none': ACTION_KIND_EMPTY,
    '': ACTION_KIND_EMPTY,
    'item': ACTION_KIND_ITEM,
    'spell': ACTION_KIND_SPELL,
    'other': ACTION_KIND_OTHER,
    'macro': ACTION_KIND_OTHER,
    'companion': ACTION_KIND_OTHER,
    'equipmentset': ACTION_KIND_OTHER,
}

# Slots currently cycled by WowProbeLive.lua Protocol v22 (`PROBE_SLOTS`).
V22_PROBE_SLOTS: tuple[int, ...] = (2, 5, 6, 9, 10, 62, 67, 68)
V22_PROBE_SLOTS_SET: frozenset[int] = frozenset(V22_PROBE_SLOTS)

# WotLK 3.3.5a Mage rank tables (highest rank -> lowest rank).
# Conjure Mana Gem order strictly matches `mana_gem.GEMS` and `gem_known_mask` bits 0..5.
CONJURE_MANA_GEM_RANKS: tuple[tuple[int, int, str, str], ...] = (
    (42985, 33312, 'Conjure Mana Sapphire', 'Mana Sapphire'),
    (27101, 22044, 'Conjure Mana Emerald', 'Mana Emerald'),
    (10054, 8008, 'Conjure Mana Ruby', 'Mana Ruby'),
    (10053, 8007, 'Conjure Mana Citrine', 'Mana Citrine'),
    (3552, 5513, 'Conjure Mana Jade', 'Mana Jade'),
    (759, 5514, 'Conjure Mana Agate', 'Mana Agate'),
)
CONJURE_MANA_GEM_SPELL_IDS: tuple[int, ...] = tuple(s for s, _, _, _ in CONJURE_MANA_GEM_RANKS)
CONJURE_MANA_GEM_SPELL_SET: frozenset[int] = frozenset(CONJURE_MANA_GEM_SPELL_IDS)
MANA_GEM_ITEM_ORDER: tuple[int, ...] = tuple(i for _, i, _, _ in CONJURE_MANA_GEM_RANKS)

# Sanity assertion against `mana_gem.GEMS` bit-mask order.
assert tuple((s, i) for s, i, _, _ in CONJURE_MANA_GEM_RANKS) == MANA_GEM_RANKS_RAW

ICE_ARMOR_RANKS: tuple[tuple[int, str], ...] = (
    (43008, 'Ice Armor (Rank 6)'),
    (27124, 'Ice Armor (Rank 5)'),
    (10220, 'Ice Armor (Rank 4)'),
    (10219, 'Ice Armor (Rank 3)'),
    (7320, 'Ice Armor (Rank 2)'),
    (7302, 'Ice Armor (Rank 1)'),
)
ICE_ARMOR_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in ICE_ARMOR_RANKS)
ICE_ARMOR_SPELL_SET: frozenset[int] = frozenset(ICE_ARMOR_SPELL_IDS)

FROST_ARMOR_RANKS: tuple[tuple[int, str], ...] = (
    (7301, 'Frost Armor (Rank 3)'),
    (7300, 'Frost Armor (Rank 2)'),
    (168, 'Frost Armor (Rank 1)'),
)
FROST_ARMOR_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in FROST_ARMOR_RANKS)
FROST_ARMOR_SPELL_SET: frozenset[int] = frozenset(FROST_ARMOR_SPELL_IDS)

MAGE_ARMOR_RANKS: tuple[tuple[int, str], ...] = (
    (43024, 'Mage Armor (Rank 6)'),
    (43023, 'Mage Armor (Rank 5)'),
    (27125, 'Mage Armor (Rank 4)'),
    (22783, 'Mage Armor (Rank 3)'),
    (22782, 'Mage Armor (Rank 2)'),
    (6117, 'Mage Armor (Rank 1)'),
)
MAGE_ARMOR_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in MAGE_ARMOR_RANKS)
MAGE_ARMOR_SPELL_SET: frozenset[int] = frozenset(MAGE_ARMOR_SPELL_IDS)

ICE_BARRIER_RANKS: tuple[tuple[int, str], ...] = (
    (43039, 'Ice Barrier (Rank 8)'),
    (43038, 'Ice Barrier (Rank 7)'),
    (33405, 'Ice Barrier (Rank 6)'),
    (27134, 'Ice Barrier (Rank 5)'),
    (13033, 'Ice Barrier (Rank 4)'),
    (13032, 'Ice Barrier (Rank 3)'),
    (13031, 'Ice Barrier (Rank 2)'),
    (11426, 'Ice Barrier (Rank 1)'),
)
ICE_BARRIER_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in ICE_BARRIER_RANKS)
ICE_BARRIER_SPELL_SET: frozenset[int] = frozenset(ICE_BARRIER_SPELL_IDS)

COLD_SNAP_RANKS: tuple[tuple[int, str], ...] = (
    (11958, 'Cold Snap'),
)
COLD_SNAP_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in COLD_SNAP_RANKS)
COLD_SNAP_SPELL_SET: frozenset[int] = frozenset(COLD_SNAP_SPELL_IDS)

WATER_ELEMENTAL_RANKS: tuple[tuple[int, str], ...] = (
    (31687, 'Summon Water Elemental'),
)
WATER_ELEMENTAL_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in WATER_ELEMENTAL_RANKS)
WATER_ELEMENTAL_SPELL_SET: frozenset[int] = frozenset(WATER_ELEMENTAL_SPELL_IDS)

ICE_BLOCK_RANKS: tuple[tuple[int, str], ...] = (
    (45438, 'Ice Block'),
)
ICE_BLOCK_SPELL_IDS: tuple[int, ...] = tuple(s for s, _ in ICE_BLOCK_RANKS)
ICE_BLOCK_SPELL_SET: frozenset[int] = frozenset(ICE_BLOCK_SPELL_IDS)

# Dual-restore Mana refreshments (Strudel / Pie / Biscuit) accepted on both water and food slots.
DUAL_REFRESHMENT_ITEM_IDS: frozenset[int] = frozenset({43523, 43518, 34062})
ALL_WATER_ITEM_IDS: frozenset[int] = WATER_ITEM_IDS | DUAL_REFRESHMENT_ITEM_IDS
ALL_FOOD_ITEM_IDS: frozenset[int] = FOOD_ITEM_IDS | DUAL_REFRESHMENT_ITEM_IDS

# 15-bit `spell_bits` family IDs (matches parity_gate.SPELL_BITS_OBSERVABLE_IDS)
_SPELL_BITS_OBSERVABLE_IDS: frozenset[int] = frozenset({
    116, 120, 122, 133, 168, 2136, 1459, 6143,
    1953, 12472, 12051, 11426, 759, 11958, 6117, 2139,
})

# WotLK 3.3.5a Mage Spellbook tabs: 1=General, 2=Arcane, 3=Fire, 4=Frost
SPELLBOOK_TAB_ARCANE = 2
SPELLBOOK_TAB_FIRE = 3
SPELLBOOK_TAB_FROST = 4

# Canonical key-spec -> WoW action slot mapping (Bar 1: 1..12, Bar 2: 61..72, Bar 3: 49..60).
_KEY_TO_ACTION_SLOT: dict[str, int] = {
    '1': 1, '2': 2, '3': 3, '4': 4, '5': 5, '6': 6,
    '7': 7, '8': 8, '9': 9, '0': 10, '10': 10,
    '-': 11, 'minus': 11, '11': 11,
    '=': 12, 'plus': 12, '12': 12,
    'f1': 61, 'f2': 62, 'f3': 63, 'f4': 64, 'f5': 65, 'f6': 66,
    'f7': 67, 'f8': 68, 'f9': 69, 'f10': 70, 'f11': 71, 'f12': 72,
    'shift+1': 49, 'shift+2': 50, 'shift+3': 51, 'shift+4': 52,
    'shift+5': 53, 'shift+6': 54, 'shift+7': 55, 'shift+8': 56,
    'shift+9': 57, 'shift+0': 58, 'shift+-': 59, 'shift+=': 60,
}


def key_spec_to_action_slot(key_spec: str | int | None) -> int | None:
    """Resolve a human key spec from `action_bar_profile.json` to a WoW action slot (1..72)."""
    if key_spec is None or isinstance(key_spec, bool):
        return None
    if isinstance(key_spec, int):
        return key_spec if 1 <= key_spec <= 120 else None
    norm = str(key_spec).strip().lower().replace(' ', '')
    return _KEY_TO_ACTION_SLOT.get(norm)


@dataclass(frozen=True)
class SlotExpectation:
    """Declarative expectation for a critical HR-029 action bar slot."""
    slot: int
    key_label: str
    action_bar_field: str
    name: str
    label: str
    expected_kind: int
    min_level: int
    accepted_ids: tuple[int, ...]
    remediation_primitive: str
    target_frame: str
    spellbook_tab: int | None = None
    conjure_slot: int | None = None
    conjure_key_label: str | None = None


def _slot_frame_name(slot: int) -> str:
    return action_bar_slot_target(slot)[0]


KEY_SLOT_EXPECTATIONS: dict[int, SlotExpectation] = {
    67: SlotExpectation(
        slot=67,
        key_label='F7',
        action_bar_field='conjure_mana_gem_key',
        name='conjure_mana_gem',
        label='Conjure Mana Gem',
        expected_kind=ACTION_KIND_SPELL,
        min_level=28,
        accepted_ids=CONJURE_MANA_GEM_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(67),
        spellbook_tab=SPELLBOOK_TAB_ARCANE,
    ),
    6: SlotExpectation(
        slot=6,
        key_label='6',
        action_bar_field='mana_gem_key',
        name='mana_gem',
        label='Mana Gem',
        expected_kind=ACTION_KIND_ITEM,
        min_level=28,
        accepted_ids=MANA_GEM_ITEM_ORDER,
        remediation_primitive='bag_item_drag',
        target_frame=_slot_frame_name(6),
        spellbook_tab=None,
        conjure_slot=67,
        conjure_key_label='F7',
    ),
    62: SlotExpectation(
        slot=62,
        key_label='F2',
        action_bar_field='frost_armor_key',
        name='frost_or_ice_armor',
        label='Ice Armor / Frost Armor',
        expected_kind=ACTION_KIND_SPELL,
        min_level=1,
        accepted_ids=ICE_ARMOR_SPELL_IDS + FROST_ARMOR_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(62),
        spellbook_tab=SPELLBOOK_TAB_FROST,
    ),
    2: SlotExpectation(
        slot=2,
        key_label='2',
        action_bar_field='mage_armor_key',
        name='mage_armor',
        label='Mage Armor',
        expected_kind=ACTION_KIND_SPELL,
        min_level=34,
        accepted_ids=MAGE_ARMOR_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(2),
        spellbook_tab=SPELLBOOK_TAB_ARCANE,
    ),
    5: SlotExpectation(
        slot=5,
        key_label='5',
        action_bar_field='ice_barrier_key',
        name='ice_barrier',
        label='Ice Barrier',
        expected_kind=ACTION_KIND_SPELL,
        min_level=40,
        accepted_ids=ICE_BARRIER_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(5),
        spellbook_tab=SPELLBOOK_TAB_FROST,
    ),
    50: SlotExpectation(
        slot=50,
        key_label='Shift+2',
        action_bar_field='cold_snap_key',
        name='cold_snap',
        label='Cold Snap',
        expected_kind=ACTION_KIND_SPELL,
        min_level=39,
        accepted_ids=COLD_SNAP_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(50),
        spellbook_tab=SPELLBOOK_TAB_FROST,
    ),
    51: SlotExpectation(
        slot=51,
        key_label='Shift+3',
        action_bar_field='water_elemental_key',
        name='water_elemental',
        label='Summon Water Elemental',
        expected_kind=ACTION_KIND_SPELL,
        min_level=54,
        accepted_ids=WATER_ELEMENTAL_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(51),
        spellbook_tab=SPELLBOOK_TAB_FROST,
    ),
    52: SlotExpectation(
        slot=52,
        key_label='Shift+4',
        action_bar_field='ice_block_key',
        name='ice_block',
        label='Ice Block',
        expected_kind=ACTION_KIND_SPELL,
        min_level=30,
        accepted_ids=ICE_BLOCK_SPELL_IDS,
        remediation_primitive='spellbook_drag',
        target_frame=_slot_frame_name(52),
        spellbook_tab=SPELLBOOK_TAB_FROST,
    ),
    DEFAULT_WATER_SLOT: SlotExpectation(
        slot=DEFAULT_WATER_SLOT,
        key_label='9',
        action_bar_field='water_key',
        name='water',
        label='Conjured Water',
        expected_kind=ACTION_KIND_ITEM,
        min_level=4,
        accepted_ids=tuple(CONJURED_WATER_ITEM_IDS),
        remediation_primitive='bag_item_drag',
        target_frame=_slot_frame_name(DEFAULT_WATER_SLOT),
        spellbook_tab=None,
        conjure_slot=64,
        conjure_key_label='F4',
    ),
    DEFAULT_FOOD_SLOT: SlotExpectation(
        slot=DEFAULT_FOOD_SLOT,
        key_label='0',
        action_bar_field='food_key',
        name='food',
        label='Conjured Food',
        expected_kind=ACTION_KIND_ITEM,
        min_level=6,
        accepted_ids=tuple(CONJURED_FOOD_ITEM_IDS),
        remediation_primitive='bag_item_drag',
        target_frame=_slot_frame_name(DEFAULT_FOOD_SLOT),
        spellbook_tab=None,
        conjure_slot=65,
        conjure_key_label='F5',
    ),
}

# Deterministic audit & planning priority (conjure slot 67 before item slot 6).
_SLOT_AUDIT_ORDER: tuple[int, ...] = (67, 6, 62, 2, 5, 50, 51, 52, DEFAULT_WATER_SLOT, DEFAULT_FOOD_SLOT)


def load_action_bar_slot_expectations(
    profile_path: Path | str | None = None,
) -> dict[int, SlotExpectation]:
    """Load `KEY_SLOT_EXPECTATIONS` cross-checked against `action_bar_profile.json`."""
    path = Path(profile_path) if profile_path is not None else DEFAULT_ACTION_BAR_PROFILE_PATH
    if not path.is_file():
        return dict(KEY_SLOT_EXPECTATIONS)
    data = json.loads(path.read_text(encoding='utf-8'))
    keys = data.get('keys') if isinstance(data, dict) else None
    if not isinstance(keys, dict):
        return dict(KEY_SLOT_EXPECTATIONS)

    resolved: dict[int, SlotExpectation] = {}
    for default_slot, exp in KEY_SLOT_EXPECTATIONS.items():
        raw_key = keys.get(exp.action_bar_field)
        slot = key_spec_to_action_slot(raw_key) if raw_key is not None else default_slot
        if slot is None:
            slot = default_slot
        key_label = str(raw_key).strip() if raw_key is not None else exp.key_label
        frame_name = _slot_frame_name(slot)
        resolved[slot] = SlotExpectation(
            slot=slot,
            key_label=key_label,
            action_bar_field=exp.action_bar_field,
            name=exp.name,
            label=exp.label,
            expected_kind=exp.expected_kind,
            min_level=exp.min_level,
            accepted_ids=exp.accepted_ids,
            remediation_primitive=exp.remediation_primitive,
            target_frame=frame_name,
            spellbook_tab=exp.spellbook_tab,
            conjure_slot=exp.conjure_slot,
            conjure_key_label=exp.conjure_key_label,
        )
    return resolved


def normalize_slot_observation(raw: Any) -> tuple[int, int]:
    """Normalize a raw slot observation into `(kind_int, id_int)`."""
    if raw is None:
        return (ACTION_KIND_EMPTY, 0)
    if isinstance(raw, dict):
        raw_kind = raw.get('kind', raw.get('action_slot_probe_kind', 0))
        raw_id = raw.get('id', raw.get('action_slot_probe_id', 0))
    elif isinstance(raw, (tuple, list)) and len(raw) >= 2:
        raw_kind, raw_id = raw[0], raw[1]
    else:
        raise ValueError(f'Unsupported observed action slot entry: {raw!r}')

    if isinstance(raw_kind, str):
        kind = _KIND_STR_TO_INT.get(raw_kind.strip().lower(), ACTION_KIND_OTHER)
    elif isinstance(raw_kind, bool):
        kind = ACTION_KIND_EMPTY
    else:
        kind = int(raw_kind or 0)
    if kind not in ACTION_KIND_NAMES:
        kind = ACTION_KIND_OTHER

    try:
        aid = 0 if isinstance(raw_id, bool) or raw_id is None else max(0, int(raw_id))
    except (TypeError, ValueError):
        aid = 0

    if kind == ACTION_KIND_EMPTY:
        return (ACTION_KIND_EMPTY, 0)
    return (kind, aid)


def normalize_observed_action_slots(
    observed_slots: dict[Any, Any] | None,
) -> dict[int, tuple[int, int]]:
    """Normalize `{slot: (kind, id)}` into `{int(slot): (kind_int, id_int)}`."""
    if not isinstance(observed_slots, dict):
        return {}
    out: dict[int, tuple[int, int]] = {}
    for raw_slot, raw_val in observed_slots.items():
        if isinstance(raw_slot, bool):
            continue
        try:
            slot = int(raw_slot)
        except (TypeError, ValueError):
            continue
        if 1 <= slot <= 120:
            out[slot] = normalize_slot_observation(raw_val)
    return out


def extract_probe_slot_from_state(state: dict[str, Any] | None) -> dict[int, tuple[int, int]]:
    """Extract the single Protocol v22 `action_slot_probe` observation from `state`, if present."""
    if not isinstance(state, dict):
        return {}
    if state.get('consumable_sync_telemetry') is False:
        return {}
    raw_slot = state.get('action_slot_probe_slot')
    if raw_slot is None or isinstance(raw_slot, bool):
        return {}
    try:
        slot = int(raw_slot)
    except (TypeError, ValueError):
        return {}
    if not (1 <= slot <= 120):
        return {}
    kind, aid = normalize_slot_observation((
        state.get('action_slot_probe_kind', 0),
        state.get('action_slot_probe_id', 0),
    ))
    return {slot: (kind, aid)}


def _parse_int_safe(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_known_spells(state: dict[str, Any]) -> tuple[set[int], bool, bool]:
    """Return `(known_set, spell_telemetry_available, full_spellbook_available)`."""
    raw_known = state.get('known_spells')
    known_set: set[int] = set()
    if isinstance(raw_known, (list, tuple, set, frozenset)):
        for sid in raw_known:
            if not isinstance(sid, bool):
                try:
                    known_set.add(int(sid))
                except (TypeError, ValueError):
                    pass

    spell_bits_raw = state.get('spell_bits')
    has_spell_bits_field = (
        'spell_bits' in state
        and spell_bits_raw is not None
        and not isinstance(spell_bits_raw, bool)
    )
    spell_bits_nonzero = _parse_int_safe(spell_bits_raw, 0) > 0 if has_spell_bits_field else False
    spell_telemetry_available = bool(known_set) or spell_bits_nonzero
    full_spellbook_available = bool(
        spell_telemetry_available
        and (
            state.get('known_spells_complete') is True
            or (not has_spell_bits_field and bool(known_set))
            or bool(known_set - _SPELL_BITS_OBSERVABLE_IDS)
        )
    )
    return known_set, spell_telemetry_available, full_spellbook_available


def _action_bar_key_enabled(action_bar: Any, field_name: str) -> bool | None:
    """Return True/False if `action_bar` defines `field_name`, or None if `action_bar` is None."""
    if action_bar is None:
        return None
    if isinstance(action_bar, dict):
        if field_name not in action_bar:
            return None
        val = action_bar[field_name]
    else:
        if not hasattr(action_bar, field_name):
            return None
        val = getattr(action_bar, field_name)
    if val is None:
        return False
    if isinstance(val, str) and val.strip().lower() in ('', 'none', 'off', 'disabled'):
        return False
    return True


def _resolve_highest_mana_gem(
    known_set: set[int],
    gem_known_mask: int,
    gem_stock_mask: int,
) -> tuple[tuple[int, int, str, str] | None, tuple[int, int, str, str] | None]:
    """Return `(highest_known_gem, held_gem)` entries from `CONJURE_MANA_GEM_RANKS`."""
    highest_known = None
    held = None
    for idx, entry in enumerate(CONJURE_MANA_GEM_RANKS):
        spell_id = entry[0]
        if highest_known is None and (
            (gem_known_mask & (1 << idx)) != 0 or spell_id in known_set
        ):
            highest_known = entry
        if held is None and (gem_stock_mask & (1 << idx)) != 0:
            held = entry
    return highest_known, held


def _resolve_highest_consumable(
    known_set: set[int],
    rank_idx: int,
    ranks_desc: tuple[tuple[int, int, str], ...],
    ranks_asc: tuple[tuple[int, int], ...],
) -> tuple[int, int, str] | None:
    """Return highest learned `(spell_id, item_id, label)` combining v22 rank idx and `known_spells`."""
    best_asc_idx = 0
    if 1 <= rank_idx <= len(ranks_asc):
        best_asc_idx = rank_idx
    total = len(ranks_desc)
    for desc_pos, (spell_id, _item_id, _label) in enumerate(ranks_desc):
        if spell_id in known_set:
            asc_idx = total - desc_pos
            if asc_idx > best_asc_idx:
                best_asc_idx = asc_idx
            break
    if best_asc_idx <= 0:
        return None
    desc_idx = total - best_asc_idx
    return ranks_desc[desc_idx]


def _make_mismatch(
    exp: SlotExpectation,
    *,
    code: str,
    issue: str,
    obs_kind: int,
    obs_id: int,
    expected_id: int,
    expected_name: str,
    message: str,
    safe_auto_apply: bool,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        'code': code,
        'severity': 'warning',
        'slot': exp.slot,
        'key': exp.key_label,
        'name': exp.name,
        'action_bar_field': exp.action_bar_field,
        'issue': issue,
        'observed_kind': obs_kind,
        'observed_kind_name': ACTION_KIND_NAMES.get(obs_kind, 'other'),
        'observed_id': obs_id,
        'expected_kind': exp.expected_kind,
        'expected_kind_name': ACTION_KIND_NAMES.get(exp.expected_kind, 'other'),
        'expected_id': expected_id,
        'expected_name': expected_name,
        'accepted_ids': exp.accepted_ids,
        'remediation_primitive': exp.remediation_primitive,
        'target_frame': exp.target_frame,
        'spellbook_tab': exp.spellbook_tab,
        'conjure_slot': exp.conjure_slot,
        'conjure_key_label': exp.conjure_key_label,
        'safe_auto_apply': safe_auto_apply,
        'message': message,
    }
    if extra:
        item.update(extra)
    return item


def audit_observed_action_slots(
    state: dict[str, Any] | None,
    observed_slots: dict[Any, Any] | None,
    action_bar: Any = None,
    *,
    expectations: dict[int, SlotExpectation] | None = None,
    include_state_probe_slot: bool = True,
) -> dict[str, Any]:
    """Audit observed action bar slots against live character level, known spells, and HR-029 baseline.

    Parameters
    ----------
    state:
        Live telemetry state dict (may contain `level`, `known_spells`, `spell_bits`,
        `gem_known_mask`, `gem_stock_mask`, `highest_water_rank_idx`,
        `highest_food_rank_idx`, `highest_water_count`, `highest_food_count`,
        and optional single-slot `action_slot_probe_*`).
    observed_slots:
        Mapping `{slot_int: (kind, id)}` from Protocol v22 carousel sampling or tests.
    action_bar:
        Optional `ActionBarConfig` (or dict) used for eligibility context.
    expectations:
        Optional override of `KEY_SLOT_EXPECTATIONS`.
    include_state_probe_slot:
        When True, merges any single-slot `action_slot_probe_slot` from `state`
        when that slot is not already in `observed_slots`.

    Returns
    -------
    Structured dict `{ok, level, checked_slots, ok_slots, skipped_slots,
    unobserved_slots, slot_results, mismatches, plan}`.
    """
    st = state if isinstance(state, dict) else {}
    exps = expectations if expectations is not None else KEY_SLOT_EXPECTATIONS

    norm_obs: dict[int, tuple[int, int]] = {}
    if include_state_probe_slot:
        norm_obs.update(extract_probe_slot_from_state(st))
    norm_obs.update(normalize_observed_action_slots(observed_slots))

    level = max(0, _parse_int_safe(st.get('level'), 0))
    known_set, spell_telemetry_available, full_spellbook_available = _parse_known_spells(st)
    has_gem_mask_field = 'gem_known_mask' in st and st.get('gem_known_mask') is not None
    gem_known_mask = max(0, _parse_int_safe(st.get('gem_known_mask'), 0))
    gem_stock_mask = max(0, _parse_int_safe(st.get('gem_stock_mask'), 0))
    v22_telemetry = bool(st.get('consumable_sync_telemetry'))
    water_rank_idx = max(0, _parse_int_safe(st.get('highest_water_rank_idx'), 0))
    food_rank_idx = max(0, _parse_int_safe(st.get('highest_food_rank_idx'), 0))

    highest_gem, held_gem = _resolve_highest_mana_gem(known_set, gem_known_mask, gem_stock_mask)
    gem_known_explicitly_false = (
        highest_gem is None
        and (
            (has_gem_mask_field and gem_known_mask == 0)
            or v22_telemetry
            or spell_telemetry_available
        )
    )

    highest_water = _resolve_highest_consumable(
        known_set, water_rank_idx, CONJURED_WATER_RANKS, WATER_RANKS_ASC,
    )
    highest_food = _resolve_highest_consumable(
        known_set, food_rank_idx, CONJURED_FOOD_RANKS, FOOD_RANKS_ASC,
    )

    # Order slots deterministically: priority list first, then any custom expectation slots.
    ordered_slots = [s for s in _SLOT_AUDIT_ORDER if s in exps]
    for s in sorted(exps.keys()):
        if s not in ordered_slots:
            ordered_slots.append(s)

    mismatches: list[dict[str, Any]] = []
    slot_results: dict[int, dict[str, Any]] = {}
    checked_slots: list[int] = []
    ok_slots: list[int] = []
    skipped_slots: list[int] = []
    unobserved_slots: list[int] = []

    for slot in ordered_slots:
        exp = exps[slot]
        if slot not in norm_obs:
            unobserved_slots.append(slot)
            slot_results[slot] = {
                'slot': slot,
                'key': exp.key_label,
                'name': exp.name,
                'status': 'unobserved',
            }
            continue

        obs_kind, obs_id = norm_obs[slot]
        obs_kind_name = ACTION_KIND_NAMES.get(obs_kind, 'other')
        mismatch: dict[str, Any] | None = None
        skip_reason: str | None = None

        # --- Slot 67 (F7): Conjure Mana Gem ---
        if exp.name == 'conjure_mana_gem':
            if highest_gem is None:
                if gem_known_explicitly_false or level < exp.min_level:
                    skip_reason = 'mana_gem_not_learned'
                else:
                    # Fallback when no spell/gem telemetry at Lv28+: expect Agate (759)
                    expected_spell_id, expected_spell_name = 759, 'Conjure Mana Agate'
            else:
                expected_spell_id, expected_spell_name = highest_gem[0], highest_gem[2]

            if skip_reason is None:
                checked_slots.append(slot)
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot67_missing_conjure_mana_gem',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty; expected '
                            f'{expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_SPELL or obs_id not in CONJURE_MANA_GEM_SPELL_SET:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot67_wrong_action_for_conjure_mana_gem',
                        issue='wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=False,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id}; '
                            f'expected {expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif highest_gem is not None and obs_id != expected_spell_id:
                    # Only flag outdated when the observed rank is strictly lower than highest_gem
                    obs_pos = CONJURE_MANA_GEM_SPELL_IDS.index(obs_id)
                    exp_pos = CONJURE_MANA_GEM_SPELL_IDS.index(expected_spell_id)
                    if obs_pos > exp_pos:
                        mismatch = _make_mismatch(
                            exp,
                            code='slot67_outdated_conjure_mana_gem',
                            issue='outdated_rank',
                            obs_kind=obs_kind,
                            obs_id=obs_id,
                            expected_id=expected_spell_id,
                            expected_name=expected_spell_name,
                            safe_auto_apply=True,
                            message=(
                                f'Slot {slot} ({exp.key_label}) holds outdated Conjure Mana Gem '
                                f'spell {obs_id}; upgrade to {expected_spell_name} ({expected_spell_id})'
                            ),
                        )

        # --- Slot 6 (6): Use Mana Gem (item) ---
        elif exp.name == 'mana_gem':
            if highest_gem is None:
                if gem_known_explicitly_false or level < exp.min_level:
                    skip_reason = 'mana_gem_not_learned'
                else:
                    expected_item_id, expected_item_name = 5514, 'Mana Agate'
            else:
                # Honor AzerothCore one-gem-at-a-time rule: if an older gem is currently
                # held in bags, keep it usable until consumed.
                if held_gem is not None and held_gem[1] != highest_gem[1]:
                    expected_item_id, expected_item_name = held_gem[1], held_gem[3]
                else:
                    expected_item_id, expected_item_name = highest_gem[1], highest_gem[3]

            if skip_reason is None:
                checked_slots.append(slot)
                gem_in_stock = bool(
                    st.get('has_mana_gem')
                    or (gem_stock_mask != 0)
                )
                extra_stock = {'needs_conjure': not gem_in_stock}
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot6_missing_mana_gem',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=True,
                        extra=extra_stock,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty; expected Mana Gem item '
                            f'{expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif obs_kind == ACTION_KIND_SPELL:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot6_wrong_spell_instead_of_mana_gem',
                        issue='wrong_spell',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=False,
                        extra=extra_stock,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds spell:{obs_id} instead of '
                            f'Mana Gem item {expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_ITEM or obs_id not in MANA_GEM_ITEM_IDS:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot6_wrong_action_for_mana_gem',
                        issue='wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=False,
                        extra=extra_stock,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id}; '
                            f'expected Mana Gem item {expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif highest_gem is not None and obs_id != expected_item_id:
                    obs_pos = MANA_GEM_ITEM_ORDER.index(obs_id)
                    exp_pos = MANA_GEM_ITEM_ORDER.index(expected_item_id)
                    if obs_pos > exp_pos:
                        mismatch = _make_mismatch(
                            exp,
                            code='slot6_outdated_mana_gem',
                            issue='outdated_rank',
                            obs_kind=obs_kind,
                            obs_id=obs_id,
                            expected_id=expected_item_id,
                            expected_name=expected_item_name,
                            safe_auto_apply=True,
                            extra=extra_stock,
                            message=(
                                f'Slot {slot} ({exp.key_label}) holds outdated Mana Gem item '
                                f'{obs_id}; upgrade to {expected_item_name} ({expected_item_id})'
                            ),
                        )

        # --- Slot 62 (F2): Ice Armor (Lv30+) / Frost Armor (Lv1-29) ---
        elif exp.name == 'frost_or_ice_armor':
            known_ice = next(
                ((sid, lbl) for sid, lbl in ICE_ARMOR_RANKS if sid in known_set),
                None,
            )
            known_frost = next(
                ((sid, lbl) for sid, lbl in FROST_ARMOR_RANKS if sid in known_set),
                None,
            )
            # In Protocol v22 15-bit `spell_bits`, Ice Armor (7302) folds into family ID 168.
            # So at Lv30+, prefer Ice Armor unless a full spellbook proves Ice Armor is unlearned.
            ice_armor_expected = (
                known_ice is not None
                or (
                    level >= 30
                    and not (full_spellbook_available and known_ice is None)
                )
            )
            if known_ice is not None:
                expected_spell_id, expected_spell_name = known_ice
            elif ice_armor_expected:
                expected_spell_id, expected_spell_name = 7302, 'Ice Armor (Rank 1)'
            elif known_frost is not None:
                expected_spell_id, expected_spell_name = known_frost
            else:
                expected_spell_id, expected_spell_name = 168, 'Frost Armor (Rank 1)'

            checked_slots.append(slot)
            if obs_kind == ACTION_KIND_EMPTY:
                mismatch = _make_mismatch(
                    exp,
                    code='slot62_missing_frost_or_ice_armor',
                    issue='empty_slot',
                    obs_kind=obs_kind,
                    obs_id=obs_id,
                    expected_id=expected_spell_id,
                    expected_name=expected_spell_name,
                    safe_auto_apply=True,
                    message=(
                        f'Slot {slot} ({exp.key_label}) is empty; expected '
                        f'{expected_spell_name} ({expected_spell_id})'
                    ),
                )
            elif obs_kind != ACTION_KIND_SPELL or (
                obs_id not in ICE_ARMOR_SPELL_SET and obs_id not in FROST_ARMOR_SPELL_SET
            ):
                mismatch = _make_mismatch(
                    exp,
                    code='slot62_wrong_action_for_frost_or_ice_armor',
                    issue='wrong_action',
                    obs_kind=obs_kind,
                    obs_id=obs_id,
                    expected_id=expected_spell_id,
                    expected_name=expected_spell_name,
                    safe_auto_apply=False,
                    message=(
                        f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id}; '
                        f'expected {expected_spell_name} ({expected_spell_id})'
                    ),
                )
            elif obs_id in FROST_ARMOR_SPELL_SET and ice_armor_expected:
                mismatch = _make_mismatch(
                    exp,
                    code='slot62_outdated_frost_armor_when_ice_armor_known',
                    issue='outdated_rank',
                    obs_kind=obs_kind,
                    obs_id=obs_id,
                    expected_id=expected_spell_id,
                    expected_name=expected_spell_name,
                    safe_auto_apply=True,
                    extra={'inferred_from_level': known_ice is None},
                    message=(
                        f'Slot {slot} ({exp.key_label}) still holds old Frost Armor ({obs_id}) '
                        f'at Lv{level}; upgrade to {expected_spell_name} ({expected_spell_id})'
                    ),
                )
            elif known_ice is not None and obs_id in ICE_ARMOR_SPELL_SET:
                obs_pos = ICE_ARMOR_SPELL_IDS.index(obs_id)
                exp_pos = ICE_ARMOR_SPELL_IDS.index(expected_spell_id)
                if obs_pos > exp_pos:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot62_outdated_ice_armor_rank',
                        issue='outdated_rank',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds lower Ice Armor rank ({obs_id}); '
                            f'upgrade to {expected_spell_name} ({expected_spell_id})'
                        ),
                    )
            elif known_frost is not None and not ice_armor_expected and obs_id in FROST_ARMOR_SPELL_SET:
                obs_pos = FROST_ARMOR_SPELL_IDS.index(obs_id)
                exp_pos = FROST_ARMOR_SPELL_IDS.index(expected_spell_id)
                if obs_pos > exp_pos:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot62_outdated_frost_armor_rank',
                        issue='outdated_rank',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds lower Frost Armor rank ({obs_id}); '
                            f'upgrade to {expected_spell_name} ({expected_spell_id})'
                        ),
                    )

        # --- Slot 2 (2): Mage Armor (Lv34+, spell 6117+) ---
        elif exp.name == 'mage_armor':
            known_ma = next(
                ((sid, lbl) for sid, lbl in MAGE_ARMOR_RANKS if sid in known_set),
                None,
            )
            bar_ma_enabled = _action_bar_key_enabled(action_bar, 'mage_armor_key')
            # Note: 6117 is in v22 15-bit `spell_bits`, so if spell_telemetry_available
            # and 6117 is NOT in known_set, Mage Armor is genuinely not learned yet.
            ma_applicable = (
                known_ma is not None
                or (
                    level >= exp.min_level
                    and not spell_telemetry_available
                    and (bar_ma_enabled is not False)
                )
            )
            if not ma_applicable:
                skip_reason = 'mage_armor_not_learned'
            else:
                expected_spell_id, expected_spell_name = (
                    known_ma if known_ma is not None else (6117, 'Mage Armor (Rank 1)')
                )
                checked_slots.append(slot)
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot2_missing_mage_armor',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty; expected '
                            f'{expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_SPELL or obs_id not in MAGE_ARMOR_SPELL_SET:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot2_missing_mage_armor',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=False,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id} '
                            f'instead of {expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif known_ma is not None and obs_id != expected_spell_id:
                    obs_pos = MAGE_ARMOR_SPELL_IDS.index(obs_id)
                    exp_pos = MAGE_ARMOR_SPELL_IDS.index(expected_spell_id)
                    if obs_pos > exp_pos:
                        mismatch = _make_mismatch(
                            exp,
                            code='slot2_outdated_mage_armor_rank',
                            issue='outdated_rank',
                            obs_kind=obs_kind,
                            obs_id=obs_id,
                            expected_id=expected_spell_id,
                            expected_name=expected_spell_name,
                            safe_auto_apply=True,
                            message=(
                                f'Slot {slot} ({exp.key_label}) holds lower Mage Armor rank ({obs_id}); '
                                f'upgrade to {expected_spell_name} ({expected_spell_id})'
                            ),
                        )

        # --- Slot 5 (5): Ice Barrier (Lv40+, spell 11426+) ---
        elif exp.name == 'ice_barrier':
            known_ib = next(
                ((sid, lbl) for sid, lbl in ICE_BARRIER_RANKS if sid in known_set),
                None,
            )
            bar_ib_enabled = _action_bar_key_enabled(action_bar, 'ice_barrier_key')
            ib_applicable = (
                known_ib is not None
                or (
                    level >= exp.min_level
                    and (not spell_telemetry_available or bar_ib_enabled is True)
                )
            )
            if not ib_applicable:
                skip_reason = 'ice_barrier_not_learned_or_below_lv40'
            else:
                expected_spell_id, expected_spell_name = (
                    known_ib if known_ib is not None else (11426, 'Ice Barrier (Rank 1)')
                )
                checked_slots.append(slot)
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot5_missing_ice_barrier_lv40',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty at Lv{level}; expected '
                            f'{expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_SPELL or obs_id not in ICE_BARRIER_SPELL_SET:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot5_missing_ice_barrier_lv40',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=False,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id} at '
                            f'Lv{level} instead of {expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif known_ib is not None and obs_id != expected_spell_id:
                    obs_pos = ICE_BARRIER_SPELL_IDS.index(obs_id)
                    exp_pos = ICE_BARRIER_SPELL_IDS.index(expected_spell_id)
                    if obs_pos > exp_pos:
                        mismatch = _make_mismatch(
                            exp,
                            code='slot5_outdated_ice_barrier_rank',
                            issue='outdated_rank',
                            obs_kind=obs_kind,
                            obs_id=obs_id,
                            expected_id=expected_spell_id,
                            expected_name=expected_spell_name,
                            safe_auto_apply=True,
                            message=(
                                f'Slot {slot} ({exp.key_label}) holds lower Ice Barrier rank ({obs_id}); '
                                f'upgrade to {expected_spell_name} ({expected_spell_id})'
                            ),
                        )

        # --- Slot 50 (Shift+2): Cold Snap (Lv39+, spell 11958) ---
        elif exp.name == 'cold_snap':
            known_cs = next(
                ((sid, lbl) for sid, lbl in COLD_SNAP_RANKS if sid in known_set),
                None,
            )
            bar_cs_enabled = _action_bar_key_enabled(action_bar, 'cold_snap_key')
            cs_applicable = (
                known_cs is not None
                or (
                    level >= exp.min_level
                    and not spell_telemetry_available
                    and bar_cs_enabled is True
                )
            )
            if not cs_applicable:
                skip_reason = 'cold_snap_not_learned_or_below_lv39'
            else:
                expected_spell_id, expected_spell_name = (
                    known_cs if known_cs is not None else (11958, 'Cold Snap')
                )
                checked_slots.append(slot)
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot50_missing_cold_snap_lv39',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty at Lv{level}; expected '
                            f'{expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_SPELL or obs_id not in COLD_SNAP_SPELL_SET:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot50_missing_cold_snap_lv39',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=False,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id} at '
                            f'Lv{level} instead of {expected_spell_name} ({expected_spell_id})'
                        ),
                    )

        # --- Slot 51 (Shift+3): Summon Water Elemental (Lv54+, spell 31687, gated by known_spells) ---
        elif exp.name == 'water_elemental':
            known_we = next(
                ((sid, lbl) for sid, lbl in WATER_ELEMENTAL_RANKS if sid in known_set),
                None,
            )
            bar_we_enabled = _action_bar_key_enabled(action_bar, 'water_elemental_key')
            we_applicable = (
                known_we is not None
                or (
                    level >= exp.min_level
                    and not spell_telemetry_available
                    and bar_we_enabled is True
                )
            )
            if not we_applicable:
                skip_reason = 'water_elemental_not_learned'
            else:
                expected_spell_id, expected_spell_name = (
                    known_we if known_we is not None else (31687, 'Summon Water Elemental')
                )
                checked_slots.append(slot)
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot51_missing_water_elemental',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty at Lv{level}; expected '
                            f'{expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_SPELL or obs_id not in WATER_ELEMENTAL_SPELL_SET:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot51_missing_water_elemental',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=False,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id} at '
                            f'Lv{level} instead of {expected_spell_name} ({expected_spell_id})'
                        ),
                    )

        # --- Slot 52 (Shift+4): Ice Block (Lv30+, spell 45438, gated by known_spells) ---
        elif exp.name == 'ice_block':
            known_iblk = next(
                ((sid, lbl) for sid, lbl in ICE_BLOCK_RANKS if sid in known_set),
                None,
            )
            bar_iblk_enabled = _action_bar_key_enabled(action_bar, 'ice_block_key')
            iblk_applicable = (
                known_iblk is not None
                or (
                    level >= exp.min_level
                    and not spell_telemetry_available
                    and bar_iblk_enabled is True
                )
            )
            if not iblk_applicable:
                skip_reason = 'ice_block_not_learned'
            else:
                expected_spell_id, expected_spell_name = (
                    known_iblk if known_iblk is not None else (45438, 'Ice Block')
                )
                checked_slots.append(slot)
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot52_missing_ice_block_lv30',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=True,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty at Lv{level}; expected '
                            f'{expected_spell_name} ({expected_spell_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_SPELL or obs_id not in ICE_BLOCK_SPELL_SET:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot52_missing_ice_block_lv30',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_spell_id,
                        expected_name=expected_spell_name,
                        safe_auto_apply=False,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id} at '
                            f'Lv{level} instead of {expected_spell_name} ({expected_spell_id})'
                        ),
                    )

        # --- Slot 9 (9): Highest Conjured Water ---
        elif exp.name == 'water':
            if highest_water is None:
                if v22_telemetry or spell_telemetry_available or level < exp.min_level:
                    skip_reason = 'conjure_water_not_learned'
                else:
                    expected_spell_id, expected_item_id, expected_item_name = 5504, 5350, 'Conjured Water'
            else:
                expected_spell_id, expected_item_id, expected_item_name = highest_water

            if skip_reason is None:
                checked_slots.append(slot)
                stock_cnt = _parse_int_safe(st.get('highest_water_count'), -1)
                needs_conjure = (stock_cnt == 0) if stock_cnt >= 0 else (st.get('has_water') is False)
                extra_w = {
                    'expected_conjure_spell_id': expected_spell_id,
                    'needs_conjure': needs_conjure,
                }
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot9_missing_water',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=True,
                        extra=extra_w,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty; expected '
                            f'{expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_ITEM or obs_id not in ALL_WATER_ITEM_IDS:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot9_wrong_action_for_water',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=False,
                        extra=extra_w,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id}; '
                            f'expected {expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif highest_water is not None and obs_id not in DUAL_REFRESHMENT_ITEM_IDS and obs_id != expected_item_id:
                    water_order = tuple(i for _, i, _ in CONJURED_WATER_RANKS)
                    if obs_id in water_order and expected_item_id in water_order:
                        if water_order.index(obs_id) > water_order.index(expected_item_id):
                            mismatch = _make_mismatch(
                                exp,
                                code='slot9_outdated_water',
                                issue='outdated_rank',
                                obs_kind=obs_kind,
                                obs_id=obs_id,
                                expected_id=expected_item_id,
                                expected_name=expected_item_name,
                                safe_auto_apply=True,
                                extra=extra_w,
                                message=(
                                    f'Slot {slot} ({exp.key_label}) holds outdated water item {obs_id}; '
                                    f'upgrade to {expected_item_name} ({expected_item_id})'
                                ),
                            )

        # --- Slot 10 (0): Highest Conjured Food ---
        elif exp.name == 'food':
            if highest_food is None:
                if v22_telemetry or spell_telemetry_available or level < exp.min_level:
                    skip_reason = 'conjure_food_not_learned'
                else:
                    expected_spell_id, expected_item_id, expected_item_name = 587, 5349, 'Conjured Muffin'
            else:
                expected_spell_id, expected_item_id, expected_item_name = highest_food

            if skip_reason is None:
                checked_slots.append(slot)
                stock_cnt = _parse_int_safe(st.get('highest_food_count'), -1)
                needs_conjure = (stock_cnt == 0) if stock_cnt >= 0 else (st.get('has_food') is False)
                extra_f = {
                    'expected_conjure_spell_id': expected_spell_id,
                    'needs_conjure': needs_conjure,
                }
                if obs_kind == ACTION_KIND_EMPTY:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot10_missing_food',
                        issue='empty_slot',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=True,
                        extra=extra_f,
                        message=(
                            f'Slot {slot} ({exp.key_label}) is empty; expected '
                            f'{expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif obs_kind != ACTION_KIND_ITEM or obs_id not in ALL_FOOD_ITEM_IDS:
                    mismatch = _make_mismatch(
                        exp,
                        code='slot10_wrong_action_for_food',
                        issue='wrong_spell' if obs_kind == ACTION_KIND_SPELL else 'wrong_action',
                        obs_kind=obs_kind,
                        obs_id=obs_id,
                        expected_id=expected_item_id,
                        expected_name=expected_item_name,
                        safe_auto_apply=False,
                        extra=extra_f,
                        message=(
                            f'Slot {slot} ({exp.key_label}) holds {obs_kind_name}:{obs_id}; '
                            f'expected {expected_item_name} ({expected_item_id})'
                        ),
                    )
                elif highest_food is not None and obs_id not in DUAL_REFRESHMENT_ITEM_IDS and obs_id != expected_item_id:
                    food_order = tuple(i for _, i, _ in CONJURED_FOOD_RANKS)
                    if obs_id in food_order and expected_item_id in food_order:
                        if food_order.index(obs_id) > food_order.index(expected_item_id):
                            mismatch = _make_mismatch(
                                exp,
                                code='slot10_outdated_food',
                                issue='outdated_rank',
                                obs_kind=obs_kind,
                                obs_id=obs_id,
                                expected_id=expected_item_id,
                                expected_name=expected_item_name,
                                safe_auto_apply=True,
                                extra=extra_f,
                                message=(
                                    f'Slot {slot} ({exp.key_label}) holds outdated food item {obs_id}; '
                                    f'upgrade to {expected_item_name} ({expected_item_id})'
                                ),
                            )

        if skip_reason is not None:
            skipped_slots.append(slot)
            slot_results[slot] = {
                'slot': slot,
                'key': exp.key_label,
                'name': exp.name,
                'status': 'skipped',
                'reason': skip_reason,
                'observed': (obs_kind, obs_id),
            }
        elif mismatch is not None:
            mismatches.append(mismatch)
            slot_results[slot] = {
                'slot': slot,
                'key': exp.key_label,
                'name': exp.name,
                'status': 'mismatch',
                'code': mismatch['code'],
                'observed': (obs_kind, obs_id),
                'expected': (mismatch['expected_kind'], mismatch['expected_id']),
            }
        else:
            ok_slots.append(slot)
            entry_ok: dict[str, Any] = {
                'slot': slot,
                'key': exp.key_label,
                'name': exp.name,
                'status': 'ok',
                'observed': (obs_kind, obs_id),
            }
            if (
                exp.name == 'mana_gem'
                and held_gem is not None
                and highest_gem is not None
                and held_gem[1] != highest_gem[1]
            ):
                entry_ok['upgrade_pending'] = True
                entry_ok['highest_expected_id'] = highest_gem[1]
                entry_ok['highest_expected_name'] = highest_gem[3]
                entry_ok['upgrade_note'] = 'old_gem_preserved_per_hr009_until_consumed'
            slot_results[slot] = entry_ok

    plan = plan_action_bar_alignment(mismatches, state=st)
    return {
        'ok': len(mismatches) == 0,
        'level': level,
        'checked_slots': tuple(checked_slots),
        'ok_slots': tuple(ok_slots),
        'skipped_slots': tuple(skipped_slots),
        'unobserved_slots': tuple(unobserved_slots),
        'slot_results': slot_results,
        'mismatches': mismatches,
        'plan': plan,
    }


# Combat-critical action bar slots that `sync-action-bar` must NEVER overwrite,
# even when `allow_overwrite_non_empty=True` (matches `action_bar_profile.json`).
PROTECTED_COMBAT_SLOTS: frozenset[int] = frozenset((
    1,   # Fireball
    3,   # Frostbolt
    4,   # Icy Veins
    7,   # Frost Nova
    8,   # Fire Blast
    11,  # Blink ('-')
    12,  # Cone of Cold ('=')
    49,  # Wand Shoot ('Shift+1')
    61,  # Evocation ('F1')
    63,  # Arcane Intellect ('F3')
    66,  # Mana Shield ('F6')
    69,  # Counterspell ('F9')
))

# Combat-critical spells that must NEVER be overwritten if unexpectedly found in a slot,
# even when `allow_overwrite_non_empty=True`.
PROTECTED_COMBAT_SPELL_IDS: frozenset[int] = frozenset((
    # Frostbolt (all ranks)
    116, 205, 837, 7322, 8406, 8407, 8408, 10179, 10180, 10181, 25304, 27071, 27072, 38697, 42841, 42842,
    # Fireball (all ranks)
    133, 143, 145, 3140, 8400, 8401, 8402, 10148, 10149, 10150, 10151, 25306, 27070, 38692, 42832, 42833,
    # Frost Nova (all ranks)
    122, 865, 6131, 10230, 27088, 42917,
    # Fire Blast (all ranks)
    2136, 2137, 2138, 8412, 8413, 10197, 10199, 27078, 27079, 42872, 42873,
    # Cone of Cold (all ranks)
    120, 8492, 10159, 10160, 10161, 27087, 42930, 42931,
    # Mana Shield (all ranks)
    1463, 8494, 8495, 10191, 10192, 10193, 27131, 43020,
    # Blink, Icy Veins, Evocation, Counterspell, Ice Block, Cold Snap, Summon Water Elemental, Shoot, Attack
    1953, 12472, 12051, 2139, 45438, 11958, 31687, 5019, 6603,
))

# Known benign Mage utility / conjuration / armor spells safe to replace ONLY when
# the caller explicitly sets `allow_overwrite_non_empty=True` (e.g. Asf's slot 6
# holding Conjure Water 6127, or slot 2 holding Arcane Explosion 1449).
SAFE_OVERWRITABLE_SPELL_IDS: frozenset[int] = frozenset((
    # Conjure Water (all ranks) & Conjure Food (all ranks) & Conjure Refreshment
    *(s for s, _, _ in CONJURED_WATER_RANKS),
    *(s for s, _, _ in CONJURED_FOOD_RANKS),
    42955, 42956,
    # Conjure Mana Gem (all ranks)
    *CONJURE_MANA_GEM_SPELL_IDS,
    # Armor / Barrier / Arcane Explosion / Intellect / Utility
    *FROST_ARMOR_SPELL_IDS,
    *ICE_ARMOR_SPELL_IDS,
    *MAGE_ARMOR_SPELL_IDS,
    *ICE_BARRIER_SPELL_IDS,
    1449, 8437, 8438, 8439, 10201, 10202, 27080, 27082, 42920, 42921,  # Arcane Explosion
    1459, 1460, 1461, 10156, 10157, 27126, 42995,  # Arcane Intellect
    604, 8450, 8451, 10173, 10174, 33944, 43015,   # Dampen Magic
    1008, 8455, 10169, 10170, 27130, 33946, 43017, # Amplify Magic
    130, 475, 543, 6143,                           # Slow Fall, Remove Curse, Fire/Frost Ward
))

# Known safe consumable / mana gem item IDs allowed to be replaced on managed slots.
SAFE_OVERWRITABLE_ITEM_IDS: frozenset[int] = (
    MANA_GEM_ITEM_IDS | ALL_WATER_ITEM_IDS | ALL_FOOD_ITEM_IDS
)


def _parse_float_safe(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def check_action_bar_alignment_safety(state: dict[str, Any] | None) -> str | None:
    """Return a non-None blocking reason if `state` is unsafe for action-bar alignment.

    Enforces strict pre-flight safety: not dead, not in combat, not moving,
    cursor empty, no popup/game-menu/chat open.
    """
    st = state if isinstance(state, dict) else {}
    if st.get('dead'):
        return 'player_dead'
    if st.get('combat'):
        return 'in_combat'
    if st.get('cursor_busy'):
        return 'cursor_busy'
    if _parse_float_safe(st.get('speed'), 0.0) > 0.0:
        return 'player_moving'
    if (
        st.get('popup_shown')
        or st.get('static_popup_shown')
        or _parse_int_safe(st.get('corpse_popup_state'), 0) > 0
    ):
        return 'popup_open'
    if st.get('game_menu'):
        return 'game_menu_open'
    if st.get('chat_open'):
        return 'chat_open'
    return None


def check_slot_overwrite_safety(
    slot: int,
    observed: Any,
    *,
    allow_overwrite_non_empty: bool = False,
    safe_auto_apply: bool = False,
) -> tuple[bool, str]:
    """Decide whether `slot` holding `observed` may be overwritten.

    Rules:
      1. Slots in `PROTECTED_COMBAT_SLOTS` are NEVER overwritten.
      2. Empty slots and same-family rank upgrades (`safe_auto_apply=True`) are always allowed.
      3. Macros/other (`ACTION_KIND_OTHER`), combat-critical spells (`PROTECTED_COMBAT_SPELL_IDS`),
         and unknown/protected items (e.g. Hearthstone, potions, quest items) are NEVER overwritten,
         even when `allow_overwrite_non_empty=True`.
      4. Known benign misplaced Mage utility spells (e.g. `Conjure Water 6127` in slot 6,
         `Arcane Explosion 1449` in slot 2) or known conjured items are skipped by default
         (`allow_overwrite_non_empty=False`) and safely overwritten when
         `allow_overwrite_non_empty=True`.
    """
    slot_int = int(slot)
    if slot_int in PROTECTED_COMBAT_SLOTS:
        return (False, 'protected_combat_slot')

    obs_kind, obs_id = normalize_slot_observation(observed)
    if obs_kind == ACTION_KIND_EMPTY or safe_auto_apply:
        return (True, 'safe_auto_apply')

    if obs_kind == ACTION_KIND_OTHER:
        return (False, 'forbidden_macro_or_other')
    if obs_kind == ACTION_KIND_SPELL:
        if obs_id in PROTECTED_COMBAT_SPELL_IDS:
            return (False, 'forbidden_combat_spell')
        if obs_id not in SAFE_OVERWRITABLE_SPELL_IDS:
            return (False, 'forbidden_unknown_spell')
    elif obs_kind == ACTION_KIND_ITEM:
        if obs_id not in SAFE_OVERWRITABLE_ITEM_IDS:
            return (False, 'forbidden_unknown_or_protected_item')
    else:
        return (False, 'forbidden_unknown_action')

    if not allow_overwrite_non_empty:
        return (False, 'requires_overwrite_confirm')
    return (True, 'allowed_non_empty_overwrite')


def plan_action_bar_alignment(
    audit_or_mismatches: dict[str, Any] | Iterable[dict[str, Any]],
    *,
    state: dict[str, Any] | None = None,
    spellbook_entries: Iterable[dict[str, Any]] | None = None,
    bag_items: Iterable[dict[str, Any]] | None = None,
    allow_overwrite_non_empty: bool = False,
) -> dict[str, Any]:
    """Build a zero-typing action-bar alignment plan from audit mismatches.

    Uses strictly zero-chat primitives:
      - Spell slots -> `spellbook.bind_spells_to_bar` (external `P` + closed-loop
        `drag_ui_to_ui` verified by `mouse_focus_hash`, optionally pre-resolved
        from `WowProbeTown` `BuiltinTrainerProbe.read_spellbook()`).
      - Item slots  -> optional hotkey conjure tap (`F7`/`F4`/`F5`) + `WowProbeTown`
        passive bag discovery + closed-loop `drag_ui_to_ui` onto `ActionButton{slot}`.
      - Post-step   -> Protocol v22 read-only readback via `collect_live_action_slot_snapshot`.
    """
    if isinstance(audit_or_mismatches, dict):
        raw_mismatches = list(audit_or_mismatches.get('mismatches') or ())
    else:
        raw_mismatches = list(audit_or_mismatches or ())

    st = state if isinstance(state, dict) else {}
    blocked_reason = check_action_bar_alignment_safety(st)

    # Optional WowProbeTown lookup tables
    sb_by_spell_id: dict[int, dict[str, Any]] = {}
    for entry in (spellbook_entries or ()):
        if isinstance(entry, dict) and entry.get('spell_id') is not None:
            sb_by_spell_id[_parse_int_safe(entry['spell_id'], 0)] = dict(entry)

    bag_by_item_id: dict[int, dict[str, Any]] = {}
    for entry in (bag_items or ()):
        if isinstance(entry, dict) and entry.get('item_id') is not None:
            iid = _parse_int_safe(entry['item_id'], 0)
            if iid > 0 and iid not in bag_by_item_id:
                bag_by_item_id[iid] = dict(entry)

    # Order mismatches deterministically: slot 67 (conjure gem) before slot 6 (gem item), etc.
    order_rank = {slot: idx for idx, slot in enumerate(_SLOT_AUDIT_ORDER)}
    ordered_mismatches = sorted(
        raw_mismatches,
        key=lambda m: (order_rank.get(int(m.get('slot', 999)), 999), int(m.get('slot', 999))),
    )

    steps: list[dict[str, Any]] = []
    verify_slots: list[int] = []
    manual_review_slots: list[int] = []

    for m in ordered_mismatches:
        slot = int(m['slot'])
        if slot not in verify_slots:
            verify_slots.append(slot)
        dst_frame, dst_hash, dst_screen_xy = action_bar_slot_target(slot)
        obs_pair = (m.get('observed_kind', 0), m.get('observed_id', 0))
        safe_auto = bool(m.get('safe_auto_apply', False))
        can_overwrite, overwrite_reason = check_slot_overwrite_safety(
            slot,
            obs_pair,
            allow_overwrite_non_empty=allow_overwrite_non_empty,
            safe_auto_apply=safe_auto,
        )
        overwrite_forbidden = overwrite_reason.startswith('forbidden_') or overwrite_reason == 'protected_combat_slot'
        requires_overwrite_confirm = not can_overwrite
        if requires_overwrite_confirm and slot not in manual_review_slots:
            manual_review_slots.append(slot)

        primitive = str(m.get('remediation_primitive') or '')
        expected_id = _parse_int_safe(m.get('expected_id'), 0)
        expected_name = str(m.get('expected_name') or '')

        if primitive == 'spellbook_drag':
            sb_match = sb_by_spell_id.get(expected_id)
            step: dict[str, Any] = {
                'action': 'bind_spell_via_spellbook_drag',
                'primitive': 'wowclient.spellbook.bind_spells_to_bar',
                'zero_typing': True,
                'mismatch_code': m['code'],
                'slot': slot,
                'key': m['key'],
                'bar': 2 if 61 <= slot <= 72 else (3 if 49 <= slot <= 60 else 1),
                'dst_frame': dst_frame,
                'dst_hash': dst_hash,
                'dst_screen_xy': dst_screen_xy,
                'spell_id': expected_id,
                'spell_name': expected_name,
                'spellbook_tab': (
                    int(sb_match['tab'])
                    if sb_match and sb_match.get('tab') is not None
                    else m.get('spellbook_tab')
                ),
                'spell_button': (
                    int(sb_match['spell_button'])
                    if sb_match and sb_match.get('spell_button') is not None
                    else None
                ),
                'observed': obs_pair,
                'safe_auto_apply': can_overwrite,
                'requires_overwrite_confirm': requires_overwrite_confirm,
                'overwrite_policy_reason': overwrite_reason,
                'overwrite_forbidden': overwrite_forbidden,
                'verify_v22_observable': slot in V22_PROBE_SLOTS_SET,
            }
            steps.append(step)

        elif primitive == 'bag_item_drag':
            bag_match = bag_by_item_id.get(expected_id)
            needs_conjure = bool(m.get('needs_conjure', False)) and (bag_match is None)
            if needs_conjure and m.get('conjure_key_label'):
                steps.append({
                    'action': 'conjure_item_via_hotkey',
                    'primitive': 'runtime.tap_key',
                    'zero_typing': True,
                    'mismatch_code': m['code'],
                    'for_slot': slot,
                    'conjure_slot': m.get('conjure_slot'),
                    'conjure_key': m.get('conjure_key_label'),
                    'expected_item_id': expected_id,
                    'expected_item_name': expected_name,
                    'safe_auto_apply': True,
                    'requires_overwrite_confirm': False,
                })

            steps.append({
                'action': 'bind_bag_item_via_drag',
                'primitive': 'wowclient.cursor.drag_ui_to_ui',
                'discovery_primitive': 'WowProbeTown.bag_probe',
                'zero_typing': True,
                'mismatch_code': m['code'],
                'slot': slot,
                'key': m['key'],
                'bar': 2 if 61 <= slot <= 72 else (3 if 49 <= slot <= 60 else 1),
                'dst_frame': dst_frame,
                'dst_hash': dst_hash,
                'dst_screen_xy': dst_screen_xy,
                'item_id': expected_id,
                'item_name': expected_name,
                'bag_location': (
                    {
                        'bag': int(bag_match['bag']),
                        'slot': int(bag_match['slot']),
                        'raw_xy': tuple(bag_match['raw_xy']) if bag_match.get('raw_xy') is not None else None,
                    }
                    if bag_match and 'bag' in bag_match and 'slot' in bag_match
                    else None
                ),
                'observed': obs_pair,
                'safe_auto_apply': can_overwrite,
                'requires_overwrite_confirm': requires_overwrite_confirm,
                'overwrite_policy_reason': overwrite_reason,
                'overwrite_forbidden': overwrite_forbidden,
                'verify_v22_observable': slot in V22_PROBE_SLOTS_SET,
            })

    return {
        'ok': True,
        'zero_typing': True,
        'can_execute_now': blocked_reason is None,
        'blocked_reason': blocked_reason,
        'step_count': len(steps),
        'steps': steps,
        'verify_slots': tuple(sorted(verify_slots)),
        'manual_review_slots': tuple(sorted(manual_review_slots)),
        'preconditions': (
            'not dead',
            'not combat',
            'speed == 0',
            'not cursor_busy',
            'no popup',
            'v22_readback_verify',
        ),
    }


def collect_live_action_slot_snapshot(
    read_fn: Callable[[], dict[str, Any]],
    target_slots: Iterable[int] | None = None,
    timeout_s: float = 4.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Any] = time.sleep,
    *,
    poll_interval_s: float = 0.05,
    min_sequence: int | None = None,
    max_reads: int | None = None,
) -> dict[str, Any]:
    """Read-only zero-typing Protocol v22 carousel sampler for `target_slots`.

    Repeatedly calls `read_fn()` without issuing any chat commands or key presses
    until every slot in `target_slots` has been observed or `timeout_s` expires.
    """
    if target_slots is None:
        target_set = set(V22_PROBE_SLOTS)
    else:
        target_set = {int(s) for s in target_slots if not isinstance(s, bool) and 1 <= int(s) <= 120}

    start_t = float(clock())
    eff_timeout = max(0.0, float(timeout_s))
    deadline = start_t + eff_timeout
    eff_poll = max(0.0, float(poll_interval_s))
    hard_cap = int(max_reads) if max_reads is not None else 2000

    observed: dict[int, tuple[int, int]] = {}
    all_observed: dict[int, tuple[int, int]] = {}
    latest: dict[str, Any] = {}
    v22_seen = False
    reads = 0
    stalled_clock_reads = 0
    last_t = start_t

    while reads < hard_cap:
        if reads > 0 and float(clock()) >= deadline:
            break
        st = read_fn()
        reads += 1
        if isinstance(st, dict):
            latest = st
            tel_flag = st.get('consumable_sync_telemetry')
            if tel_flag:
                v22_seen = True

            seq_ok = True
            if min_sequence is not None:
                seq = _parse_int_safe(st.get('sequence'), 0)
                delta = (seq - int(min_sequence)) % 65536
                if delta == 0 or delta >= 32768:
                    seq_ok = False

            if seq_ok and tel_flag is not False:
                slot = _parse_int_safe(st.get('action_slot_probe_slot'), 0)
                if 1 <= slot <= 120:
                    v22_seen = True
                    val = normalize_slot_observation((
                        st.get('action_slot_probe_kind', 0),
                        st.get('action_slot_probe_id', 0),
                    ))
                    all_observed[slot] = val
                    if slot in target_set:
                        observed[slot] = val

            if target_set and len(observed) >= len(target_set):
                break
            if not target_set and v22_seen:
                break

        now_t = float(clock())
        remaining = deadline - now_t
        if remaining <= 0.0:
            break
        if eff_poll > 0.0:
            sleep(min(eff_poll, remaining))
        after_t = float(clock())
        if after_t <= last_t:
            stalled_clock_reads += 1
            if max_reads is None and stalled_clock_reads >= 64:
                break
        else:
            stalled_clock_reads = 0
            last_t = after_t

    missing = tuple(sorted(target_set - set(observed.keys())))
    unprobed_by_v22 = tuple(sorted(target_set - V22_PROBE_SLOTS_SET))
    elapsed_s = round(max(0.0, float(clock()) - start_t), 4)
    return {
        'ok': bool(len(missing) == 0 and (v22_seen or not target_set)),
        'complete': len(missing) == 0,
        'v22_telemetry': v22_seen,
        'observed_slots': observed,
        'all_observed_slots': all_observed,
        'target_slots': tuple(sorted(target_set)),
        'missing_slots': missing,
        'unprobed_by_v22': unprobed_by_v22,
        'reads': reads,
        'elapsed_s': elapsed_s,
        'latest_state': latest,
    }


def _runtime_clock(runtime: Any) -> Callable[[], float]:
    fn = getattr(runtime, 'clock', None)
    return fn if callable(fn) else time.monotonic


def _runtime_sleep(runtime: Any) -> Callable[[float], Any]:
    fn = getattr(runtime, 'sleep', None)
    return fn if callable(fn) else time.sleep


def _runtime_running(runtime: Any) -> bool:
    return bool(getattr(runtime, 'running', True))


def _read_runtime_state(runtime: Any, *, timeout_s: float = 2.5) -> dict[str, Any]:
    """Read a fresh telemetry state from `runtime`, retrying transient FrameGuard waits."""
    clock = _runtime_clock(runtime)
    sleep = _runtime_sleep(runtime)
    deadline = float(clock()) + max(0.0, float(timeout_s))

    def _call_read() -> dict[str, Any]:
        try:
            st = runtime.read(allow_ui_open=True)
        except TypeError:
            st = runtime.read()
        return st if isinstance(st, dict) else {}

    while _runtime_running(runtime) and float(clock()) < deadline:
        try:
            return _call_read()
        except RuntimeError as exc:
            if str(exc) == 'waiting for advancing game frames':
                sleep(0.04)
                continue
            raise
    return _call_read()


def _resolve_conjure_vk(step: dict[str, Any], action_bar: Any) -> Any:
    """Resolve the virtual-key/chord for a `conjure_item_via_hotkey` step."""
    conjure_slot = _parse_int_safe(step.get('conjure_slot'), 0)
    for_slot = _parse_int_safe(step.get('for_slot'), 0)
    if action_bar is not None:
        if conjure_slot == 67 or for_slot == 6:
            vk = getattr(action_bar, 'conjure_mana_gem_key', None)
            if vk is not None:
                return vk
        elif conjure_slot == 64 or for_slot == DEFAULT_WATER_SLOT:
            vk = getattr(action_bar, 'conjure_water_key', None)
            if vk is not None:
                return vk
        elif conjure_slot == 65 or for_slot == DEFAULT_FOOD_SLOT:
            vk = getattr(action_bar, 'conjure_food_key', None)
            if vk is not None:
                return vk
    raw_key = step.get('conjure_key')
    if raw_key:
        try:
            return parse_key_spec(str(raw_key))
        except Exception:
            return None
    return None


def _item_in_stock_from_state(state: dict[str, Any], item_id: int) -> bool:
    """Check Protocol v22 / live telemetry to see whether `item_id` is in bags."""
    if not isinstance(state, dict) or item_id <= 0:
        return False
    if item_id in MANA_GEM_ITEM_IDS:
        gem_stock_mask = _parse_int_safe(state.get('gem_stock_mask'), 0)
        if item_id in MANA_GEM_ITEM_ORDER and gem_stock_mask > 0:
            idx = MANA_GEM_ITEM_ORDER.index(item_id)
            if (gem_stock_mask & (1 << idx)) != 0:
                return True
        if gem_stock_mask == 0 and state.get('has_mana_gem'):
            return True
        return False
    if item_id in ALL_WATER_ITEM_IDS:
        if _parse_int_safe(state.get('highest_water_count'), 0) > 0:
            return True
        if state.get('consumable_sync_telemetry') is not True and state.get('has_water'):
            return True
        return False
    if item_id in ALL_FOOD_ITEM_IDS:
        if _parse_int_safe(state.get('highest_food_count'), 0) > 0:
            return True
        if state.get('consumable_sync_telemetry') is not True and state.get('has_food'):
            return True
        return False
    return False


def _execute_conjure_step(
    runtime: Any,
    step: dict[str, Any],
    action_bar: Any,
    *,
    deadline: float,
) -> dict[str, Any]:
    """Tap a conjure hotkey (`F7`/`F4`/`F5`) and wait for cast completion + stock arrival."""
    clock = _runtime_clock(runtime)
    sleep = _runtime_sleep(runtime)
    cur = _read_runtime_state(runtime)
    blocked = check_action_bar_alignment_safety(cur)
    if blocked is not None:
        return {
            'ok': False,
            'action': 'conjure_item_via_hotkey',
            'for_slot': step.get('for_slot'),
            'conjure_key': step.get('conjure_key'),
            'expected_item_id': step.get('expected_item_id'),
            'reason': f'blocked_{blocked}',
        }

    vk = _resolve_conjure_vk(step, action_bar)
    if vk is None:
        return {
            'ok': False,
            'action': 'conjure_item_via_hotkey',
            'for_slot': step.get('for_slot'),
            'conjure_key': step.get('conjure_key'),
            'expected_item_id': step.get('expected_item_id'),
            'reason': 'conjure_key_missing',
        }

    expected_item_id = _parse_int_safe(step.get('expected_item_id'), 0)
    runtime.tap_key(vk)

    cast_deadline = min(float(deadline), float(clock()) + 9.0)
    saw_casting = False
    cast_finished_at: float | None = None
    last_state = cur
    while _runtime_running(runtime) and float(clock()) < cast_deadline:
        sleep(0.12)
        st = _read_runtime_state(runtime)
        last_state = st
        if st.get('dead') or st.get('combat'):
            return {
                'ok': False,
                'action': 'conjure_item_via_hotkey',
                'for_slot': step.get('for_slot'),
                'conjure_key': step.get('conjure_key'),
                'expected_item_id': expected_item_id,
                'reason': 'conjure_interrupted',
            }
        casting = bool(st.get('casting'))
        if casting:
            saw_casting = True
            cast_finished_at = None
            continue
        if _item_in_stock_from_state(st, expected_item_id):
            return {
                'ok': True,
                'action': 'conjure_item_via_hotkey',
                'for_slot': step.get('for_slot'),
                'conjure_key': step.get('conjure_key'),
                'expected_item_id': expected_item_id,
                'reason': 'conjured',
            }
        if saw_casting:
            now_t = float(clock())
            if cast_finished_at is None:
                cast_finished_at = now_t
            elif now_t - cast_finished_at >= 0.45:
                break

    in_stock = _item_in_stock_from_state(last_state, expected_item_id)
    return {
        'ok': bool(in_stock),
        'action': 'conjure_item_via_hotkey',
        'for_slot': step.get('for_slot'),
        'conjure_key': step.get('conjure_key'),
        'expected_item_id': expected_item_id,
        'reason': 'conjured' if in_stock else 'conjure_item_not_in_stock',
    }


def _clear_displaced_cursor_zero_chat(runtime: Any, *, deadline: float) -> dict[str, Any]:
    """Safely drop a displaced spell/action-bar reference off the cursor without chat typing."""
    from .cursor import aim_and_click, screen_to_raw_ui

    clock = _runtime_clock(runtime)
    sleep = _runtime_sleep(runtime)
    st = _read_runtime_state(runtime)
    if not st.get('cursor_busy'):
        return {'ok': True, 'cleared': False, 'reason': 'cursor_already_clear'}

    if not hasattr(runtime, 'move_mouse_rel') or not hasattr(runtime, 'click_mouse'):
        return {'ok': False, 'cleared': False, 'reason': 'cursor_clear_io_unavailable'}

    rem = max(0.8, min(3.0, float(deadline) - float(clock())))

    def _active() -> bool:
        can_send = getattr(runtime, 'can_send_input', None)
        return _runtime_running(runtime) and (can_send(require_fresh=False) if callable(can_send) else True)

    def _move_rel(dx: int, dy: int) -> Any:
        try:
            return runtime.move_mouse_rel(dx, dy, require_fresh=False)
        except TypeError:
            return runtime.move_mouse_rel(dx, dy)

    res = aim_and_click(
        screen_to_raw_ui(960, 380),
        read=lambda: _read_runtime_state(runtime),
        move_rel=_move_rel,
        click=lambda: runtime.click_mouse('left'),
        active=_active,
        focus_check=lambda s: (
            _parse_int_safe(s.get('mouse_focus_hash'), 0) in (0, 24312)
            and not s.get('combat')
            and not s.get('dead')
        ),
        tolerance=24.0,
        budget=rem,
        strip_nudge=_move_rel,
        clock=clock,
        sleep=sleep,
    )
    sleep(0.12)
    after = _read_runtime_state(runtime)
    # Never confirm any popup if an unexpected dialog ever appeared.
    if after.get('popup_shown') or after.get('static_popup_shown'):
        try:
            runtime.tap_key(VK_ESCAPE, require_fresh=False)
        except TypeError:
            runtime.tap_key(VK_ESCAPE)
        except Exception:
            pass
        return {'ok': False, 'cleared': False, 'reason': 'unexpected_popup_escaped'}
    return {
        'ok': not bool(after.get('cursor_busy')),
        'cleared': bool(res.ok and not after.get('cursor_busy')),
        'reason': 'cursor_cleared' if not after.get('cursor_busy') else 'cursor_still_busy',
    }


def _discover_bag_item_zero_chat(
    runtime: Any,
    item_id: int,
    *,
    deadline: float,
) -> dict[str, Any] | None:
    """Locate `item_id` across bags 0..4 using zero-chat `WowProbeTown` bag pages.

    Opens the Backpack / target bag via `_make_zero_chat_bag_toggler` so the item's
    live `ContainerFrame{f}Item{idx}` raw UI coordinates are populated, and attaches
    a `_cleanup()` callable to close opened bags cleanly after dragging.
    """
    from .town import (
        RO_STRIP_KIND_BAG_BAR,
        RO_STRIP_KIND_BAG_PAGE,
        RO_STRIP_KIND_MERCHANT_STATUS,
        ReadOnlyLuaMerchantScanner,
        _make_zero_chat_bag_toggler,
    )

    clock = _runtime_clock(runtime)
    sleep = _runtime_sleep(runtime)
    rem = max(1.0, float(deadline) - float(clock()))

    scanner = ReadOnlyLuaMerchantScanner(
        runtime,
        scanner_mode='builtin_addon',
        builtin_detect_timeout=min(2.5, rem),
        builtin_detect_kinds=(
            RO_STRIP_KIND_MERCHANT_STATUS,
            RO_STRIP_KIND_BAG_BAR,
            RO_STRIP_KIND_BAG_PAGE,
        ),
    )
    toggle_bag = _make_zero_chat_bag_toggler(
        runtime,
        scanner,
        deadline_fn=lambda: deadline,
    )
    opened_bags: list[int] = []

    def _cleanup() -> None:
        for b in reversed(opened_bags):
            try:
                toggle_bag(b)
                sleep(0.18)
            except Exception:
                pass
        try:
            scanner.teardown()
        except Exception:
            pass

    try:
        setup = scanner.setup()
        if not setup.get('ok'):
            # WowProbeTown emits bag pages while any bag is open; open Backpack (bag 0) via VK_B zero-chat.
            from .constants import VK_B
            try:
                runtime.tap_key(VK_B, require_fresh=False)
            except TypeError:
                runtime.tap_key(VK_B)
            opened_bags.append(0)
            sleep(0.35)
            setup = scanner.setup()
            if not setup.get('ok'):
                _cleanup()
                return None

        status = scanner.read_merchant_status()
        bag_slots = status.get('bag_slots') or [16, 0, 0, 0, 0]
        open_mask = int(status.get('open_bags_mask', 0) or 0)
        found: dict[str, Any] | None = None

        for bag_idx in range(5):
            if bag_idx >= len(bag_slots) or int(bag_slots[bag_idx] or 0) <= 0:
                continue
            if float(clock()) >= float(deadline):
                break
            bag_data = scanner.scan_bag(bag_idx)
            for it in (bag_data.get('items') or ()):
                if _parse_int_safe(it.get('item_id'), 0) == int(item_id):
                    found = dict(it)
                    break
            if found is not None:
                break

        if found is None:
            _cleanup()
            return None

        target_bag = int(found['bag'])
        rx = _parse_int_safe(found.get('raw_x'), 0)
        ry = _parse_int_safe(found.get('raw_y'), 0)
        if (rx <= 0 and ry <= 0) or not (open_mask & (1 << target_bag)):
            toggle_bag(target_bag)
            if target_bag not in opened_bags:
                opened_bags.append(target_bag)
            sleep(0.28)
            refreshed = scanner.scan_bag(target_bag)
            for it in (refreshed.get('items') or ()):
                if _parse_int_safe(it.get('item_id'), 0) == int(item_id):
                    found = dict(it)
                    break

        rx = _parse_int_safe(found.get('raw_x'), 0)
        ry = _parse_int_safe(found.get('raw_y'), 0)
        if rx <= 0 and ry <= 0:
            _cleanup()
            return None

        return {
            'bag': int(found['bag']),
            'slot': int(found['slot']),
            'frame_idx': _parse_int_safe(found.get('frame_idx'), 0),
            'item_idx': _parse_int_safe(found.get('item_idx'), 0),
            'raw_xy': (rx, ry),
            '_cleanup': _cleanup,
        }
    except Exception:
        _cleanup()
        return None


def _drag_bag_item_to_slot_zero_chat(
    runtime: Any,
    step: dict[str, Any],
    bag_loc: dict[str, Any],
    *,
    deadline: float,
) -> dict[str, Any]:
    """Drag a discovered bag item onto `step['dst_frame']` via closed-loop `drag_ui_to_ui`."""
    from client_live_state import name_hash
    from .cursor import drag_ui_to_ui, raw_cursor_near_point, screen_to_raw_ui

    clock = _runtime_clock(runtime)
    sleep = _runtime_sleep(runtime)
    raw_xy = bag_loc.get('raw_xy')
    if not raw_xy or len(raw_xy) < 2 or (float(raw_xy[0]) <= 0.0 and float(raw_xy[1]) <= 0.0):
        return {
            'ok': False,
            'action': 'bind_bag_item_via_drag',
            'slot': step.get('slot'),
            'item_id': step.get('item_id'),
            'reason': 'invalid_bag_raw_xy',
        }

    src_raw_xy = (float(raw_xy[0]), float(raw_xy[1]))
    dst_screen_xy = step.get('dst_screen_xy')
    dst_raw_xy = screen_to_raw_ui(*dst_screen_xy)
    dst_hash = int(step['dst_hash'])
    frame_idx = _parse_int_safe(bag_loc.get('frame_idx'), 0)
    item_idx = _parse_int_safe(bag_loc.get('item_idx'), 0)
    src_hash = (
        name_hash(f'ContainerFrame{frame_idx}Item{item_idx}')
        if frame_idx > 0 and item_idx > 0
        else None
    )
    near_src = raw_cursor_near_point(src_raw_xy, 8.0)

    def _start_focus(s: dict[str, Any]) -> bool:
        if s.get('combat') or s.get('dead'):
            return False
        if src_hash is not None and s.get('mouse_focus_hash') == src_hash:
            return True
        return bool(near_src(s))

    def _end_focus(s: dict[str, Any]) -> bool:
        return bool(
            s.get('mouse_focus_hash') == dst_hash
            and not s.get('combat')
            and not s.get('dead')
        )

    def _active() -> bool:
        can_send = getattr(runtime, 'can_send_input', None)
        return _runtime_running(runtime) and (can_send(require_fresh=False) if callable(can_send) else True)

    def _move_rel(dx: int, dy: int) -> Any:
        try:
            return runtime.move_mouse_rel(dx, dy, require_fresh=False)
        except TypeError:
            return runtime.move_mouse_rel(dx, dy)

    rem = max(1.0, min(8.0, float(deadline) - float(clock())))
    drag_res = drag_ui_to_ui(
        src_raw_xy,
        dst_raw_xy,
        read=lambda: _read_runtime_state(runtime),
        move_rel=_move_rel,
        mouse_button=runtime.input_backend.mouse_button,
        active=_active,
        start_focus_check=_start_focus,
        end_focus_check=_end_focus,
        tolerance=12.0,
        budget=rem,
        strip_nudge=_move_rel,
        clock=clock,
        sleep=sleep,
    )
    cursor_cleanup = None
    if drag_res.ok:
        sleep(0.12)
        cursor_cleanup = _clear_displaced_cursor_zero_chat(runtime, deadline=deadline)
    return {
        'ok': bool(drag_res.ok),
        'action': 'bind_bag_item_via_drag',
        'slot': step.get('slot'),
        'key': step.get('key'),
        'dst_frame': step.get('dst_frame'),
        'item_id': step.get('item_id'),
        'bag': bag_loc.get('bag'),
        'bag_slot': bag_loc.get('slot'),
        'reason': drag_res.reason,
        'steps': drag_res.steps,
        'cursor_cleanup': cursor_cleanup,
    }


def execute_action_bar_alignment(
    runtime: Any,
    *,
    target_slots: Iterable[int] | None = None,
    allow_overwrite_non_empty: bool = False,
    dry_run: bool = False,
    action_bar: Any = None,
    timeout_s: float = 45.0,
    spellbook_entries: Iterable[dict[str, Any]] | None = None,
    bag_items: Iterable[dict[str, Any]] | None = None,
    bind_spells_fn: Callable[..., dict[str, Any]] | None = None,
    drag_bag_item_fn: Callable[..., dict[str, Any]] | None = None,
    discover_bag_item_fn: Callable[..., dict[str, Any] | None] | None = None,
    discover_spellbook_fn: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Standard zero-typing Action Bar alignment executor (HR-004 / HR-029).

    Strictly compatible with `WOWCLIENT_NO_CHAT_TYPING=1` (zero `/run`, zero `/cast`,
    zero chat typing). Executes in 5 deterministic stages:
      1. Pre-flight safety gate (`not dead`, `not combat`, `speed == 0`, `not cursor_busy`,
         `no popup`, `not game_menu`) + Protocol v22 read-only snapshot
         (`collect_live_action_slot_snapshot`) + audit + alignment plan.
         Returns immediately when `dry_run=True` or already aligned.
      2. Spellbook drag steps (`bind_spell_via_spellbook_drag`) FIRST via
         `spellbook.bind_spells_to_bar`, ensuring slot 67 (`F7` Conjure Mana Gem) is
         bound before any gem conjure step.
      3. Hotkey conjure steps (`conjure_item_via_hotkey` for `F7`/`F4`/`F5`), waiting
         for cast completion and item arrival in bags.
      4. Bag item drag steps (`bind_bag_item_via_drag`) via zero-chat `WowProbeTown`
         bag discovery + `drag_ui_to_ui` onto `ActionButton6`/`9`/`10`, honoring
         `allow_overwrite_non_empty` while hard-refusing combat-critical slots,
         macros/other, combat spells, and unknown/protected items.
      5. Post-execution Protocol v22 readback via `collect_live_action_slot_snapshot`
         + re-audit to verify every modified slot and report `remaining_mismatches`.
    """
    clock = _runtime_clock(runtime)
    sleep = _runtime_sleep(runtime)
    start_t = float(clock())
    eff_timeout = max(1.0, float(timeout_s))
    deadline = start_t + eff_timeout
    bar = action_bar if action_bar is not None else load_live_action_bar_config()

    if hasattr(runtime, 'phase'):
        try:
            runtime.phase('sync_action_bar')
        except Exception:
            pass

    # --- Pre-flight safety gate BEFORE touching any UI or snapshot wait ---
    initial_state = _read_runtime_state(runtime, timeout_s=min(2.5, eff_timeout))
    initial_block = check_action_bar_alignment_safety(initial_state)
    if initial_block is not None:
        return {
            'ok': False,
            'result': 'blocked_unsafe_state',
            'zero_typing': True,
            'dry_run': bool(dry_run),
            'allow_overwrite_non_empty': bool(allow_overwrite_non_empty),
            'blocked_reason': initial_block,
            'before': {'state': initial_state, 'observed_slots': {}, 'audit': None},
            'after': {'state': initial_state, 'observed_slots': {}, 'audit': None},
            'plan': None,
            'executed_steps': [],
            'skipped_steps': [],
            'remaining_mismatches': [],
            'elapsed_s': round(max(0.0, float(clock()) - start_t), 4),
        }

    # Resolve target slot scope and guard protected combat slots.
    all_expectations = load_action_bar_slot_expectations()
    protected_refused: list[int] = []
    if target_slots is None:
        effective_expectations = dict(all_expectations)
        snapshot_slots = tuple(sorted(effective_expectations.keys()))
    else:
        req_slots: list[int] = []
        for raw_s in target_slots:
            if isinstance(raw_s, bool):
                continue
            s_int = int(raw_s)
            if 1 <= s_int <= 120:
                if s_int in PROTECTED_COMBAT_SLOTS:
                    if s_int not in protected_refused:
                        protected_refused.append(s_int)
                elif s_int not in req_slots:
                    req_slots.append(s_int)
        effective_expectations = {
            s: exp for s, exp in all_expectations.items() if s in set(req_slots)
        }
        snapshot_slots = tuple(sorted(effective_expectations.keys()))

    # --- Stage 1: Snapshot + Audit + Plan ---
    read_fn = lambda: _read_runtime_state(runtime, timeout_s=min(2.0, max(0.2, deadline - float(clock()))))
    before_snap = collect_live_action_slot_snapshot(
        read_fn,
        snapshot_slots,
        timeout_s=min(4.0, max(0.5, deadline - float(clock()))),
        clock=clock,
        sleep=sleep,
    )
    before_state = before_snap.get('latest_state') or initial_state
    post_snap_block = check_action_bar_alignment_safety(before_state)
    if post_snap_block is not None:
        return {
            'ok': False,
            'result': 'blocked_unsafe_state',
            'zero_typing': True,
            'dry_run': bool(dry_run),
            'allow_overwrite_non_empty': bool(allow_overwrite_non_empty),
            'blocked_reason': post_snap_block,
            'before': {
                'state': before_state,
                'snapshot': before_snap,
                'observed_slots': dict(before_snap['observed_slots']),
                'audit': None,
            },
            'after': {
                'state': before_state,
                'snapshot': before_snap,
                'observed_slots': dict(before_snap['observed_slots']),
                'audit': None,
            },
            'plan': None,
            'executed_steps': [],
            'skipped_steps': [],
            'remaining_mismatches': [],
            'elapsed_s': round(max(0.0, float(clock()) - start_t), 4),
        }

    before_audit = audit_observed_action_slots(
        before_state,
        before_snap['observed_slots'],
        expectations=effective_expectations,
        action_bar=bar,
    )
    plan = plan_action_bar_alignment(
        before_audit,
        state=before_state,
        spellbook_entries=spellbook_entries,
        bag_items=bag_items,
        allow_overwrite_non_empty=allow_overwrite_non_empty,
    )
    before_bundle = {
        'state': before_state,
        'snapshot': before_snap,
        'observed_slots': dict(before_snap['observed_slots']),
        'audit': before_audit,
    }

    if dry_run:
        return {
            'ok': True,
            'result': 'dry_run',
            'zero_typing': True,
            'dry_run': True,
            'allow_overwrite_non_empty': bool(allow_overwrite_non_empty),
            'blocked_reason': plan.get('blocked_reason'),
            'target_slots': snapshot_slots,
            'protected_slots_refused': tuple(sorted(protected_refused)),
            'before': before_bundle,
            'after': before_bundle,
            'plan': plan,
            'executed_steps': [],
            'skipped_steps': [],
            'remaining_mismatches': list(before_audit['mismatches']),
            'elapsed_s': round(max(0.0, float(clock()) - start_t), 4),
        }

    if not before_audit['mismatches']:
        return {
            'ok': bool(before_snap['complete'] and not protected_refused),
            'result': 'already_aligned' if before_snap['complete'] else 'snapshot_incomplete',
            'zero_typing': True,
            'dry_run': False,
            'allow_overwrite_non_empty': bool(allow_overwrite_non_empty),
            'blocked_reason': None,
            'target_slots': snapshot_slots,
            'protected_slots_refused': tuple(sorted(protected_refused)),
            'before': before_bundle,
            'after': before_bundle,
            'plan': plan,
            'executed_steps': [],
            'skipped_steps': [],
            'remaining_mismatches': [],
            'elapsed_s': round(max(0.0, float(clock()) - start_t), 4),
        }

    # Partition planned steps into the 3 execution stages while enforcing overwrite policy.
    spell_steps: list[dict[str, Any]] = []
    conjure_steps: list[dict[str, Any]] = []
    bag_drag_steps: list[dict[str, Any]] = []
    skipped_steps: list[dict[str, Any]] = []
    skipped_bag_slots: set[int] = set()

    for step in plan['steps']:
        act = step.get('action')
        if act == 'bind_spell_via_spellbook_drag':
            can_ow, ow_reason = check_slot_overwrite_safety(
                int(step['slot']),
                step.get('observed'),
                allow_overwrite_non_empty=allow_overwrite_non_empty,
                safe_auto_apply=(
                    bool(step.get('safe_auto_apply'))
                    and not bool(step.get('requires_overwrite_confirm'))
                    and step.get('overwrite_policy_reason') == 'safe_auto_apply'
                ),
            )
            if not can_ow:
                skipped_steps.append({
                    'action': act,
                    'slot': int(step['slot']),
                    'key': step.get('key'),
                    'reason': ow_reason,
                    'observed': step.get('observed'),
                })
                continue
            spell_steps.append(dict(step))
        elif act == 'bind_bag_item_via_drag':
            can_ow, ow_reason = check_slot_overwrite_safety(
                int(step['slot']),
                step.get('observed'),
                allow_overwrite_non_empty=allow_overwrite_non_empty,
                safe_auto_apply=(
                    bool(step.get('safe_auto_apply'))
                    and not bool(step.get('requires_overwrite_confirm'))
                    and step.get('overwrite_policy_reason') == 'safe_auto_apply'
                ),
            )
            if not can_ow:
                skipped_bag_slots.add(int(step['slot']))
                skipped_steps.append({
                    'action': act,
                    'slot': int(step['slot']),
                    'key': step.get('key'),
                    'reason': ow_reason,
                    'observed': step.get('observed'),
                })
                continue
            bag_drag_steps.append(dict(step))
        elif act == 'conjure_item_via_hotkey':
            conjure_steps.append(dict(step))

    executed_steps: list[dict[str, Any]] = []
    had_step_error = False
    bound_spell_slots_ok: set[int] = set()
    attempted_spell_slots: set[int] = set()
    modified_slots: set[int] = set()

    # --- Stage 2: Execute ALL `bind_spell_via_spellbook_drag` steps FIRST (slot 67 before conjure) ---
    if spell_steps:
        cur_st = _read_runtime_state(runtime)
        mid_block = check_action_bar_alignment_safety(cur_st)
        if mid_block is not None:
            had_step_error = True
            skipped_steps.append({'action': 'bind_spell_via_spellbook_drag', 'reason': f'blocked_{mid_block}'})
        else:
            # Resolve missing spell_button entries via optional discover_spellbook_fn if provided.
            unresolved = [s for s in spell_steps if s.get('spell_button') is None]
            if unresolved and discover_spellbook_fn is not None:
                discovered_sb = discover_spellbook_fn(runtime) or []
                by_id = {
                    _parse_int_safe(e.get('spell_id'), 0): e
                    for e in discovered_sb
                    if isinstance(e, dict) and e.get('spell_id') is not None
                }
                for s in unresolved:
                    m_sb = by_id.get(_parse_int_safe(s.get('spell_id'), 0))
                    if m_sb and m_sb.get('spell_button') is not None:
                        s['spell_button'] = int(m_sb['spell_button'])
                        if m_sb.get('tab') is not None:
                            s['spellbook_tab'] = int(m_sb['tab'])

            ready_spell_steps: list[dict[str, Any]] = []
            for s in spell_steps:
                attempted_spell_slots.add(int(s['slot']))
                if s.get('spellbook_tab') is None or s.get('spell_button') is None:
                    skipped_steps.append({
                        'action': 'bind_spell_via_spellbook_drag',
                        'slot': int(s['slot']),
                        'key': s.get('key'),
                        'spell_id': s.get('spell_id'),
                        'reason': 'spellbook_button_unresolved',
                    })
                    had_step_error = True
                else:
                    ready_spell_steps.append(s)

            if ready_spell_steps:
                bindings_payload = [
                    {
                        'tab': int(s['spellbook_tab']),
                        'spell_button': int(s['spell_button']),
                        'slot': int(s['slot']),
                        'bar': int(s['bar']),
                        'spell_id': int(s['spell_id']),
                        'spell_name': str(s.get('spell_name') or ''),
                    }
                    for s in ready_spell_steps
                ]
                eff_bind_fn = bind_spells_fn if bind_spells_fn is not None else bind_spells_to_bar
                bind_res = eff_bind_fn(runtime, bindings_payload, action_bar=bar)
                bind_rows = list(bind_res.get('bindings') or ()) if isinstance(bind_res, dict) else []
                overall_bound = isinstance(bind_res, dict) and bind_res.get('result') == 'bound'
                for idx, s in enumerate(ready_spell_steps):
                    row = bind_rows[idx] if idx < len(bind_rows) else None
                    step_ok = bool(row.get('ok')) if isinstance(row, dict) else overall_bound
                    slot_i = int(s['slot'])
                    executed_steps.append({
                        'action': 'bind_spell_via_spellbook_drag',
                        'slot': slot_i,
                        'key': s.get('key'),
                        'spell_id': s.get('spell_id'),
                        'spell_name': s.get('spell_name'),
                        'dst_frame': s.get('dst_frame'),
                        'ok': step_ok,
                        'reason': (row.get('reason') if isinstance(row, dict) else bind_res.get('result')) if isinstance(bind_res, dict) else 'unknown',
                    })
                    if step_ok:
                        bound_spell_slots_ok.add(slot_i)
                        modified_slots.add(slot_i)
                    else:
                        had_step_error = True
                # If overwriting a non-empty spell slot left the displaced spell on cursor, clear it cleanly.
                if float(clock()) < deadline:
                    _clear_displaced_cursor_zero_chat(runtime, deadline=deadline)

    # --- Stage 3: Execute `conjure_item_via_hotkey` steps (only when target slot will be bound) ---
    conjure_ok_for_slot: dict[int, bool] = {}
    for cstep in conjure_steps:
        for_slot = int(cstep['for_slot'])
        conjure_slot = _parse_int_safe(cstep.get('conjure_slot'), 0)
        if for_slot in skipped_bag_slots:
            skipped_steps.append({
                'action': 'conjure_item_via_hotkey',
                'for_slot': for_slot,
                'conjure_key': cstep.get('conjure_key'),
                'reason': 'target_slot_skipped',
            })
            continue
        if conjure_slot in attempted_spell_slots and conjure_slot not in bound_spell_slots_ok:
            skipped_steps.append({
                'action': 'conjure_item_via_hotkey',
                'for_slot': for_slot,
                'conjure_slot': conjure_slot,
                'conjure_key': cstep.get('conjure_key'),
                'reason': 'conjure_slot_not_bound',
            })
            had_step_error = True
            conjure_ok_for_slot[for_slot] = False
            continue
        if float(clock()) >= deadline:
            skipped_steps.append({
                'action': 'conjure_item_via_hotkey',
                'for_slot': for_slot,
                'reason': 'timeout_exceeded',
            })
            had_step_error = True
            conjure_ok_for_slot[for_slot] = False
            continue

        cres = _execute_conjure_step(runtime, cstep, bar, deadline=deadline)
        executed_steps.append(cres)
        conjure_ok_for_slot[for_slot] = bool(cres.get('ok'))
        if not cres.get('ok'):
            had_step_error = True

    # --- Stage 4: Execute `bind_bag_item_via_drag` steps (Mana Gem slot 6, Water 9, Food 10) ---
    for bstep in bag_drag_steps:
        slot_i = int(bstep['slot'])
        item_id = _parse_int_safe(bstep.get('item_id'), 0)
        if conjure_ok_for_slot.get(slot_i) is False:
            skipped_steps.append({
                'action': 'bind_bag_item_via_drag',
                'slot': slot_i,
                'item_id': item_id,
                'reason': 'conjure_prerequisite_failed',
            })
            continue
        if float(clock()) >= deadline:
            skipped_steps.append({
                'action': 'bind_bag_item_via_drag',
                'slot': slot_i,
                'item_id': item_id,
                'reason': 'timeout_exceeded',
            })
            had_step_error = True
            continue

        cur_st = _read_runtime_state(runtime)
        mid_block = check_action_bar_alignment_safety(cur_st)
        if mid_block is not None:
            skipped_steps.append({
                'action': 'bind_bag_item_via_drag',
                'slot': slot_i,
                'item_id': item_id,
                'reason': f'blocked_{mid_block}',
            })
            had_step_error = True
            continue

        bag_loc = bstep.get('bag_location')
        cleanup_fn = None
        try:
            if not (
                isinstance(bag_loc, dict)
                and bag_loc.get('raw_xy') is not None
                and len(bag_loc['raw_xy']) >= 2
                and (float(bag_loc['raw_xy'][0]) > 0.0 or float(bag_loc['raw_xy'][1]) > 0.0)
            ):
                if discover_bag_item_fn is not None:
                    bag_loc = discover_bag_item_fn(runtime, item_id, slot=slot_i, deadline=deadline)
                else:
                    bag_loc = _discover_bag_item_zero_chat(runtime, item_id, deadline=deadline)
                if isinstance(bag_loc, dict) and callable(bag_loc.get('_cleanup')):
                    cleanup_fn = bag_loc['_cleanup']

            if not isinstance(bag_loc, dict):
                executed_steps.append({
                    'action': 'bind_bag_item_via_drag',
                    'slot': slot_i,
                    'key': bstep.get('key'),
                    'item_id': item_id,
                    'ok': False,
                    'reason': 'bag_item_not_found',
                })
                had_step_error = True
                continue

            if drag_bag_item_fn is not None:
                dres = drag_bag_item_fn(runtime, bstep, bag_loc, deadline=deadline)
            else:
                dres = _drag_bag_item_to_slot_zero_chat(runtime, bstep, bag_loc, deadline=deadline)
            dres_rec = dict(dres) if isinstance(dres, dict) else {'ok': bool(dres)}
            dres_rec.setdefault('action', 'bind_bag_item_via_drag')
            dres_rec.setdefault('slot', slot_i)
            dres_rec.setdefault('key', bstep.get('key'))
            dres_rec.setdefault('item_id', item_id)
            executed_steps.append(dres_rec)
            if dres_rec.get('ok'):
                modified_slots.add(slot_i)
            else:
                had_step_error = True
        finally:
            if callable(cleanup_fn):
                try:
                    cleanup_fn()
                except Exception:
                    pass

    # --- Stage 5: Post-execution Protocol v22 readback verification ---
    post_cur = _read_runtime_state(runtime)
    post_seq = _parse_int_safe(post_cur.get('sequence'), 0)
    verify_slots = tuple(sorted(set(snapshot_slots) | modified_slots))
    after_snap = collect_live_action_slot_snapshot(
        read_fn,
        verify_slots,
        timeout_s=min(4.0, max(0.5, deadline - float(clock()))),
        clock=clock,
        sleep=sleep,
        min_sequence=post_seq if post_seq > 0 else None,
    )
    after_state = after_snap.get('latest_state') or post_cur
    after_audit = audit_observed_action_slots(
        after_state,
        after_snap['observed_slots'],
        expectations=effective_expectations,
        action_bar=bar,
    )
    remaining_mismatches = list(after_audit['mismatches'])
    all_clear = (
        len(remaining_mismatches) == 0
        and not had_step_error
        and bool(after_snap['complete'])
        and not protected_refused
    )
    if all_clear:
        result_code = 'aligned'
    elif skipped_steps and not had_step_error:
        result_code = 'skipped_non_empty'
    else:
        result_code = 'alignment_incomplete'

    return {
        'ok': bool(all_clear),
        'result': result_code,
        'zero_typing': True,
        'dry_run': False,
        'allow_overwrite_non_empty': bool(allow_overwrite_non_empty),
        'blocked_reason': None,
        'target_slots': snapshot_slots,
        'modified_slots': tuple(sorted(modified_slots)),
        'protected_slots_refused': tuple(sorted(protected_refused)),
        'before': before_bundle,
        'after': {
            'state': after_state,
            'snapshot': after_snap,
            'observed_slots': dict(after_snap['observed_slots']),
            'audit': after_audit,
        },
        'plan': plan,
        'executed_steps': executed_steps,
        'skipped_steps': skipped_steps,
        'remaining_mismatches': remaining_mismatches,
        'elapsed_s': round(max(0.0, float(clock()) - start_t), 4),
    }


__all__ = [
    'ACTION_KIND_EMPTY',
    'ACTION_KIND_ITEM',
    'ACTION_KIND_NAMES',
    'ACTION_KIND_OTHER',
    'ACTION_KIND_SPELL',
    'ALL_FOOD_ITEM_IDS',
    'ALL_WATER_ITEM_IDS',
    'CONJURE_MANA_GEM_RANKS',
    'CONJURE_MANA_GEM_SPELL_IDS',
    'CONJURE_MANA_GEM_SPELL_SET',
    'DUAL_REFRESHMENT_ITEM_IDS',
    'FROST_ARMOR_RANKS',
    'FROST_ARMOR_SPELL_IDS',
    'FROST_ARMOR_SPELL_SET',
    'ICE_ARMOR_RANKS',
    'ICE_ARMOR_SPELL_IDS',
    'ICE_ARMOR_SPELL_SET',
    'ICE_BARRIER_RANKS',
    'ICE_BARRIER_SPELL_IDS',
    'ICE_BARRIER_SPELL_SET',
    'KEY_SLOT_EXPECTATIONS',
    'MAGE_ARMOR_RANKS',
    'MAGE_ARMOR_SPELL_IDS',
    'MAGE_ARMOR_SPELL_SET',
    'MANA_GEM_ITEM_ORDER',
    'PROTECTED_COMBAT_SLOTS',
    'PROTECTED_COMBAT_SPELL_IDS',
    'SAFE_OVERWRITABLE_ITEM_IDS',
    'SAFE_OVERWRITABLE_SPELL_IDS',
    'SPELLBOOK_TAB_ARCANE',
    'SPELLBOOK_TAB_FIRE',
    'SPELLBOOK_TAB_FROST',
    'SlotExpectation',
    'V22_PROBE_SLOTS',
    'V22_PROBE_SLOTS_SET',
    'audit_observed_action_slots',
    'check_action_bar_alignment_safety',
    'check_slot_overwrite_safety',
    'collect_live_action_slot_snapshot',
    'execute_action_bar_alignment',
    'extract_probe_slot_from_state',
    'key_spec_to_action_slot',
    'load_action_bar_slot_expectations',
    'normalize_observed_action_slots',
    'normalize_slot_observation',
    'plan_action_bar_alignment',
]
