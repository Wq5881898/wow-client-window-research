"""HR-039 Three-Layer Declarative Composable Combat Rotation Resolver.

Composes runtime Frost Mage combat rotation settings purely from declarative
configuration with zero per-character or per-zone rotation code duplication:

  Layer 1: Global baseline (`scripts/wowclient/action_bar_profile.json`)
  Layer 2: Level-tier preset (`level_tier_presets` in profile JSON)
  Layer 3: Zone-profile declarative overrides (`field_sessions_v1.json['rotation_overrides']`
           plus legacy `action_bar_overrides` / `wand_finisher` / `wand_finisher_enabled`)
  Layer 4: Optional explicit runtime overrides dict (e.g. CLI flags)
  Gate:    Real-time `known_spells` telemetry gate (never activates unlearned spells
           even if character level reached the tier threshold before visiting a trainer)

Deep-merge order: Layer 1 -> Layer 2 -> Layer 3 -> Layer 4 -> known_spells gate.
"""
from __future__ import annotations

import copy
from dataclasses import fields as dataclass_fields
import json
from pathlib import Path
from typing import Any, Iterable

from .constants import (
    ActionBarConfig,
    DEFAULT_ACTION_BAR_PROFILE_PATH,
    SPELL_BLINK,
    SPELL_COLD_SNAP,
    SPELL_CONE_OF_COLD,
    SPELL_COUNTERSPELL,
    SPELL_EVOCATION,
    SPELL_FIRE_BLAST,
    SPELL_FROSTBOLT,
    SPELL_ICE_BARRIER,
    SPELL_ICE_BLOCK,
    SPELL_ICY_VEINS,
    SPELL_MAGE_ARMOR,
    SPELL_SUMMON_WATER_ELEMENTAL,
    parse_key_spec,
)
from .counterspell import CounterspellConfig
from .wand_finisher import WandFinisherConfig

DEFAULT_LEVEL_TIER_PRESETS: dict[str, dict[str, Any]] = {
    'lv1_4': {
        'min_level': 1,
        'max_level': 4,
        'wand_finisher': {'enabled': False},
        'icy_veins_enabled': False,
        'ice_barrier_enabled': False,
        'cold_snap_enabled': False,
        'ice_block_enabled': False,
        'counterspell_enabled': False,
        'fire_blast_shatter_combo_enabled': False,
        'fire_blast_weave_enabled': False,
        'brain_freeze_fireball_enabled': False,
        'cone_of_cold_single_target_enabled': False,
        'water_elemental_enabled': False,
        'deep_winter_enabled': False,
    },
    'lv5_19': {
        'min_level': 5,
        'max_level': 19,
        'wand_finisher': {
            'enabled': True,
            'max_shots': 2,
            'finish_extension_shots': 2,
            'auto_two_shot_threshold': True,
            'prefer_wand_over_fire_blast_in_two_shot': True,
        },
        'icy_veins_enabled': False,
        'ice_barrier_enabled': False,
        'cold_snap_enabled': False,
        'ice_block_enabled': False,
        'counterspell_enabled': False,
        'fire_blast_shatter_combo_enabled': False,
        'fire_blast_weave_enabled': False,
        'brain_freeze_fireball_enabled': False,
        'cone_of_cold_single_target_enabled': False,
        'water_elemental_enabled': False,
        'deep_winter_enabled': False,
    },
    'lv20_35': {
        'min_level': 20,
        'max_level': 35,
        'wand_finisher': {
            'enabled': True,
            'max_shots': 2,
            'finish_extension_shots': 2,
        },
        'icy_veins_enabled': True,
        'ice_barrier_enabled': False,
        'cold_snap_enabled': False,
        'ice_block_enabled': False,
        'counterspell_enabled': False,
        'fire_blast_shatter_combo_enabled': False,
        'fire_blast_weave_enabled': False,
        'brain_freeze_fireball_enabled': False,
        'cone_of_cold_single_target_enabled': False,
        'water_elemental_enabled': False,
        'deep_winter_enabled': False,
    },
    'lv36_39': {
        'min_level': 36,
        'max_level': 39,
        'wand_finisher': {
            'enabled': True,
            'max_shots': 2,
            'finish_extension_shots': 2,
        },
        'icy_veins_enabled': True,
        'ice_barrier_enabled': False,
        'cold_snap_enabled': True,
        'ice_block_enabled': False,
        'counterspell_enabled': False,
        'fire_blast_shatter_combo_enabled': True,
        'fire_blast_weave_enabled': False,
        'brain_freeze_fireball_enabled': False,
        'cone_of_cold_single_target_enabled': False,
        'water_elemental_enabled': False,
        'deep_winter_enabled': False,
    },
    'lv40_49': {
        'min_level': 40,
        'max_level': 49,
        'wand_finisher': {
            'enabled': True,
            'max_shots': 2,
            'finish_extension_shots': 2,
        },
        'icy_veins_enabled': True,
        'ice_barrier_enabled': True,
        'cold_snap_enabled': True,
        'ice_block_enabled': False,
        'counterspell_enabled': True,
        'fire_blast_shatter_combo_enabled': True,
        'fire_blast_weave_enabled': False,
        'brain_freeze_fireball_enabled': False,
        'cone_of_cold_single_target_enabled': False,
        'water_elemental_enabled': False,
        'deep_winter_enabled': False,
    },
    'lv50_60': {
        'min_level': 50,
        'max_level': 60,
        'wand_finisher': {
            'enabled': True,
            'max_shots': 2,
            'finish_extension_shots': 2,
        },
        'icy_veins_enabled': True,
        'ice_barrier_enabled': True,
        'cold_snap_enabled': True,
        'ice_block_enabled': False,
        'counterspell_enabled': True,
        'fire_blast_shatter_combo_enabled': True,
        'fire_blast_weave_enabled': False,
        'brain_freeze_fireball_enabled': True,
        'cone_of_cold_single_target_enabled': False,
        'water_elemental_enabled': True,
        'deep_winter_enabled': True,
    },
}

