"""Serializable bot policy configuration for rest, combat/kiting, and retreat behavior.

Designed so all runtime thresholds can be loaded from a JSON configuration file
(`--policy-config <path.json>`), overridden from CLI flags, or edited by a future GUI
without scattering hardcoded numeric constants across targeting/combat/patrol/navigation.
"""
from dataclasses import asdict, dataclass, field, fields, replace
import json
import math
from pathlib import Path
from typing import Optional

VALID_REST_SYNC_MODES = ('decoupled', 'sync_both', 'any_floor')
DEFAULT_MAX_TARGET_LEVEL_DELTA = 2

# Smooth piecewise-linear ordinary mob max HP ceiling indexed by player level (Lv1..Lv80),
# providing headroom for single ordinary mobs up to `player_level + 2` in WoW 3.3.5a WotLK
# while still filtering out high-HP elites/bosses even if classification telemetry lags.
_ORDINARY_MOB_MAX_HP_ANCHORS = (
    (1, 80),
    (10, 260),
    (15, 440),
    (20, 640),
    (24, 840),
    (30, 1200),
    (40, 2600),
    (50, 3600),
    (60, 4800),
    (70, 8600),
    (80, 15000),
)


def estimated_ordinary_mob_max_hp(player_lvl: int) -> int:
    """Return a smooth level-scaled ordinary mob HP cap for `player_lvl` (Lv1..Lv80+).

    Anchor guarantees:
      - Lv24 -> >= 820 (840, covering Wetlands Lv22..26 ordinary mobs 574..780 HP)
      - Lv30 -> >= 1,150 (1,200)
      - Lv40 -> >= 1,800 (1,900)
      - Smoothly monotonically increasing up through Lv80 (15,000).
    """
    lvl = int(player_lvl or 0)
    if lvl <= _ORDINARY_MOB_MAX_HP_ANCHORS[0][0]:
        return _ORDINARY_MOB_MAX_HP_ANCHORS[0][1]
    last_lvl, last_hp = _ORDINARY_MOB_MAX_HP_ANCHORS[-1]
    if lvl >= last_lvl:
        return last_hp + (lvl - last_lvl) * 600
    for (l0, h0), (l1, h1) in zip(_ORDINARY_MOB_MAX_HP_ANCHORS, _ORDINARY_MOB_MAX_HP_ANCHORS[1:]):
        if l0 <= lvl <= l1:
            t = (lvl - l0) / float(l1 - l0)
            return int(round(h0 + t * (h1 - h0)))
    return last_hp


def resolve_counterattack_max_hp(
    player_lvl: int,
    *,
    max_hp_cap: Optional[int] = None,
    target_max_hp: Optional[int] = None,
    combat_config: Optional['CombatKiteConfig'] = None,
) -> int:
    """Resolve effective counterattack HP cap from explicit override, config, TargetPolicy, and level scaling.

    Precedence:
      1. Explicit `max_hp_cap` argument (if not None)
      2. `combat_config.counterattack_max_hp` (if configured and not None)
      3. Automatic inheritance: `max(target_max_hp or 0, estimated_ordinary_mob_max_hp(player_lvl))`
    """
    if max_hp_cap is not None:
        return max(1, int(max_hp_cap))
    if combat_config is not None and combat_config.counterattack_max_hp is not None:
        return max(1, int(combat_config.counterattack_max_hp))
    scaled = estimated_ordinary_mob_max_hp(player_lvl)
    if target_max_hp is not None and int(target_max_hp) > 0:
        return max(int(target_max_hp), scaled)
    return scaled


def _clamp_int(val, lo, hi, name):
    try:
        iv = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} must be an integer, got {val!r}') from exc
    if iv < lo or iv > hi:
        raise ValueError(f'{name} must be in [{lo}, {hi}], got {iv}')
    return iv


def _clamp_float(val, lo, hi, name):
    try:
        fv = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} must be a float, got {val!r}') from exc
    if fv < lo or fv > hi:
        raise ValueError(f'{name} must be in [{lo}, {hi}], got {fv}')
    return fv


