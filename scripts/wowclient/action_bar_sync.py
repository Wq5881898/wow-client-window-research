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

from .constants import DEFAULT_ACTION_BAR_PROFILE_PATH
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
_SLOT_AUDIT_ORDER: tuple[int, ...] = (67, 6, 62, 2, 5, DEFAULT_WATER_SLOT, DEFAULT_FOOD_SLOT)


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
            slot_results[slot] = {
                'slot': slot,
                'key': exp.key_label,
                'name': exp.name,
                'status': 'ok',
                'observed': (obs_kind, obs_id),
            }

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
    blocked_reason: str | None = None
    if st.get('dead'):
        blocked_reason = 'player_dead'
    elif st.get('combat'):
        blocked_reason = 'in_combat'
    elif st.get('cursor_busy'):
        blocked_reason = 'cursor_busy'
    elif _parse_int_safe(st.get('speed'), 0) > 0:
        blocked_reason = 'player_moving'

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
        safe_auto = bool(m.get('safe_auto_apply', False))
        requires_overwrite_confirm = (not safe_auto) and (not allow_overwrite_non_empty)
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
                'observed': (m.get('observed_kind', 0), m.get('observed_id', 0)),
                'safe_auto_apply': safe_auto or allow_overwrite_non_empty,
                'requires_overwrite_confirm': requires_overwrite_confirm,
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
                'observed': (m.get('observed_kind', 0), m.get('observed_id', 0)),
                'safe_auto_apply': safe_auto or allow_overwrite_non_empty,
                'requires_overwrite_confirm': requires_overwrite_confirm,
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
    'SPELLBOOK_TAB_ARCANE',
    'SPELLBOOK_TAB_FIRE',
    'SPELLBOOK_TAB_FROST',
    'SlotExpectation',
    'V22_PROBE_SLOTS',
    'V22_PROBE_SLOTS_SET',
    'audit_observed_action_slots',
    'collect_live_action_slot_snapshot',
    'extract_probe_slot_from_state',
    'key_spec_to_action_slot',
    'load_action_bar_slot_expectations',
    'normalize_observed_action_slots',
    'normalize_slot_observation',
    'plan_action_bar_alignment',
]