_BAR_BOOL_FIELDS: tuple[str, ...] = (
    'prefer_frostbolt',
    'cone_of_cold_single_target_enabled',
    'fire_blast_weave_enabled',
    'fire_blast_weave_require_close',
    'fire_blast_shatter_combo_enabled',
    'brain_freeze_fireball_enabled',
    'mana_gem_enabled',
    'mana_gem_emergency_only',
    'cold_snap_enabled',
    'cold_snap_require_both_cd',
    'water_elemental_enabled',
    'ice_block_enabled',
)

_BAR_INT_FIELDS: tuple[str, ...] = (
    'fire_blast_min_mana',
    'fire_blast_after_fireballs',
    'fire_blast_execute_hp_abs',
    'fire_blast_execute_min_casts',
    'fire_blast_weave_close_casts',
    'mana_gem_mp_pct',
    'mana_gem_min_deficit',
    'mana_gem_add_mp_pct',
    'mana_gem_add_mp_abs',
    'mana_gem_oom_mp_pct',
    'conjure_mana_gem_min_mana',
    'ice_barrier_min_mana',
    'ice_barrier_ooc_min_mana_pct',
    'ice_barrier_low_hp_pct',
    'cold_snap_emergency_hp_pct',
    'water_elemental_min_mana',
    'water_elemental_min_mana_pct',
    'ice_block_emergency_hp_pct',
    'mana_shield_hp_pct',
    'mana_shield_min_mana',
    'frost_armor_spell',
    'mage_armor_spell',
)

_BAR_FLOAT_FIELDS: tuple[str, ...] = (
    'fire_blast_cooldown_s',
    'fire_blast_execute_hp_pct',
    'brain_freeze_cooldown_s',
    'ice_barrier_cooldown_s',
    'icy_veins_cooldown_s',
    'cold_snap_cooldown_s',
    'water_elemental_cooldown_s',
    'ice_block_cooldown_s',
    'ice_block_max_hold_s',
    'mana_gem_cooldown_s',
)

_BAR_STR_FIELDS: tuple[str, ...] = (
    'spell_timing_profile',
    'armor_mode',
)

_TIER_META_KEYS: frozenset[str] = frozenset({'min_level', 'max_level', 'description'})

_LEGACY_ZONE_DIRECT_FLAGS: tuple[str, ...] = (
    'prefer_frostbolt',
    'cone_of_cold_single_target_enabled',
    'fire_blast_weave_enabled',
    'fire_blast_weave_require_close',
    'fire_blast_shatter_combo_enabled',
    'brain_freeze_fireball_enabled',
    'icy_veins_enabled',
    'ice_barrier_enabled',
    'cold_snap_enabled',
    'ice_block_enabled',
    'counterspell_enabled',
    'water_elemental_enabled',
    'deep_winter_enabled',
    'armor_mode',
)