def _filter_known(cls, data):
    if not data:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{cls.__name__} expects a dict, got {type(data).__name__}')
    valid_names = {f.name for f in fields(cls)}
    return {k: v for k, v in data.items() if k in valid_names and v is not None}


def is_below_retreat_health(state, retreat_low_hp_pct=30):
    """True when player health is strictly below `retreat_low_hp_pct`% (or max_health <= 0)."""
    maximum = int(state.get('max_health') or 0)
    pct = int(retreat_low_hp_pct)
    return maximum <= 0 or int(state.get('health') or 0) * 100 < maximum * pct


@dataclass
class RestPolicyConfig:
    """Pull readiness & out-of-combat rest/recovery thresholds."""
    min_hp_pct: int = 85
    min_mana: int = 260
    min_mana_pct: int = 48
    target_hp_pct: int = 90
    target_mana_pct: int = 92
    rest_sync_mode: str = 'sync_both'
    any_floor_pct: int = 85
    any_floor_min_hp_pct: int = 40
    eat_when_sitting_hp_pct: int = 95
    hp_only_min_mp_pct: int = 48
    mp_trigger_pct: int = 48
    conjure_min_mana: int = 60
    buff_min_mana: int = 60
    post_conjure_rest_budget_s: float = 40.0
    redrink_debounce_s: float = 1.5
    max_drink_bottles: int = 4
    max_eat_items: int = 4

    def __post_init__(self):
        self.min_hp_pct = _clamp_int(self.min_hp_pct, 1, 100, 'min_hp_pct')
        self.min_mana = _clamp_int(self.min_mana, 0, 100000, 'min_mana')
        self.min_mana_pct = _clamp_int(self.min_mana_pct, 0, 100, 'min_mana_pct')
        self.target_hp_pct = _clamp_int(self.target_hp_pct, 1, 100, 'target_hp_pct')
        self.target_mana_pct = _clamp_int(self.target_mana_pct, 0, 100, 'target_mana_pct')
        if self.rest_sync_mode not in VALID_REST_SYNC_MODES:
            raise ValueError(
                f'rest_sync_mode must be one of {VALID_REST_SYNC_MODES}, got {self.rest_sync_mode!r}'
            )
        self.any_floor_pct = _clamp_int(self.any_floor_pct, 1, 100, 'any_floor_pct')
        self.any_floor_min_hp_pct = _clamp_int(self.any_floor_min_hp_pct, 1, 100, 'any_floor_min_hp_pct')
        self.eat_when_sitting_hp_pct = _clamp_int(self.eat_when_sitting_hp_pct, 1, 100, 'eat_when_sitting_hp_pct')
        self.hp_only_min_mp_pct = _clamp_int(self.hp_only_min_mp_pct, 0, 100, 'hp_only_min_mp_pct')
        self.mp_trigger_pct = _clamp_int(self.mp_trigger_pct, 0, 100, 'mp_trigger_pct')
        self.conjure_min_mana = _clamp_int(self.conjure_min_mana, 0, 100000, 'conjure_min_mana')
        self.buff_min_mana = _clamp_int(self.buff_min_mana, 0, 100000, 'buff_min_mana')
        self.post_conjure_rest_budget_s = _clamp_float(
            self.post_conjure_rest_budget_s, 1.0, 600.0, 'post_conjure_rest_budget_s'
        )
        self.redrink_debounce_s = _clamp_float(
            self.redrink_debounce_s, 0.0, 10.0, 'redrink_debounce_s'
        )
        self.max_drink_bottles = _clamp_int(self.max_drink_bottles, 1, 10, 'max_drink_bottles')
        self.max_eat_items = _clamp_int(self.max_eat_items, 1, 10, 'max_eat_items')

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        return cls(**_filter_known(cls, data))


@dataclass
class CombatKiteConfig:
    """ADD handling, 2-mob Nova+Blink kiting, second-mob execute, and counterattack/level-delta thresholds."""
    max_adds_to_fight: int = 2
    second_mob_engage_min_hp_pct: int = 60
    second_mob_engage_min_mana: int = 100
    second_mob_engage_min_mana_pct: int = 25
    second_mob_kite_skill_min_hp_pct: int = 40
    second_mob_execute_target_hp_pct: int = 35
    second_mob_execute_player_min_hp_pct: int = 30
    second_mob_execute_min_mana: int = 45
    kite_nova_enabled: bool = True
    kite_blink_enabled: bool = True
    enable_two_mob_kite: bool = True
    dense_mob_mode: bool = False
    three_add_nova_kill_one_then_retreat: bool = False
    three_add_max_attackers: int = 3
    three_add_min_hp_pct: int = 40
    three_add_min_mana: int = 180
    three_add_continue_if_healthy: bool = False
    three_add_continue_min_hp_pct: int = 70
    three_add_continue_min_mana_pct: int = 35
    kite_run_s: float = 0.55
    kite_fallback_run_s: float = 1.35
    two_mob_burst_extend_s: float = 12.0
    min_cast_mana: int = 25
    max_target_level_delta: int = DEFAULT_MAX_TARGET_LEVEL_DELTA
    ambush_max_target_level_delta: Optional[int] = None
    counterattack_max_hp: Optional[int] = None
    melee_pushback_nova_sidestep_enabled: bool = True
    melee_pushback_min_target_hp_pct: int = 35
    melee_pushback_sidestep_s: float = 0.78
    fire_blast_weave_enabled: bool = False
    fire_blast_shatter_combo_enabled: bool = True

    def __post_init__(self):
        self.max_adds_to_fight = _clamp_int(self.max_adds_to_fight, 1, 5, 'max_adds_to_fight')
        self.second_mob_engage_min_hp_pct = _clamp_int(
            self.second_mob_engage_min_hp_pct, 1, 100, 'second_mob_engage_min_hp_pct'
        )
        self.second_mob_engage_min_mana = _clamp_int(
            self.second_mob_engage_min_mana, 0, 100000, 'second_mob_engage_min_mana'
        )
        self.second_mob_engage_min_mana_pct = _clamp_int(
            self.second_mob_engage_min_mana_pct, 0, 100, 'second_mob_engage_min_mana_pct'
        )
        self.second_mob_kite_skill_min_hp_pct = _clamp_int(
            self.second_mob_kite_skill_min_hp_pct, 1, 100, 'second_mob_kite_skill_min_hp_pct'
        )
        self.second_mob_execute_target_hp_pct = _clamp_int(
            self.second_mob_execute_target_hp_pct, 1, 100, 'second_mob_execute_target_hp_pct'
        )
        self.second_mob_execute_player_min_hp_pct = _clamp_int(
            self.second_mob_execute_player_min_hp_pct, 1, 100, 'second_mob_execute_player_min_hp_pct'
        )
        self.second_mob_execute_min_mana = _clamp_int(
            self.second_mob_execute_min_mana, 0, 100000, 'second_mob_execute_min_mana'
        )
        self.kite_nova_enabled = bool(self.kite_nova_enabled)
        self.kite_blink_enabled = bool(self.kite_blink_enabled)
        self.enable_two_mob_kite = bool(self.enable_two_mob_kite)
        self.dense_mob_mode = bool(self.dense_mob_mode)
        self.three_add_nova_kill_one_then_retreat = bool(self.three_add_nova_kill_one_then_retreat)
        self.three_add_max_attackers = _clamp_int(
            self.three_add_max_attackers, 3, 5, 'three_add_max_attackers'
        )
        self.three_add_min_hp_pct = _clamp_int(
            self.three_add_min_hp_pct, 1, 100, 'three_add_min_hp_pct'
        )
        self.three_add_min_mana = _clamp_int(
            self.three_add_min_mana, 0, 100000, 'three_add_min_mana'
        )
        self.three_add_continue_if_healthy = bool(self.three_add_continue_if_healthy)
        self.three_add_continue_min_hp_pct = _clamp_int(
            self.three_add_continue_min_hp_pct, 1, 100, 'three_add_continue_min_hp_pct'
        )
        self.three_add_continue_min_mana_pct = _clamp_int(
            self.three_add_continue_min_mana_pct, 0, 100, 'three_add_continue_min_mana_pct'
        )
        self.kite_run_s = _clamp_float(self.kite_run_s, 0.0, 5.0, 'kite_run_s')
        self.kite_fallback_run_s = _clamp_float(self.kite_fallback_run_s, 0.0, 5.0, 'kite_fallback_run_s')
        self.two_mob_burst_extend_s = _clamp_float(
            self.two_mob_burst_extend_s, 0.0, 60.0, 'two_mob_burst_extend_s'
        )
        self.min_cast_mana = _clamp_int(self.min_cast_mana, 0, 10000, 'min_cast_mana')
        self.max_target_level_delta = _clamp_int(
            self.max_target_level_delta, 0, 10, 'max_target_level_delta'
        )
        if self.ambush_max_target_level_delta is not None:
            self.ambush_max_target_level_delta = _clamp_int(
                self.ambush_max_target_level_delta, 0, 10, 'ambush_max_target_level_delta'
            )
        if self.counterattack_max_hp is not None:
            self.counterattack_max_hp = _clamp_int(
                self.counterattack_max_hp, 1, 1000000, 'counterattack_max_hp'
            )
        self.melee_pushback_nova_sidestep_enabled = bool(self.melee_pushback_nova_sidestep_enabled)
        self.melee_pushback_min_target_hp_pct = _clamp_int(
            self.melee_pushback_min_target_hp_pct, 1, 99, 'melee_pushback_min_target_hp_pct'
        )
        self.melee_pushback_sidestep_s = _clamp_float(
            self.melee_pushback_sidestep_s, 0.1, 3.0, 'melee_pushback_sidestep_s'
        )
        self.fire_blast_weave_enabled = bool(self.fire_blast_weave_enabled)
        self.fire_blast_shatter_combo_enabled = bool(self.fire_blast_shatter_combo_enabled)

    def effective_ambush_level_delta(self) -> int:
        """Level delta ceiling for ambush/blocking counterattack (falls back to `max_target_level_delta`)."""
        if self.ambush_max_target_level_delta is not None:
            return int(self.ambush_max_target_level_delta)
        return int(self.max_target_level_delta)

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        return cls(**_filter_known(cls, data))