def deep_merge_dicts(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Pure recursive dict merge (`patch` wins on conflicts; neither input is mutated)."""
    merged = copy.deepcopy(base) if isinstance(base, dict) else {}
    if not isinstance(patch, dict):
        return merged
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dicts(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def load_base_rotation_profile(profile_path: Path | str | None = None) -> dict[str, Any]:
    """Load raw Layer 1+2 JSON dict from `action_bar_profile.json`."""
    path = Path(profile_path) if profile_path is not None else DEFAULT_ACTION_BAR_PROFILE_PATH
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))


def _normalize_base_profile(base_profile: dict[str, Any] | Path | str | None) -> dict[str, Any]:
    if base_profile is None:
        return load_base_rotation_profile()
    if isinstance(base_profile, (Path, str)):
        return load_base_rotation_profile(base_profile)
    if isinstance(base_profile, dict):
        return copy.deepcopy(base_profile)
    raise TypeError(
        f'base_profile must be dict, Path, str, or None, got {type(base_profile).__name__}'
    )


def select_level_tier(
    level: int | None,
    level_tier_presets: dict[str, dict[str, Any]] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Match character `level` to a declared level tier preset (returns `(tier_name, preset)`)."""
    if level is None or isinstance(level, bool):
        return None, None
    lvl = int(level)
    if lvl <= 0:
        return None, None
    presets = level_tier_presets if isinstance(level_tier_presets, dict) and level_tier_presets else DEFAULT_LEVEL_TIER_PRESETS
    ordered: list[tuple[int, int, str, dict[str, Any]]] = []
    for name, spec in presets.items():
        if not isinstance(spec, dict):
            continue
        lo = int(spec.get('min_level', 1))
        hi = int(spec.get('max_level', 80))
        ordered.append((lo, hi, str(name), spec))
    if not ordered:
        return None, None
    ordered.sort(key=lambda item: (item[0], item[1]))
    for lo, hi, name, spec in ordered:
        if lo <= lvl <= hi:
            return name, spec
    if lvl < ordered[0][0]:
        return ordered[0][2], ordered[0][3]
    return ordered[-1][2], ordered[-1][3]


def _normalize_known_spells(known_spells: Iterable[int] | None) -> set[int] | None:
    if known_spells is None:
        return None
    out: set[int] = set()
    for raw in known_spells:
        if isinstance(raw, bool):
            continue
        try:
            out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _apply_layer_patch(state: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge a rotation layer dict into `state`, keeping shorthand aliases in sync."""
    if not isinstance(patch, dict) or not patch:
        return state
    clean = {k: v for k, v in patch.items() if k not in _TIER_META_KEYS}
    merged = deep_merge_dicts(state, clean)

    # Keep flat `wand_finisher_enabled` and `wand_finisher.enabled` synchronized.
    if 'wand_finisher_enabled' in clean and clean['wand_finisher_enabled'] is not None:
        wf = dict(merged.get('wand_finisher') or {})
        wf['enabled'] = bool(clean['wand_finisher_enabled'])
        merged['wand_finisher'] = wf
    elif isinstance(clean.get('wand_finisher'), dict) and 'enabled' in clean['wand_finisher']:
        merged['wand_finisher_enabled'] = bool(clean['wand_finisher']['enabled'])

    # Keep flat `counterspell_enabled` and `counterspell.enabled` synchronized.
    if 'counterspell_enabled' in clean and clean['counterspell_enabled'] is not None:
        cs = dict(merged.get('counterspell') or {})
        cs['enabled'] = bool(clean['counterspell_enabled'])
        merged['counterspell'] = cs
        merged['counterspell_enabled'] = bool(clean['counterspell_enabled'])
    elif isinstance(clean.get('counterspell'), dict) and 'enabled' in clean['counterspell']:
        merged['counterspell_enabled'] = bool(clean['counterspell']['enabled'])

    return merged


def _extract_zone_layer_patch(zone_profile: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    """Extract legacy zone overrides + canonical `rotation_overrides` from a field session profile.

    Returns `(legacy_patch, canonical_rotation_overrides, explicit_flag_keys)` where
    `explicit_flag_keys` tracks keys explicitly declared in `rotation_overrides` (so legacy
    `action_bar_overrides` key suppression cannot silently override explicit rotation flags
    or live `known_spells` activation).
    """
    if not isinstance(zone_profile, dict):
        return {}, {}, set()

    legacy: dict[str, Any] = {}
    legacy_keys: dict[str, Any] = {}

    raw_ab = zone_profile.get('action_bar_overrides')
    if isinstance(raw_ab, dict):
        for k, v in raw_ab.items():
            if str(k).endswith('_key'):
                legacy_keys[k] = v
            else:
                legacy[k] = v
    if legacy_keys:
        legacy['keys'] = legacy_keys

    for flag in _LEGACY_ZONE_DIRECT_FLAGS:
        if flag in zone_profile and zone_profile[flag] is not None:
            legacy[flag] = zone_profile[flag]

    if isinstance(zone_profile.get('wand_finisher'), dict):
        legacy['wand_finisher'] = copy.deepcopy(zone_profile['wand_finisher'])
    if 'wand_finisher_enabled' in zone_profile and zone_profile['wand_finisher_enabled'] is not None:
        legacy['wand_finisher_enabled'] = bool(zone_profile['wand_finisher_enabled'])

    if isinstance(zone_profile.get('counterspell'), dict):
        legacy['counterspell'] = copy.deepcopy(zone_profile['counterspell'])
    if 'counterspell_enabled' in zone_profile and zone_profile['counterspell_enabled'] is not None:
        legacy['counterspell_enabled'] = bool(zone_profile['counterspell_enabled'])

    raw_rot = zone_profile.get('rotation_overrides')
    canonical = copy.deepcopy(raw_rot) if isinstance(raw_rot, dict) else {}
    explicit_keys = set(canonical.keys())
    if isinstance(canonical.get('counterspell'), dict) and 'enabled' in canonical['counterspell']:
        explicit_keys.add('counterspell_enabled')
    if isinstance(canonical.get('wand_finisher'), dict) and 'enabled' in canonical['wand_finisher']:
        explicit_keys.add('wand_finisher_enabled')

    return legacy, canonical, explicit_keys


def _valid_combat_kite_field_names() -> set[str]:
    from .config import CombatKiteConfig
    return {f.name for f in dataclass_fields(CombatKiteConfig)}


def _is_none_key(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str) and val.strip().lower() in ('', 'none', 'null', 'off', 'disabled'):
        return True
    return False


def _parse_key_value(val: Any) -> Any:
    if _is_none_key(val):
        return None
    if isinstance(val, str):
        return parse_key_spec(val, default=None)
    return val


def resolve_combat_rotation_config(
    base_profile: dict[str, Any] | Path | str | None = None,
    *,
    level: int | None = None,
    known_spells: Iterable[int] | None = None,
    known_spells_partial: bool = False,
    zone_profile: dict[str, Any] | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure 3-layer declarative combat rotation resolver (HR-039).

    Args:
        base_profile: Layer 1+2 dict, JSON path, or `None` (loads `action_bar_profile.json`).
        level: Optional live character level (`1..80`). Selects Layer 2 tier preset when > 0.
        known_spells: Optional iterable of live Protocol v22 known spell IDs. When provided
            (not `None`), gates spells so unlearned abilities are never enabled prematurely.
        zone_profile: Optional field session profile dict (supports `rotation_overrides` as
            well as legacy `action_bar_overrides` / `wand_finisher` / `wand_finisher_enabled`).
        overrides: Optional explicit caller/CLI overrides merged last before `known_spells` gate.

    Returns:
        Structured dict with:
          - `resolved_tier`: matched tier name (`'lv1_4'`..`'lv50_60'`) or `None`
          - `level`: normalized `int | None`
          - `applied_layers`: ordered list of layers applied
          - `gated_unlearned_spells`: list of spells suppressed by live `known_spells`
          - `effective_flags`: resolved flat combat switch snapshot
          - `effective_bar`: `ActionBarConfig`
          - `effective_kite_kwargs`: dict of `CombatKiteConfig` kwargs
          - `effective_wand_cfg`: `WandFinisherConfig`
          - `effective_counterspell_cfg`: `CounterspellConfig`
          - `summary`: JSON-serializable audit summary for `report['field_session']['resolved_rotation']`
    """
    raw_base = _normalize_base_profile(base_profile)
    baseline_keys = dict(raw_base.get('keys') or {})
    tier_presets = raw_base.get('level_tier_presets')
    applied_layers: list[str] = ['layer1_global_baseline']

    # Layer 1: Global baseline
    base_state: dict[str, Any] = {
        'prefer_frostbolt': True,
        'cone_of_cold_single_target_enabled': False,
        'fire_blast_weave_enabled': False,
        'fire_blast_weave_require_close': True,
        'fire_blast_shatter_combo_enabled': True,
        'brain_freeze_fireball_enabled': False,
        'icy_veins_enabled': True,
        'ice_barrier_enabled': True,
        'cold_snap_enabled': False,
        'ice_block_enabled': False,
        'counterspell_enabled': True,
        'water_elemental_enabled': False,
        'deep_winter_enabled': False,
        'armor_mode': 'frost_armor',
        'wand_finisher': {},
        'counterspell': {},
        'keys': copy.deepcopy(baseline_keys),
    }
    l1_patch = {k: v for k, v in raw_base.items() if k != 'level_tier_presets'}
    merged = _apply_layer_patch(base_state, l1_patch)

    # Layer 2: Level-tier preset
    norm_level = (
        int(level)
        if (level is not None and not isinstance(level, bool) and int(level) > 0)
        else None
    )
    resolved_tier, tier_spec = select_level_tier(norm_level, tier_presets)
    if resolved_tier is not None and tier_spec is not None:
        merged = _apply_layer_patch(merged, tier_spec)
        applied_layers.append(f'layer2_level_tier:{resolved_tier}')

    # Layer 3: Zone-profile declarative overrides (legacy fields first, then `rotation_overrides`)
    legacy_zone_patch, canonical_zone_rot, explicit_zone_keys = _extract_zone_layer_patch(zone_profile)
    has_zone_layer = bool(legacy_zone_patch or canonical_zone_rot)
    if legacy_zone_patch:
        merged = _apply_layer_patch(merged, legacy_zone_patch)
    if canonical_zone_rot:
        merged = _apply_layer_patch(merged, canonical_zone_rot)
    if has_zone_layer:
        z_label = (
            str(zone_profile.get('name') or zone_profile.get('zone') or 'custom')
            if isinstance(zone_profile, dict)
            else 'custom'
        )
        applied_layers.append(f'layer3_zone_profile:{z_label}')

    # Layer 4: Explicit caller / CLI overrides
    explicit_override_keys: set[str] = set()
    if isinstance(overrides, dict) and overrides:
        merged = _apply_layer_patch(merged, overrides)
        explicit_override_keys.update(overrides.keys())
        if isinstance(overrides.get('counterspell'), dict) and 'enabled' in overrides['counterspell']:
            explicit_override_keys.add('counterspell_enabled')
        if isinstance(overrides.get('wand_finisher'), dict) and 'enabled' in overrides['wand_finisher']:
            explicit_override_keys.add('wand_finisher_enabled')
        applied_layers.append('layer4_overrides')

    # Ensure flat flags reflect final nested dicts
    wand_dict = dict(merged.get('wand_finisher') or {})
    if 'wand_finisher_enabled' in merged and merged['wand_finisher_enabled'] is not None:
        wand_dict['enabled'] = bool(merged['wand_finisher_enabled'])
    elif 'enabled' in wand_dict:
        merged['wand_finisher_enabled'] = bool(wand_dict['enabled'])
    else:
        wand_dict['enabled'] = False
        merged['wand_finisher_enabled'] = False

    cs_dict = dict(merged.get('counterspell') or {})
    if 'counterspell_enabled' in merged and merged['counterspell_enabled'] is not None:
        cs_dict['enabled'] = bool(merged['counterspell_enabled'])
    elif 'enabled' in cs_dict:
        merged['counterspell_enabled'] = bool(cs_dict['enabled'])
    else:
        cs_dict['enabled'] = True
        merged['counterspell_enabled'] = True

    keys_merged = dict(merged.get('keys') or {})
    # Support flat `*_key` overrides placed directly inside `rotation_overrides` or `overrides`.
    for src in (canonical_zone_rot, overrides if isinstance(overrides, dict) else {}):
        for k, v in src.items():
            if str(k).endswith('_key'):
                keys_merged[k] = v

    # When `level` and `known_spells` are both absent (pre-flight static check), if a legacy
    # `action_bar_overrides` disabled `icy_veins_key`/`ice_barrier_key`/`counterspell_key`
    # and no explicit `rotation_overrides` re-enabled the corresponding flag, reflect that in the flag.
    if norm_level is None and known_spells is None:
        if _is_none_key(keys_merged.get('icy_veins_key')) and 'icy_veins_enabled' not in (explicit_zone_keys | explicit_override_keys):
            merged['icy_veins_enabled'] = False
        if _is_none_key(keys_merged.get('ice_barrier_key')) and 'ice_barrier_enabled' not in (explicit_zone_keys | explicit_override_keys):
            merged['ice_barrier_enabled'] = False
        if _is_none_key(keys_merged.get('cold_snap_key')) and 'cold_snap_enabled' not in (explicit_zone_keys | explicit_override_keys):
            merged['cold_snap_enabled'] = False
        if _is_none_key(keys_merged.get('counterspell_key')) and 'counterspell_enabled' not in (explicit_zone_keys | explicit_override_keys):
            merged['counterspell_enabled'] = False
            cs_dict['enabled'] = False

    # Real-time `known_spells` gate (prevents activating unlearned spells after level-up before trainer).
    known_set = _normalize_known_spells(known_spells)
    gated_unlearned: list[str] = []
    if known_set is not None:
        applied_layers.append('known_spells_gate')

        def _restore_baseline_key(key_field: str) -> None:
            if _is_none_key(keys_merged.get(key_field)) and not _is_none_key(baseline_keys.get(key_field)):
                keys_merged[key_field] = baseline_keys[key_field]

        # Icy Veins (12472)
        if bool(merged.get('icy_veins_enabled', False)):
            if SPELL_ICY_VEINS not in known_set:
                merged['icy_veins_enabled'] = False
                keys_merged['icy_veins_key'] = None
                gated_unlearned.append('icy_veins')
            else:
                _restore_baseline_key('icy_veins_key')

        # Ice Barrier (11426)
        if bool(merged.get('ice_barrier_enabled', False)):
            if SPELL_ICE_BARRIER not in known_set:
                merged['ice_barrier_enabled'] = False
                keys_merged['ice_barrier_key'] = None
                gated_unlearned.append('ice_barrier')
            else:
                _restore_baseline_key('ice_barrier_key')

        # Cold Snap (11958)
        if bool(merged.get('cold_snap_enabled', False)):
            if SPELL_COLD_SNAP not in known_set:
                merged['cold_snap_enabled'] = False
                keys_merged['cold_snap_key'] = None
                gated_unlearned.append('cold_snap')
            else:
                _restore_baseline_key('cold_snap_key')

        # Counterspell (2139)
        if bool(cs_dict.get('enabled', False)):
            if SPELL_COUNTERSPELL not in known_set:
                merged['counterspell_enabled'] = False
                cs_dict['enabled'] = False
                keys_merged['counterspell_key'] = None
                gated_unlearned.append('counterspell')
            else:
                _restore_baseline_key('counterspell_key')

        # Cone of Cold single-target (120)
        if bool(merged.get('cone_of_cold_single_target_enabled', False)):
            if SPELL_CONE_OF_COLD not in known_set:
                merged['cone_of_cold_single_target_enabled'] = False
                gated_unlearned.append('cone_of_cold')
            else:
                _restore_baseline_key('cone_of_cold_key')

        # Fire Blast weave / shatter combo (2136)
        if (
            bool(merged.get('fire_blast_weave_enabled', False))
            or bool(merged.get('fire_blast_shatter_combo_enabled', False))
        ) and SPELL_FIRE_BLAST not in known_set:
            merged['fire_blast_weave_enabled'] = False
            merged['fire_blast_shatter_combo_enabled'] = False
            gated_unlearned.append('fire_blast')

        # Water Elemental (31687, Shift+3): strictly gated on known_spells when observable.
        # On live Protocol v22 `spell_bits` (16-bit partial mask), 31687 is unobservable, so
        # preserve the tier/profile enable flag and restore its bound key instead of falsely
        # suppressing it as unlearned.
        if bool(merged.get('water_elemental_enabled', False)):
            if SPELL_SUMMON_WATER_ELEMENTAL not in known_set and not known_spells_partial:
                merged['water_elemental_enabled'] = False
                keys_merged['water_elemental_key'] = None
                gated_unlearned.append('water_elemental')
            else:
                _restore_baseline_key('water_elemental_key')
        elif SPELL_SUMMON_WATER_ELEMENTAL not in known_set and not known_spells_partial:
            keys_merged['water_elemental_key'] = None

        # Ice Block (45438, Shift+4): keep key bound when learned (even if auto-trigger stays opt-in False),
        # and clear key/flag when unlearned.
        if SPELL_ICE_BLOCK in known_set:
            _restore_baseline_key('ice_block_key')
        else:
            if bool(merged.get('ice_block_enabled', False)):
                merged['ice_block_enabled'] = False
                gated_unlearned.append('ice_block')
            keys_merged['ice_block_key'] = None

        # Frostbolt preference (116) when live spells are reported without Frostbolt (e.g. Lv1-3)
        if bool(merged.get('prefer_frostbolt', True)) and known_set and SPELL_FROSTBOLT not in known_set:
            merged['prefer_frostbolt'] = False
            gated_unlearned.append('frostbolt')

        # Auto-restore general utility keys confirmed in known_spells (HR-033 Iron Law #2)
        for spell_id, key_field in (
            (SPELL_BLINK, 'blink_key'),
            (SPELL_EVOCATION, 'evocation_key'),
            (SPELL_CONE_OF_COLD, 'cone_of_cold_key'),
            (SPELL_MAGE_ARMOR, 'mage_armor_key'),
        ):
            if spell_id in known_set:
                _restore_baseline_key(key_field)

    # Synchronize disabled top-level spell switches onto keys so combat/rotation enforces them.
    if not bool(merged.get('icy_veins_enabled', False)):
        keys_merged['icy_veins_key'] = None
    elif _is_none_key(keys_merged.get('icy_veins_key')) and not _is_none_key(baseline_keys.get('icy_veins_key')):
        # Enabled by tier or explicit override -> restore baseline key
        if resolved_tier is not None or 'icy_veins_enabled' in (explicit_zone_keys | explicit_override_keys):
            keys_merged['icy_veins_key'] = baseline_keys['icy_veins_key']

    if not bool(merged.get('ice_barrier_enabled', False)):
        keys_merged['ice_barrier_key'] = None
    elif _is_none_key(keys_merged.get('ice_barrier_key')) and not _is_none_key(baseline_keys.get('ice_barrier_key')):
        if resolved_tier is not None or 'ice_barrier_enabled' in (explicit_zone_keys | explicit_override_keys):
            keys_merged['ice_barrier_key'] = baseline_keys['ice_barrier_key']

    if not bool(merged.get('cold_snap_enabled', False)):
        keys_merged['cold_snap_key'] = None
    elif _is_none_key(keys_merged.get('cold_snap_key')) and not _is_none_key(baseline_keys.get('cold_snap_key')):
        if resolved_tier is not None or 'cold_snap_enabled' in (explicit_zone_keys | explicit_override_keys):
            keys_merged['cold_snap_key'] = baseline_keys['cold_snap_key']

    if not bool(merged.get('water_elemental_enabled', False)):
        keys_merged['water_elemental_key'] = None
    elif _is_none_key(keys_merged.get('water_elemental_key')) and not _is_none_key(baseline_keys.get('water_elemental_key')):
        if resolved_tier is not None or 'water_elemental_enabled' in (explicit_zone_keys | explicit_override_keys):
            keys_merged['water_elemental_key'] = baseline_keys['water_elemental_key']

    if not bool(cs_dict.get('enabled', False)):
        keys_merged['counterspell_key'] = None
    elif _is_none_key(keys_merged.get('counterspell_key')) and not _is_none_key(baseline_keys.get('counterspell_key')):
        if resolved_tier is not None or 'counterspell_enabled' in (explicit_zone_keys | explicit_override_keys):
            keys_merged['counterspell_key'] = baseline_keys['counterspell_key']

    # Build ActionBarConfig
    valid_bar_fields = {f.name for f in dataclass_fields(ActionBarConfig)}
    bar_kwargs: dict[str, Any] = {}
    for bf in _BAR_BOOL_FIELDS:
        if bf in merged and merged[bf] is not None:
            bar_kwargs[bf] = bool(merged[bf])
    for inf in _BAR_INT_FIELDS:
        if inf in merged and merged[inf] is not None:
            bar_kwargs[inf] = int(merged[inf])
    for ff in _BAR_FLOAT_FIELDS:
        if ff in merged and merged[ff] is not None:
            bar_kwargs[ff] = float(merged[ff])
    for sf in _BAR_STR_FIELDS:
        if sf in merged and merged[sf] is not None:
            bar_kwargs[sf] = str(merged[sf])
    for k, v in keys_merged.items():
        if k in valid_bar_fields:
            bar_kwargs[k] = _parse_key_value(v)

    effective_bar = ActionBarConfig(**bar_kwargs)

    # Build WandFinisherConfig & CounterspellConfig
    effective_wand_cfg = WandFinisherConfig.from_dict(wand_dict)
    effective_counterspell_cfg = CounterspellConfig.from_dict(cs_dict)

    # Build CombatKiteConfig kwargs
    valid_kite_fields = _valid_combat_kite_field_names()
    effective_kite_kwargs: dict[str, Any] = {
        'fire_blast_weave_enabled': bool(effective_bar.fire_blast_weave_enabled),
        'fire_blast_shatter_combo_enabled': bool(effective_bar.fire_blast_shatter_combo_enabled),
    }
    for src in (
        merged.get('kite'),
        merged.get('combat_kite'),
        canonical_zone_rot,
        overrides if isinstance(overrides, dict) else None,
    ):
        if not isinstance(src, dict):
            continue
        for k, v in src.items():
            if k in valid_kite_fields and v is not None:
                if k in ('fire_blast_weave_enabled', 'fire_blast_shatter_combo_enabled'):
                    # Preserve post-known_spells-gate value!
                    continue
                effective_kite_kwargs[k] = v

    effective_flags: dict[str, Any] = {
        'prefer_frostbolt': bool(effective_bar.prefer_frostbolt),
        'armor_mode': str(effective_bar.armor_mode),
        'fire_blast_weave_enabled': bool(effective_bar.fire_blast_weave_enabled),
        'fire_blast_weave_require_close': bool(effective_bar.fire_blast_weave_require_close),
        'fire_blast_shatter_combo_enabled': bool(effective_bar.fire_blast_shatter_combo_enabled),
        'brain_freeze_fireball_enabled': (
            bool(effective_bar.brain_freeze_fireball_enabled)
            and (effective_bar.fireball_key is not None)
        ),
        'cone_of_cold_single_target_enabled': bool(effective_bar.cone_of_cold_single_target_enabled),
        'icy_veins_enabled': bool(merged.get('icy_veins_enabled', False)) and (effective_bar.icy_veins_key is not None),
        'icy_veins_cooldown_s': float(effective_bar.icy_veins_cooldown_s),
        'ice_barrier_enabled': bool(merged.get('ice_barrier_enabled', False)) and (effective_bar.ice_barrier_key is not None),
        'ice_barrier_cooldown_s': float(effective_bar.ice_barrier_cooldown_s),
        'cold_snap_enabled': bool(merged.get('cold_snap_enabled', False)) and (effective_bar.cold_snap_key is not None),
        'cold_snap_cooldown_s': float(effective_bar.cold_snap_cooldown_s),
        'ice_block_enabled': bool(merged.get('ice_block_enabled', False)) and (effective_bar.ice_block_key is not None),
        'ice_block_cooldown_s': float(effective_bar.ice_block_cooldown_s),
        'wand_finisher_enabled': bool(effective_wand_cfg.enabled),
        'counterspell_enabled': bool(effective_counterspell_cfg.enabled) and (effective_bar.counterspell_key is not None),
        'water_elemental_enabled': (
            bool(merged.get('water_elemental_enabled', False))
            and (effective_bar.water_elemental_key is not None)
        ),
        'water_elemental_cooldown_s': float(effective_bar.water_elemental_cooldown_s),
        'deep_winter_enabled': bool(merged.get('deep_winter_enabled', False)),
    }

    summary: dict[str, Any] = {
        'resolved_tier': resolved_tier,
        'level': norm_level,
        'applied_layers': list(applied_layers),
        'gated_unlearned_spells': list(gated_unlearned),
        'flags': dict(effective_flags),
        'wand_finisher': {
            'enabled': bool(effective_wand_cfg.enabled),
            'wand_key': effective_wand_cfg.wand_key,
            'max_shots': int(effective_wand_cfg.max_shots),
            'finish_extension_shots': int(effective_wand_cfg.finish_extension_shots),
            'target_hp_pct_max': float(effective_wand_cfg.target_hp_pct_max),
            'auto_two_shot_threshold': bool(effective_wand_cfg.auto_two_shot_threshold),
            'prefer_wand_over_fire_blast_in_two_shot': bool(
                effective_wand_cfg.prefer_wand_over_fire_blast_in_two_shot
            ),
        },
        'counterspell': {
            'enabled': bool(effective_counterspell_cfg.enabled),
            'cooldown_s': float(effective_counterspell_cfg.cooldown_s),
            'max_range_yd': float(effective_counterspell_cfg.max_range_yd),
        },
        'kite_kwargs': dict(effective_kite_kwargs),
        'keys_active': {
            'icy_veins_key': effective_bar.icy_veins_key is not None,
            'ice_barrier_key': effective_bar.ice_barrier_key is not None,
            'cold_snap_key': effective_bar.cold_snap_key is not None,
            'water_elemental_key': effective_bar.water_elemental_key is not None,
            'ice_block_key': effective_bar.ice_block_key is not None,
            'counterspell_key': effective_bar.counterspell_key is not None,
            'cone_of_cold_key': effective_bar.cone_of_cold_key is not None,
            'blink_key': effective_bar.blink_key is not None,
            'evocation_key': effective_bar.evocation_key is not None,
        },
    }

    return {
        'resolved_tier': resolved_tier,
        'level': norm_level,
        'applied_layers': applied_layers,
        'gated_unlearned_spells': gated_unlearned,
        'effective_flags': effective_flags,
        'effective_bar': effective_bar,
        'effective_kite_kwargs': effective_kite_kwargs,
        'effective_wand_cfg': effective_wand_cfg,
        'effective_counterspell_cfg': effective_counterspell_cfg,
        'summary': summary,
    }


__all__ = [
    'DEFAULT_LEVEL_TIER_PRESETS',
    'deep_merge_dicts',
    'load_base_rotation_profile',
    'select_level_tier',
    'resolve_combat_rotation_config',
]