@dataclass
class RetreatPolicyConfig:
    """Emergency retreat thresholds and safe direction selection parameters."""
    retreat_low_hp_pct: int = 30
    avoid_forward_facing: bool = True
    prefer_cleared_trail: bool = True
    prefer_river_jump_max_dist: float = 0.0320
    river_escape_max_dist: float = 0.0550
    trail_min_dist: float = 0.0060
    trail_max_dist: float = 0.0900
    min_away_rad: float = 1.05
    max_turn_rad: float = math.pi / 2
    max_run_s: float = 35.0
    allow_nova: bool = True
    allow_blink: bool = True
    prefer_explicit_escape_anchor: bool = False
    escape_path_max_entry_dist_yd: float = 95.0
    escape_path_2d_fallback_max_dist_yd: float = 45.0
    escape_path_2d_fallback_max_turn_deg: float = 110.0

    def __post_init__(self):
        self.retreat_low_hp_pct = _clamp_int(self.retreat_low_hp_pct, 1, 99, 'retreat_low_hp_pct')
        self.avoid_forward_facing = bool(self.avoid_forward_facing)
        self.prefer_cleared_trail = bool(self.prefer_cleared_trail)
        self.prefer_river_jump_max_dist = _clamp_float(
            self.prefer_river_jump_max_dist, 0.0, 0.5, 'prefer_river_jump_max_dist'
        )
        self.river_escape_max_dist = _clamp_float(
            self.river_escape_max_dist, 0.0, 0.5, 'river_escape_max_dist'
        )
        self.trail_min_dist = _clamp_float(self.trail_min_dist, 0.0, 0.5, 'trail_min_dist')
        self.trail_max_dist = _clamp_float(self.trail_max_dist, 0.001, 1.0, 'trail_max_dist')
        self.min_away_rad = _clamp_float(self.min_away_rad, 0.0, math.pi, 'min_away_rad')
        self.max_turn_rad = _clamp_float(self.max_turn_rad, 0.1, math.pi, 'max_turn_rad')
        self.max_run_s = _clamp_float(self.max_run_s, 1.0, 120.0, 'max_run_s')
        self.allow_nova = bool(self.allow_nova)
        self.allow_blink = bool(self.allow_blink)
        self.prefer_explicit_escape_anchor = bool(self.prefer_explicit_escape_anchor)
        self.escape_path_max_entry_dist_yd = _clamp_float(
            self.escape_path_max_entry_dist_yd, 5.0, 500.0, 'escape_path_max_entry_dist_yd'
        )
        self.escape_path_2d_fallback_max_dist_yd = _clamp_float(
            self.escape_path_2d_fallback_max_dist_yd, 5.0, 200.0, 'escape_path_2d_fallback_max_dist_yd'
        )
        self.escape_path_2d_fallback_max_turn_deg = _clamp_float(
            self.escape_path_2d_fallback_max_turn_deg, 15.0, 180.0, 'escape_path_2d_fallback_max_turn_deg'
        )

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        return cls(**_filter_known(cls, data))


@dataclass
class PatrolPolicyConfig:
    """Patrol flank-scanning and corpse-looting budget thresholds."""
    cautious_scan_interval_s: float = 5.0
    cautious_scan_angle_rad: float = 0.96
    cautious_scan_alternating: bool = True
    cautious_scan_close_in_s: float = 2.2
    loot_budget_s: float = 2.0
    loot_screen_points: tuple = ()
    severe_hazard_durations_s: tuple = ()
    severe_hazard_radii_yd: tuple = ()

    def __post_init__(self):
        self.cautious_scan_interval_s = _clamp_float(
            self.cautious_scan_interval_s, 0.0, 120.0, 'cautious_scan_interval_s'
        )
        self.cautious_scan_angle_rad = _clamp_float(
            self.cautious_scan_angle_rad, 0.1, math.pi, 'cautious_scan_angle_rad'
        )
        self.cautious_scan_alternating = bool(self.cautious_scan_alternating)
        self.cautious_scan_close_in_s = _clamp_float(
            self.cautious_scan_close_in_s, 0.0, 10.0, 'cautious_scan_close_in_s'
        )
        self.loot_budget_s = _clamp_float(
            self.loot_budget_s, 0.5, 15.0, 'loot_budget_s'
        )
        normalized = []
        raw_pts = self.loot_screen_points or ()
        if not isinstance(raw_pts, (list, tuple)):
            raise ValueError(f'loot_screen_points must be a list/tuple of (x, y) pairs, got {type(raw_pts).__name__}')
        for idx, pt in enumerate(raw_pts):
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                raise ValueError(f'loot_screen_points[{idx}] must be a 2-tuple (x, y), got {pt!r}')
            sx = _clamp_int(pt[0], 0, 1920, f'loot_screen_points[{idx}].x')
            sy = _clamp_int(pt[1], 0, 1080, f'loot_screen_points[{idx}].y')
            if 637 <= sy <= 742:
                raise ValueError(
                    f'loot_screen_points[{idx}]=({sx}, {sy}) falls inside telemetry strip exclusion band (637 <= y <= 742)'
                )
            normalized.append((sx, sy))
        self.loot_screen_points = tuple(normalized)
        raw_sdurs = self.severe_hazard_durations_s or ()
        if not isinstance(raw_sdurs, (list, tuple)):
            raise ValueError(
                f'severe_hazard_durations_s must be a list/tuple of floats, got {type(raw_sdurs).__name__}'
            )
        self.severe_hazard_durations_s = tuple(
            _clamp_float(d, 5.0, 3600.0, f'severe_hazard_durations_s[{i}]')
            for i, d in enumerate(raw_sdurs)
        )
        raw_srads = self.severe_hazard_radii_yd or ()
        if not isinstance(raw_srads, (list, tuple)):
            raise ValueError(
                f'severe_hazard_radii_yd must be a list/tuple of floats, got {type(raw_srads).__name__}'
            )
        self.severe_hazard_radii_yd = tuple(
            _clamp_float(r, 1.0, 120.0, f'severe_hazard_radii_yd[{i}]')
            for i, r in enumerate(raw_srads)
        )

    def to_dict(self):
        data = asdict(self)
        data['loot_screen_points'] = [list(pt) for pt in self.loot_screen_points]
        data['severe_hazard_durations_s'] = list(self.severe_hazard_durations_s)
        data['severe_hazard_radii_yd'] = list(self.severe_hazard_radii_yd)
        return data

    @classmethod
    def from_dict(cls, data):
        return cls(**_filter_known(cls, data))


@dataclass
class BotPolicyConfig:
    """Top-level serializable policy bundle for rest, combat/kiting, retreat, and patrol."""
    rest: RestPolicyConfig = field(default_factory=RestPolicyConfig)
    combat: CombatKiteConfig = field(default_factory=CombatKiteConfig)
    retreat: RetreatPolicyConfig = field(default_factory=RetreatPolicyConfig)
    patrol: PatrolPolicyConfig = field(default_factory=PatrolPolicyConfig)

    @property
    def max_target_level_delta(self) -> int:
        return self.combat.max_target_level_delta

    @property
    def ambush_max_target_level_delta(self) -> Optional[int]:
        return self.combat.ambush_max_target_level_delta

    @property
    def counterattack_max_hp(self) -> Optional[int]:
        return self.combat.counterattack_max_hp

    def to_dict(self):
        return {
            'rest': self.rest.to_dict(),
            'combat': self.combat.to_dict(),
            'retreat': self.retreat.to_dict(),
            'patrol': self.patrol.to_dict(),
        }

    def to_json(self, *, indent=2):
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data):
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ValueError(f'BotPolicyConfig expects a dict, got {type(data).__name__}')
        # Support both nested {'rest': ..., 'combat': ..., 'retreat': ..., 'patrol': ...} and flat overrides.
        rest_raw = dict(_filter_known(RestPolicyConfig, data))
        if isinstance(data.get('rest'), dict):
            rest_raw.update(data['rest'])
        combat_raw = dict(_filter_known(CombatKiteConfig, data))
        if isinstance(data.get('combat'), dict):
            combat_raw.update(data['combat'])
        retreat_raw = dict(_filter_known(RetreatPolicyConfig, data))
        if isinstance(data.get('retreat'), dict):
            retreat_raw.update(data['retreat'])
        patrol_raw = dict(_filter_known(PatrolPolicyConfig, data))
        if isinstance(data.get('patrol'), dict):
            patrol_raw.update(data['patrol'])
        return cls(
            rest=RestPolicyConfig.from_dict(rest_raw),
            combat=CombatKiteConfig.from_dict(combat_raw),
            retreat=RetreatPolicyConfig.from_dict(retreat_raw),
            patrol=PatrolPolicyConfig.from_dict(patrol_raw),
        )

    @classmethod
    def from_json(cls, text):
        return cls.from_dict(json.loads(text))

    @classmethod
    def load_from_file(cls, path):
        p = Path(path)
        return cls.from_json(p.read_text(encoding='utf-8'))

    def save_to_file(self, path):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.to_json(indent=2) + '\n', encoding='utf-8')

    def with_overrides(self, *, rest=None, combat=None, retreat=None, patrol=None):
        """Return a copy with non-None nested overrides applied."""
        new_rest = replace(self.rest, **_filter_known(RestPolicyConfig, rest)) if rest else replace(self.rest)
        new_combat = replace(self.combat, **_filter_known(CombatKiteConfig, combat)) if combat else replace(self.combat)
        new_retreat = replace(self.retreat, **_filter_known(RetreatPolicyConfig, retreat)) if retreat else replace(self.retreat)
        new_patrol = replace(self.patrol, **_filter_known(PatrolPolicyConfig, patrol)) if patrol else replace(self.patrol)
        return BotPolicyConfig(rest=new_rest, combat=new_combat, retreat=new_retreat, patrol=new_patrol)


from .rotation_composer import (  # noqa: E402
    DEFAULT_LEVEL_TIER_PRESETS,
    deep_merge_dicts,
    load_base_rotation_profile,
    resolve_combat_rotation_config,
    select_level_tier,
)
