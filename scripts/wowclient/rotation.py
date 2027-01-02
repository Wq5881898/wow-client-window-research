"""Configurable, pluggable combat and escape skill module architecture.

Provides declarative skill specifications (`SkillSpec`), per-skill cooldown trackers
(`SkillCooldownTracker`, `BlinkTracker`), and hot-swappable ordered pipelines:
  - `CombatRotation`: ordered `CombatSkillModule` pipeline driving `engage_single_target`
    (e.g. `fire_blast` execute/weave + `frostbolt` / `fireball` + optional `frost_nova`).
  - `EscapePipeline`: phase-aware `EscapeSkillModule` pipeline driving `retreat_with_nova`
    (`pre_turn` Frost Nova -> aligned `post_turn` Blink -> `while_running` reactive Nova/Blink).

Skills can be enabled, disabled, reordered, or replaced via `ActionBarConfig`, CLI flags
(`--combat-skills`, `--escape-skills`), or registry hooks (`register_combat_skill`,
`register_escape_skill`) without modifying the core combat/escape state machines.
"""
from dataclasses import dataclass, field
import math
import time

from client_attacker_guard import below_retreat_health
from client_forward_escape import angle_error

from .constants import (
    ActionBarConfig,
    REASON_FACING,
    REASON_IN_PROGRESS,
    REASON_LINE_OF_SIGHT,
    REASON_NOT_READY,
    REASON_RANGE,
    SPELL_BLINK,
    SPELL_EVOCATION,
    SPELL_FIREBALL,
    SPELL_FIRE_BLAST,
    SPELL_FROSTBOLT,
    SPELL_FROST_NOVA,
    SPELL_ICE_BARRIER,
    SPELL_ICY_VEINS,
    SPELL_MANA_SHIELD,
)


@dataclass
class SkillSpec:
    """Declarative metadata and gating rules for a pluggable skill module."""
    name: str
    kind: str  # 'cast_target' | 'instant_target' | 'instant_self'
    key: int = None
    spell_id: int = 0
    slot: int = 0
    enabled: bool = True
    priority: int = 100
    cooldown_s: float = 0.0
    duration_s: float = 0.0
    gcd_s: float = 1.55
    min_mana: int = 25
    min_level: int = 0
    max_range_yd: float = 30.0
    min_primary_casts: int = 0
    min_target_hp_pct: float = 0.0
    min_target_hp_abs: int = 0
    execute_hp_pct: float = 0.0
    execute_hp_abs: int = 0
    execute_min_casts: int = 1
    weave_enabled: bool = False
    weave_close_casts: int = 0
    weave_require_close: bool = False
    shatter_combo_enabled: bool = True
    require_melee: bool = False
    require_aligned_heading: bool = False
    max_heading_err_rad: float = 0.26
    require_known_spell: bool = True
    range_retry_s: float = 1.4
    failed_backoff_s: float = 2.0


class SkillCooldownTracker:
    """Generic per-skill cooldown, retry backoff, and invocation counter tracker."""

    def __init__(self, cooldown_s=0.0):
        self.cooldown_s = float(cooldown_s)
        self.last_cast_mono = -1e9
        self.retry_after_mono = -1e9
        self.range_retry_after_mono = -1e9
        self.attempts = 0
        self.successes = 0

    def ready(self, state, now, *, min_mana=0, spell_id=0, require_known=False, min_level=0):
        if (now - self.last_cast_mono) < self.cooldown_s:
            return False
        if now < self.retry_after_mono or now < self.range_retry_after_mono:
            return False
        if state.get('dead') or state.get('chat_open') or state.get('game_menu'):
            return False
        if state.get('power', 0) < min_mana:
            return False
        lvl = int(state.get('level') or 0)
        if min_level > 0 and lvl > 0 and lvl < min_level:
            return False
        if require_known and spell_id:
            known = state.get('known_spells', ())
            if known and spell_id not in known:
                return False
        return True

    def record_success(self, now):
        self.attempts += 1
        self.successes += 1
        self.last_cast_mono = now
        self.retry_after_mono = -1e9
        self.range_retry_after_mono = -1e9

    def record_backoff(self, now, backoff_s):
        self.attempts += 1
        self.retry_after_mono = max(self.retry_after_mono, now + float(backoff_s))

    def record_range_backoff(self, now, backoff_s):
        self.attempts += 1
        self.range_retry_after_mono = max(self.range_retry_after_mono, now + float(backoff_s))


class BlinkTracker(SkillCooldownTracker):
    """Tracks Blink (spell 1953, 15s CD) across escapes within a session."""

    def __init__(self, cooldown_s=15.5):
        super().__init__(cooldown_s=cooldown_s)


class IcyVeinsTracker(SkillCooldownTracker):
    """Tracks Icy Veins (spell 12472, 180s CD, 20s haste window) across fights within a session."""

    def __init__(self, cooldown_s=180.0, duration_s=20.0):
        super().__init__(cooldown_s=cooldown_s)
        self.duration_s = float(duration_s)
        self.active_until_mono = -1e9

    def record_success(self, now):
        super().record_success(now)
        self.active_until_mono = now + self.duration_s

    def is_active(self, state, now):
        if state and state.get('icy_veins'):
            return True
        return now < self.active_until_mono


class EvocationTracker(SkillCooldownTracker):
    """Tracks Evocation (spell 12051, 240s CD) across out-of-combat rests within a session."""

    def __init__(self, cooldown_s=240.0):
        super().__init__(cooldown_s=cooldown_s)


def parse_skill_names(spec):
    """Parse a comma-separated skill string or iterable into canonical lowercase names.

    Returns `None` when `spec is None` (meaning: use profile/ActionBarConfig defaults).
    Returns an empty tuple `()` when `spec` is `'none'` or `''` (meaning: all disabled).
    """
    if spec is None:
        return None
    if isinstance(spec, str):
        raw = spec.strip()
        if not raw or raw.lower() == 'none':
            return ()
        items = [part.strip().lower() for part in raw.split(',') if part.strip()]
        return tuple(items)
    return tuple(str(x).strip().lower() for x in spec if str(x).strip())


# Universal target-facing search geometry (degrees / radians):
#   - At most one quick 180 deg opposite flip, then precision 3x120 deg triad sweep
#     (60 deg overlap per 180 deg WoW front spell cone) — never repeated 180 deg flips.
TRIAD_FACING_OFFSETS = (120, 240, 360)
OPPOSITE_THEN_TRIAD = (180, 120, 240)
TARGET_FACING_TRIAD_STEP_DEG = 120


def next_target_facing_step_deg(retry_index, *, opposite_turns_done=0):
    """Return the universal next relative turn angle (degrees) when searching for a target mob.

    - Performs at most a quick 180 deg opposite check if none has been done yet (`retry_index <= 1`
      and `opposite_turns_done == 0`);
    - Once opposite check(s) have already been tried (`opposite_turns_done >= 1` or `retry_index >= 2`),
      switches permanently to precision 120 deg steps (3x120 deg triad sweep).
    """
    if int(opposite_turns_done or 0) >= 1 or int(retry_index or 0) >= 2:
        return TARGET_FACING_TRIAD_STEP_DEG
    return 180


@dataclass
class CombatContext:
    """Mutable per-fight execution state shared across pluggable combat modules."""
    guid: str
    start_hp: int
    deadline: float
    finish_deadline: float = None
    observed_hit: int = 0
    ema_frostbolt_dmg: float = 0.0
    hit_at: float = 0.0
    last_target_hp: int = 0
    turns_used: int = 0
    not_ready_retries: int = 0
    precast_gate_retries: int = 0
    in_progress_fast_retries: int = 0
    oor_cast_retries: int = 0
    spell_failed_retries: int = 0
    facing_retries: int = 0
    los_retries: int = 0
    backstep_separations: int = 0
    error_0_retries: int = 0
    error_4_retries: int = 0
    timeout_retries: int = 0
    last_error_reason: int = 0
    multi_harvest_used: bool = False
    two_mob_kite_used: bool = False
    last_fb_oor_primary_casts: int = -999
    wand_projectile_settle_limit: int = 0
    projectile_settle_pending: bool = False
    last_primary_cast_finished_mono: float = 0.0
    last_primary_cast_spell: str = ''
    wand_finisher_config: object = None
    wand_shots_used: int = 0
    observed_wand_dmg: float = None
    wand_single_mob_eligible: bool = False
    cast_timer: object = None
    casts: list = field(default_factory=list)
    facing_turns: list = field(default_factory=list)
    cooldowns: dict = field(default_factory=dict)
    skill_counts: dict = field(default_factory=lambda: dict(
        frostbolt_started=0,
        fireball_started=0,
        icy_veins_attempts=0,
        icy_veins_succeeded=0,
        ice_barrier_attempts=0,
        ice_barrier_succeeded=0,
        fire_blast_attempts=0,
        fire_blast_succeeded=0,
        fire_blast_executes=0,
        fire_blast_shatter_combos=0,
        fire_blast_out_of_range=0,
        fire_blast_target_gone=0,
        brain_freeze_fireball_attempts=0,
        brain_freeze_fireball_succeeded=0,
        water_elemental_attempts=0,
        water_elemental_succeeded=0,
        ice_block_attempts=0,
        ice_block_succeeded=0,
        frost_nova_attempts=0,
        frost_nova_succeeded=0,
        overkill_waits=0,
        overkill_kills_saved=0,
        wand_projectile_waits=0,
        wand_projectile_kills_saved=0,
        counterspell_attempts=0,
        counterspell_succeeded=0,
        counterspell_close_steps=0,
        multi_harvest_attempts=0,
        multi_harvest_kills=0,
        two_mob_kite_attempts=0,
        two_mob_kite_succeeded=0,
        two_mob_primary_kills=0,
        three_add_kite_attempts=0,
        three_add_kite_succeeded=0,
        three_add_primary_kills=0,
        three_add_abort_low_hp=0,
        second_mob_kites=0,
        second_mob_blink_kites=0,
        second_mob_execute_commits=0,
        kite_blink_attempts=0,
        kite_blink_succeeded=0,
        pushback_nova_attempts=0,
        pushback_nova_succeeded=0,
        pushback_sidestep_attempts=0,
        pushback_sidestep_succeeded=0,
        in_progress_fast_retries=0,
        cast_spell_failed_retries=0,
        cast_facing_retries=0,
        cast_error_0_retries=0,
        cast_error_4_retries=0,
        cast_timeout_retries=0,
        out_of_range_recoveries=0,
        out_of_range_close_steps=0,
        combat_frame_read_retries=0,
        combat_frame_read_recoveries=0,
        combat_frame_read_failures=0,
    ))

    def record_damage_sample(self, delta_hp):
        """Update `observed_hit` and non-crit sliding EMA of primary spell damage."""
        dmg = int(delta_hp or 0)
        if dmg <= 0:
            return
        self.observed_hit = dmg
        if self.ema_frostbolt_dmg <= 0.0:
            self.ema_frostbolt_dmg = float(dmg)
        elif dmg < self.ema_frostbolt_dmg * 0.72:
            # First observed sample was likely a crit; snap EMA down to real non-crit hit.
            self.ema_frostbolt_dmg = float(dmg)
        elif dmg <= self.ema_frostbolt_dmg * 1.40:
            # Ignore crits (>1.40x EMA) so overkill_limit stays calibrated to non-crit average.
            self.ema_frostbolt_dmg = 0.70 * self.ema_frostbolt_dmg + 0.30 * float(dmg)

    def dynamic_overkill_limit(self):
        """Return dynamic overkill threshold (`ema_frostbolt_dmg * 0.85`, no 115 HP cap)."""
        if self.ema_frostbolt_dmg > 0.0:
            return int(round(self.ema_frostbolt_dmg * 0.85))
        if self.observed_hit > 0:
            return int(round(self.observed_hit * 0.85))
        return 0

    def primary_casts_started(self):
        return sum(
            1 for c in self.casts
            if c.get('spell') not in ('icy_veins', 'brain_freeze_fireball', 'fire_blast', 'frost_nova')
            and c.get('result') == 'started'
        )

    def tracker_for(self, name, cooldown_s, *, tracker_cls=SkillCooldownTracker, **kwargs):
        tr = self.cooldowns.get(name)
        if tr is None:
            tr = tracker_cls(cooldown_s=cooldown_s, **kwargs)
            self.cooldowns[name] = tr
        return tr

    def icy_veins_active(self, state, now):
        if state and state.get('icy_veins'):
            return True
        tr = self.cooldowns.get('icy_veins')
        if tr is not None:
            is_act = getattr(tr, 'is_active', None)
            if callable(is_act):
                return bool(is_act(state, now))
            return now < getattr(tr, 'active_until_mono', -1e9)
        return False


class CombatSkillModule:
    """Base interface for pluggable combat rotation skills."""

    def __init__(self, spec):
        self.spec = spec

    @property
    def name(self):
        return self.spec.name

    @property
    def enabled(self):
        return bool(self.spec.enabled)

    def can_trigger(self, state, ctx, now):
        return False

    def execute(self, state, ctx, executors):
        return 'fallthrough', state


class IcyVeinsCombatSkill(CombatSkillModule):
    """Instant 0-GCD +20% spell haste buff (spell 12472, 180s CD, 20s duration).

    Only triggers after at least one primary cast has started (`casts_started >= 1`),
    combat is confirmed (`state['combat'] == True`), and the live target still has
    `>= 50%` HP (`>= max(0.50, min_target_hp_pct)` and `>= min_target_hp_abs`),
    preventing wasted 3-minute cooldowns on `cast_precast_gate` / out-of-range pulls.
    Returns `'fallthrough'` so the same `CombatRotation.step()` tick immediately casts
    the next Frostbolt with +20% haste.
    """

    def can_trigger(self, state, ctx, now):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return False
        tr = ctx.tracker_for(
            sp.name,
            sp.cooldown_s,
            tracker_cls=IcyVeinsTracker,
            duration_s=sp.duration_s or 20.0,
        )
        if state.get('icy_veins') or state.get('casting'):
            return False
        min_casts = max(1, int(sp.min_primary_casts or 0))
        if ctx.primary_casts_started() < min_casts:
            return False
        if not state.get('combat'):
            return False
        if not state.get('target_exists') or state.get('target_dead'):
            return False
        if getattr(tr, 'is_active', None) and tr.is_active(state, now):
            return False
        if not tr.ready(
            state,
            now,
            min_mana=sp.min_mana,
            spell_id=sp.spell_id,
            require_known=sp.require_known_spell,
            min_level=sp.min_level,
        ):
            return False
        t_hp = int(state.get('target_health') or 0)
        t_max = int(state.get('target_max_health') or 0)
        if t_hp <= 0:
            return False
        if sp.min_target_hp_abs > 0 and t_hp < int(sp.min_target_hp_abs):
            return False
        min_hp_pct = max(0.50, float(sp.min_target_hp_pct or 0.0))
        if t_max > 0 and (float(t_hp) / float(t_max)) < min_hp_pct:
            return False
        return True

    def execute(self, state, ctx, executors):
        sp = self.spec
        clock = executors['clock']
        can_act = executors['can_act']
        iv_exec = executors.get('icy_veins')
        if iv_exec is None or not self.can_trigger(state, ctx, clock()) or not can_act(state):
            return 'fallthrough', state

        tr = ctx.tracker_for(
            sp.name,
            sp.cooldown_s,
            tracker_cls=IcyVeinsTracker,
            duration_s=sp.duration_s or 20.0,
        )
        iv_res, iv_state = iv_exec(state, sp)
        ctx.skill_counts['icy_veins_attempts'] += 1
        ctx.casts.append(dict(
            spell='icy_veins',
            result=iv_res,
            event_spell=iv_state.get('event_spell', 0),
            event_kind=iv_state.get('event_kind', 0),
        ))
        if iv_res == 'succeeded':
            tr.record_success(clock())
            ctx.skill_counts['icy_veins_succeeded'] += 1
            return 'fallthrough', iv_state
        if iv_res == 'player_dead':
            return 'break:player_dead', iv_state
        if iv_res == 'cooldown':
            tr.record_backoff(clock(), max(15.0, sp.failed_backoff_s))
            return 'fallthrough', iv_state
        tr.record_backoff(clock(), sp.failed_backoff_s)
        return 'fallthrough', iv_state


class FireBlastCombatSkill(CombatSkillModule):
    """Instant 20yd Fire Blast module with low-HP execute, Shatter combo, and opt-in weave.

    Triggers in prioritized modes (Scheme B default: `weave_enabled=False`):
      1. `execute`: Target is low HP (`<= execute_hp_pct` or `<= max(execute_hp_abs, observed_hit)`
         or confirmed <=20yd mid-low HP) and above the 2-shot 0-mana wand band -> instant kill
         without starting a slow 2.5s Frostbolt/Fireball cast.
      2. `shatter_combo`: Target is frozen (`target_frozen` or `fingers_of_frost`) within 20yd
         after at least 1 primary cast -> instant Fire Blast double-dips +50% Shatter crit.
      3. `weave` (opt-in via `weave_enabled=True`): Non-execute, non-shatter mid-fight weave
         after `min_primary_casts` primary casts. Disabled by default to preserve mana and
         Frostbolt chill/Frostbite procs.
    """

    def trigger_mode(self, state, ctx, now):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return None
        if state.get('casting'):
            return None
        if state.get('power', 0) < sp.min_mana:
            return None
        tr = ctx.tracker_for(sp.name, sp.cooldown_s)
        if not tr.ready(state, now, min_mana=sp.min_mana, spell_id=sp.spell_id, require_known=False):
            return None
        # Protocol v20 exact 20yd Fire Blast range check (`IsSpellInRange`):
        # 0 = definitely out of range -> skip immediately (zero wasted blind OOR probes!).
        fb_range_v20 = state.get('fire_blast_in_range')
        if fb_range_v20 == 0:
            return None
        # WoW 3.3.5a probe lacks UnitDistance and encodes unknown distance as 0.0 or a
        # uint16/10 sentinel (~6552.6 / 6553.5 yd). Only skip when a real finite yard
        # distance (< 1000 yd) exceeds max_range_yd.
        dist = state.get('target_distance', 0) or 0
        if 0 < dist < 1000.0 and dist > sp.max_range_yd:
            return None

        primary_n = ctx.primary_casts_started()
        t_hp = int(state.get('target_health') or 0)
        t_max = int(state.get('target_max_health') or 0)
        # Mana-saving wand synergy: when single-mob, healthy player, and target HP is
        # already within 2-shot wand execute range (`prefer_wand_over_fire_blast_in_two_shot`),
        # defer 200+ mana Fire Blast so 0-mana Wand Shoot finishes the kill; reserve Fire Blast
        # for higher-HP executes (> 2*est_shot) or shatter combos.
        w_cfg = getattr(ctx, 'wand_finisher_config', None)
        if (
            w_cfg is not None
            and getattr(w_cfg, 'prefer_wand_over_fire_blast_in_two_shot', False)
            and getattr(ctx, 'wand_single_mob_eligible', False)
        ):
            from .wand_finisher import should_defer_fire_blast_for_wand

            if should_defer_fire_blast_for_wand(
                state,
                w_cfg,
                attacker_count=1,
                shots_used=int(getattr(ctx, 'wand_shots_used', 0) or 0),
                observed_wand_dmg=getattr(ctx, 'observed_wand_dmg', None),
            ):
                return None
        took_hit = state.get('health', 0) < ctx.start_hp
        known_close = (fb_range_v20 == 1) or (0 < dist < 1000.0 and dist <= sp.max_range_yd)
        engaged = (
            primary_n >= sp.execute_min_casts
            or took_hit
            or known_close
            or (sp.execute_min_casts <= 0 and state.get('combat'))
        )
        if engaged and t_hp > 0:
            hp_pct = (float(t_hp) / float(t_max)) if t_max > 0 else 1.0
            low_pct = sp.execute_hp_pct > 0 and t_max > 0 and hp_pct <= sp.execute_hp_pct
            low_abs = sp.execute_hp_abs > 0 and t_hp <= int(sp.execute_hp_abs) and hp_pct <= 0.40
            low_one_hit = ctx.observed_hit > 0 and t_hp <= int(ctx.observed_hit) and hp_pct <= 0.30
            # Mid-low HP instant execute when target is confirmed within 20yd Fire Blast range.
            mid_low_close = bool(
                known_close
                and (
                    (t_max > 0 and hp_pct <= 0.35)
                    or (ctx.ema_frostbolt_dmg > 0.0 and t_hp <= int(round(ctx.ema_frostbolt_dmg * 1.15)) and hp_pct <= 0.40)
                )
            )
            if low_pct or low_abs or low_one_hit or mid_low_close:
                return 'execute'

        # Shatter double-crit combo: immediately follow a completed Frostbolt with instant
        # Fire Blast while target is frozen or Fingers of Frost is active (both spells get +50% crit).
        if (sp.shatter_combo_enabled
                and primary_n >= 1
                and t_hp > 0
                and (known_close or took_hit)
                and (state.get('target_frozen') or state.get('fingers_of_frost'))):
            return 'shatter_combo'

        if sp.weave_enabled and primary_n >= max(0, int(sp.min_primary_casts)):
            # Opt-in non-execute, non-shatter mid-fight weave (disabled by default under Scheme B).
            # Suppress blind weave probes while a chilled 30yd pull hasn't closed to <=20yd yet:
            # when weave_require_close is enabled, require explicit close-range confirmation
            # (`took_hit` or `known_close`); execute mode above still harvests low-HP targets.
            if not took_hit and not known_close:
                if sp.weave_require_close:
                    return None
                if sp.weave_close_casts > 0 and primary_n < int(sp.weave_close_casts):
                    return None
                if sp.min_primary_casts >= 3 and ctx.icy_veins_active(state, now) and primary_n < int(sp.min_primary_casts) + 1:
                    return None
                if ctx.last_fb_oor_primary_casts >= 0 and primary_n < ctx.last_fb_oor_primary_casts + 2:
                    return None
            return 'weave'
        return None

    def can_trigger(self, state, ctx, now):
        return self.trigger_mode(state, ctx, now) is not None

    def execute(self, state, ctx, executors):
        sp = self.spec
        clock = executors['clock']
        sleep = executors['sleep']
        read = executors['read']
        running = executors['running']
        multiple = executors['multiple']
        can_act = executors['can_act']

        now = clock()
        mode = self.trigger_mode(state, ctx, now)
        if mode is None or not can_act(state):
            return 'fallthrough', state

        tr = ctx.tracker_for(sp.name, sp.cooldown_s)
        fb_started = clock()
        fb_res, fb_state = executors['fire_blast'](state, sp)
        ctx.skill_counts['fire_blast_attempts'] += 1
        ctx.casts.append(dict(
            spell='fire_blast',
            mode=mode,
            result=fb_res,
            event_spell=fb_state.get('event_spell', 0),
            event_kind=fb_state.get('event_kind', 0),
        ))
        state = fb_state
        if fb_res == 'succeeded':
            tr.record_success(clock())
            ctx.skill_counts['fire_blast_succeeded'] += 1
            if mode == 'execute':
                ctx.skill_counts['fire_blast_executes'] += 1
            elif mode == 'shatter_combo':
                ctx.skill_counts['fire_blast_shatter_combos'] = ctx.skill_counts.get('fire_blast_shatter_combos', 0) + 1
            iv_active = ctx.icy_veins_active(state, fb_started)
            eff_gcd_s = min(sp.gcd_s, round(sp.gcd_s / 1.2, 2)) if iv_active else sp.gcd_s
            gcd_until = fb_started + eff_gcd_s
            saw_gcd_nonzero = int(state.get('gcd_remaining_ms') or 0) > 0
            retreat_check = executors.get('below_retreat_health') or below_retreat_health

            def _fb_stop(t):
                return bool(
                    t['dead'] or not running() or multiple(t, ctx.guid)
                    or retreat_check(t)
                    or t['target_guid'] != ctx.guid or t['target_dead']
                    or not t['combat']
                )

            polled_post_fb = False
            if not _fb_stop(state):
                while clock() < gcd_until:
                    t = read()
                    state = t
                    polled_post_fb = True
                    if _fb_stop(t):
                        break
                    gcd_rem = int(t.get('gcd_remaining_ms') or 0)
                    if gcd_rem > 0:
                        saw_gcd_nonzero = True
                    lead_ms = ctx.cast_timer.lead_ms if ctx.cast_timer is not None else 25.0
                    if saw_gcd_nonzero and gcd_rem <= lead_ms:
                        break
                    sleep(0.015 if (gcd_until - clock()) <= 0.20 else 0.035)
                if not polled_post_fb and not _fb_stop(state):
                    state = read()
            # Sync last_target_hp after Fire Blast damage/resist/heal so the top-of-loop
            # primary-damage tracker never mistakes a partial-resist Fire Blast for a Frostbolt
            # hit (corrupting ema_frostbolt_dmg), and stays calibrated if the target healed.
            if (isinstance(state, dict)
                    and not state.get('dead')
                    and not state.get('target_dead')
                    and state.get('target_guid') == ctx.guid):
                post_hp = int(state.get('target_health') or 0)
                if post_hp > 0:
                    if post_hp < ctx.last_target_hp:
                        ctx.hit_at = clock()
                        if ctx.observed_hit <= 0:
                            ctx.observed_hit = ctx.last_target_hp - post_hp
                    ctx.last_target_hp = post_hp
            return 'continue', state
        if fb_res == 'out_of_range':
            ctx.skill_counts['fire_blast_out_of_range'] += 1
            ctx.last_fb_oor_primary_casts = ctx.primary_casts_started()
            tr.record_range_backoff(clock(), sp.range_retry_s)
            return 'fallthrough', state
        if fb_res == 'facing':
            tr.record_range_backoff(clock(), 0.4)
            return 'fallthrough', state
        if fb_res == 'cooldown':
            tr.record_backoff(clock(), sp.failed_backoff_s)
            return 'fallthrough', state
        if fb_res == 'unconfirmed':
            tr.record_range_backoff(clock(), min(1.0, sp.range_retry_s))
            return 'fallthrough', state
        if fb_res == 'target_gone':
            ctx.skill_counts['fire_blast_target_gone'] += 1
            return 'continue', state
        if fb_res == 'player_dead':
            return 'break:player_dead', state
        return 'fallthrough', state


class BrainFreezeFireballCombatSkill(CombatSkillModule):
    """Instant 0-mana Fireball proc triggered by Brain Freeze (57761, Lv58+ talent).

    Reuses `bar.fireball_key` (SSOT from `action_bar_profile.json`) and strictly gates on:
      - `brain_freeze_fireball_enabled` (True in `lv50_60` tier) and `fireball_key` bound;
      - live `state.get('brain_freeze') == True`;
      - player alive, not casting, no chat/menu, not in low-HP retreat;
      - target alive, attackable, matching `ctx.guid`, and in spell range (`spell_range != 0`);
      - per-skill anti-spam cooldown tracker (`brain_freeze_cooldown_s`, default `2.0s`)
        so telemetry frame lag never causes double-tapping a slow 3.0s normal Fireball!
    """

    def can_trigger(self, state, ctx, now):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return False
        if not state.get('brain_freeze'):
            return False
        if (
            state.get('dead')
            or state.get('casting')
            or state.get('chat_open')
            or state.get('game_menu')
        ):
            return False
        if not state.get('target_exists', True) or state.get('target_dead'):
            return False
        if not state.get('target_attackable', True):
            return False
        if ctx.guid and state.get('target_guid') not in (None, '', ctx.guid):
            return False
        if state.get('spell_range') == 0:
            return False
        dist = state.get('target_distance', 0) or 0
        if 0 < dist < 1000.0 and dist > sp.max_range_yd:
            return False
        if below_retreat_health(state):
            return False
        tr = ctx.tracker_for(sp.name, sp.cooldown_s)
        if not tr.ready(state, now, min_mana=0, spell_id=sp.spell_id, require_known=False):
            return False
        return True

    def execute(self, state, ctx, executors):
        sp = self.spec
        clock = executors['clock']
        sleep = executors['sleep']
        read = executors['read']
        running = executors['running']
        multiple = executors['multiple']
        can_act = executors['can_act']
        retreat_check = executors.get('below_retreat_health') or below_retreat_health
        bf_exec = executors.get('brain_freeze_fireball')

        now = clock()
        if bf_exec is None or not self.can_trigger(state, ctx, now) or retreat_check(state) or not can_act(state):
            return 'fallthrough', state

        tr = ctx.tracker_for(sp.name, sp.cooldown_s)
        bf_started = clock()
        bf_res, bf_state = bf_exec(state, sp)
        ctx.skill_counts['brain_freeze_fireball_attempts'] = (
            ctx.skill_counts.get('brain_freeze_fireball_attempts', 0) + 1
        )
        ctx.casts.append(dict(
            spell='brain_freeze_fireball',
            result=bf_res,
            event_spell=bf_state.get('event_spell', 0),
            event_kind=bf_state.get('event_kind', 0),
        ))
        state = bf_state
        if bf_res == 'succeeded':
            tr.record_success(clock())
            ctx.skill_counts['brain_freeze_fireball_succeeded'] = (
                ctx.skill_counts.get('brain_freeze_fireball_succeeded', 0) + 1
            )
            iv_active = ctx.icy_veins_active(state, bf_started)
            eff_gcd_s = min(sp.gcd_s, round(sp.gcd_s / 1.2, 2)) if iv_active else sp.gcd_s
            gcd_until = bf_started + eff_gcd_s
            saw_gcd_nonzero = int(state.get('gcd_remaining_ms') or 0) > 0

            def _bf_stop(t):
                return bool(
                    t.get('dead') or not running() or multiple(t, ctx.guid)
                    or retreat_check(t)
                    or (ctx.guid and t.get('target_guid') != ctx.guid)
                    or t.get('target_dead')
                    or not t.get('combat')
                )

            polled = False
            if not _bf_stop(state):
                while clock() < gcd_until:
                    t = read()
                    state = t
                    polled = True
                    if _bf_stop(t):
                        break
                    gcd_rem = int(t.get('gcd_remaining_ms') or 0)
                    if gcd_rem > 0:
                        saw_gcd_nonzero = True
                    lead_ms = ctx.cast_timer.lead_ms if ctx.cast_timer is not None else 25.0
                    if saw_gcd_nonzero and gcd_rem <= lead_ms:
                        break
                    sleep(0.015 if (gcd_until - clock()) <= 0.20 else 0.035)
                if not polled and not _bf_stop(state):
                    state = read()
            if (isinstance(state, dict)
                    and not state.get('dead')
                    and not state.get('target_dead')
                    and (not ctx.guid or state.get('target_guid') == ctx.guid)):
                post_hp = int(state.get('target_health') or 0)
                if post_hp > 0:
                    if post_hp < ctx.last_target_hp:
                        ctx.hit_at = clock()
                    ctx.last_target_hp = post_hp
            return 'continue', state
        if bf_res == 'out_of_range':
            tr.record_range_backoff(clock(), sp.range_retry_s)
            return 'fallthrough', state
        if bf_res == 'facing':
            tr.record_range_backoff(clock(), 0.4)
            return 'fallthrough', state
        if bf_res == 'cooldown':
            tr.record_backoff(clock(), sp.failed_backoff_s)
            return 'fallthrough', state
        if bf_res == 'unconfirmed':
            tr.record_backoff(clock(), max(1.0, sp.failed_backoff_s))
            return 'fallthrough', state
        if bf_res == 'target_gone':
            return 'continue', state
        if bf_res == 'player_dead':
            return 'break:player_dead', state
        return 'fallthrough', state


class FrostNovaCombatSkill(CombatSkillModule):
    """Pluggable melee-control Frost Nova skill for combat rotation (opt-in)."""

    def can_trigger(self, state, ctx, now):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return False
        if not state.get('combat') or state.get('power', 0) < sp.min_mana:
            return False
        if sp.require_melee:
            dist = state.get('target_distance', 0) or 0
            atk_guid = state.get('attacker_guid')
            t_guid = state.get('target_guid')
            bleed_from_other = bool(
                t_guid and atk_guid and atk_guid != '0x0000000000000000' and atk_guid != t_guid
            )
            took_hit = (state.get('health', 0) < ctx.start_hp) and not bleed_from_other
            in_melee = (0 < dist <= sp.max_range_yd)
            if not (took_hit or in_melee):
                return False
        tr = ctx.tracker_for(sp.name, sp.cooldown_s)
        return tr.ready(
            state,
            now,
            min_mana=sp.min_mana,
            spell_id=sp.spell_id,
            require_known=sp.require_known_spell,
        )

    def execute(self, state, ctx, executors):
        sp = self.spec
        clock = executors['clock']
        if not self.can_trigger(state, ctx, clock()):
            return 'fallthrough', state
        tr = ctx.tracker_for(sp.name, sp.cooldown_s)
        res = executors['frost_nova'](state, sp)
        ctx.skill_counts['frost_nova_attempts'] += 1
        after = res.get('after', state)
        ctx.casts.append(dict(
            spell='frost_nova',
            result='succeeded' if res.get('succeeded') else str(res.get('reason', 'failed')),
        ))
        if res.get('succeeded'):
            tr.record_success(clock())
            ctx.skill_counts['frost_nova_succeeded'] += 1
            return 'continue', after
        if res.get('submitted'):
            tr.record_backoff(clock(), sp.failed_backoff_s)
        return 'fallthrough', after


class PrimaryCastSkill(CombatSkillModule):
    """Primary cast-time nuke skill (Frostbolt or Fireball) with facing correction & overkill settle."""

    def can_trigger(self, state, ctx, now):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return False
        if state.get('power', 0) < sp.min_mana:
            return False
        if sp.require_known_spell and sp.spell_id:
            known = state.get('known_spells', ())
            if known and sp.spell_id not in known:
                return False
        return True

    def execute(self, state, ctx, executors):
        sp = self.spec
        clock = executors['clock']
        sleep = executors['sleep']
        read = executors['read']
        running = executors['running']
        multiple = executors['multiple']
        if not self.can_trigger(state, ctx, clock()):
            return 'fallthrough', state

        result, attempts, corrections, observed_state = executors['primary_cast'](state, sp, ctx)
        for att in attempts:
            if 'spell' not in att:
                att['spell'] = sp.name
        ctx.casts.extend(attempts)
        if corrections:
            ctx.facing_turns.extend(corrections)
            ctx.turns_used += len(corrections)

        if result != 'started':
            retreat_check = executors.get('below_retreat_health') or below_retreat_health
            after = observed_state if (observed_state is not None and result == f'error_{REASON_IN_PROGRESS}') else read()
            err_code = int(
                (observed_state or {}).get('last_error_reason', 0)
                or after.get('last_error_reason', 0)
                or 0
            )
            if err_code:
                ctx.last_error_reason = err_code
            # WotLK 3.3.5a RETRY_FAST path for `REASON_IN_PROGRESS` (7):
            # AIMD multiplicative decrease on CastTimer.lead_ms + 25ms fast retry (never 0.47s penalty).
            max_fast = ctx.cast_timer.profile.aimd.max_fast_retries if ctx.cast_timer is not None else 2
            if ((result == f'error_{REASON_IN_PROGRESS}' or err_code == REASON_IN_PROGRESS)
                    and ctx.in_progress_fast_retries < max_fast
                    and running() and not after['dead']
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid and not after['target_dead']
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.in_progress_fast_retries += 1
                ctx.skill_counts['in_progress_fast_retries'] = ctx.skill_counts.get('in_progress_fast_retries', 0) + 1
                retry_s = ctx.cast_timer.on_in_progress_collision() if ctx.cast_timer is not None else 0.025
                sleep(retry_s)
                return 'continue', read()
            if (result == f'error_{REASON_NOT_READY}' and ctx.not_ready_retries < 4
                    and running() and not after['dead']
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid and not after['target_dead']
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.not_ready_retries += 1
                gcd_ms = int(after.get('gcd_remaining_ms') or 0)
                wait_s = min(0.55, max(0.25, (gcd_ms / 1000.0) + 0.05)) if gcd_ms > 0 else 0.40
                sleep(wait_s)
                return 'continue', read()
            if (result == 'precast_gate' and ctx.precast_gate_retries < 3
                    and running() and not after['dead']
                    and after.get('combat')
                    and not after.get('chat_open') and not after.get('game_menu')
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid and not after['target_dead']
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.precast_gate_retries += 1
                sleep(0.25)
                return 'continue', read()
            step_oor = executors.get('step_forward_out_of_range')
            if (result == f'error_{REASON_RANGE}'
                    and ctx.oor_cast_retries < 2
                    and running() and not after['dead']
                    and not after.get('chat_open') and not after.get('game_menu')
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid
                    and not after['target_dead']
                    and after.get('target_attackable', True)
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.oor_cast_retries += 1
                if (step_oor is not None
                        and ctx.skill_counts.get('out_of_range_close_steps', 0) < 2):
                    stepped = step_oor(after, ctx)
                    if stepped is not None:
                        after = stepped
                        if (after.get('spell_range') == 1 and not after['dead']
                                and not retreat_check(after)):
                            ctx.skill_counts['out_of_range_recoveries'] += 1
                        return 'continue', after
                if after.get('combat'):
                    sleep(0.35)
                    return 'continue', read()
                return f'break:cast_{result}', after
            adjust_facing_fn = executors.get('adjust_facing')
            step_back_fn = executors.get('step_back_separate')
            if (result == f'error_{REASON_FACING}'
                    and (adjust_facing_fn is not None or step_back_fn is not None)
                    and ctx.facing_retries < 5
                    and running()
                    and not after['dead']
                    and not after.get('chat_open')
                    and not after.get('game_menu')
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid
                    and not after['target_dead']
                    and after.get('target_attackable', True)
                    and after.get('power', 0) >= sp.min_mana
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.facing_retries += 1
                ctx.skill_counts['cast_facing_retries'] = ctx.skill_counts.get('cast_facing_retries', 0) + 1
                opposite_done = sum(
                    1 for rec in (ctx.facing_turns or ())
                    if isinstance(rec, dict) and abs(int(rec.get('degrees', 0) or 0)) == 180
                )
                # If a mob is standing right inside the player hitbox (`r ~= 0`), spinning in place
                # never clears `error_5`: step backward ~3 steps (~4 yd) first after initial sweep
                # (or on retry #2) so the mob pops cleanly into our 180 deg front cast cone.
                should_backstep = bool(
                    step_back_fn is not None
                    and ctx.backstep_separations < 2
                    and (
                        (ctx.backstep_separations == 0 and (bool(corrections) or ctx.facing_retries >= 2))
                        or (ctx.backstep_separations == 1 and ctx.facing_retries >= 4)
                    )
                )
                if should_backstep:
                    stepped, sep_rec = step_back_fn(after, ctx)
                    if sep_rec is not None:
                        ctx.facing_turns.append(sep_rec)
                    if stepped is not None:
                        after = stepped
                        ctx.backstep_separations += 1
                        ctx.skill_counts['backstep_separations'] = ctx.skill_counts.get('backstep_separations', 0) + 1
                        return 'continue', after
                if adjust_facing_fn is not None:
                    deg = next_target_facing_step_deg(
                        ctx.facing_retries,
                        opposite_turns_done=opposite_done,
                    )
                    turned, turn_rec = adjust_facing_fn(after, deg, ctx)
                    if turn_rec is not None:
                        ctx.facing_turns.append(turn_rec)
                    if turned is not None:
                        after = turned
                    return 'continue', after
            if (result == f'error_{REASON_LINE_OF_SIGHT}'
                    and step_back_fn is not None
                    and ctx.los_retries < 2
                    and running()
                    and not after['dead']
                    and not after.get('chat_open')
                    and not after.get('game_menu')
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid
                    and not after['target_dead']
                    and after.get('target_attackable', True)
                    and after.get('power', 0) >= sp.min_mana
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.los_retries += 1
                stepped, sep_rec = step_back_fn(after, ctx)
                if sep_rec is not None:
                    ctx.facing_turns.append(sep_rec)
                if stepped is not None:
                    after = stepped
                    ctx.backstep_separations += 1
                    ctx.skill_counts['backstep_separations'] = ctx.skill_counts.get('backstep_separations', 0) + 1
                    return 'continue', after
            if result == 'spell_failed':
                max_hp = int(after.get('max_health') or 0)
                hp_safe = (
                    (max_hp > 0 and int(after.get('health') or 0) * 100 >= max_hp * 50)
                    or (max_hp <= 0 and not retreat_check(after))
                )
                if (ctx.spell_failed_retries < 3
                        and running()
                        and not after['dead']
                        and not after.get('chat_open')
                        and not after.get('game_menu')
                        and hp_safe
                        and not retreat_check(after)
                        and not multiple(after, ctx.guid)
                        and after['target_guid'] == ctx.guid
                        and not after['target_dead']
                        and after.get('target_attackable', True)
                        and after.get('power', 0) >= sp.min_mana
                        and clock() < (ctx.finish_deadline or ctx.deadline)):
                    ctx.spell_failed_retries += 1
                    ctx.skill_counts['cast_spell_failed_retries'] += 1
                    sleep(0.25)
                    retry_state = read()
                    adjust_facing = executors.get('adjust_facing')
                    if (ctx.spell_failed_retries >= 2
                            and adjust_facing is not None
                            and running()
                            and not retry_state['dead']
                            and not retry_state.get('speed')
                            and not retry_state.get('casting')
                            and retry_state['target_guid'] == ctx.guid
                            and not retry_state['target_dead']
                            and not multiple(retry_state, ctx.guid)
                            and clock() < (ctx.finish_deadline or ctx.deadline)):
                        opposite_done = sum(
                            1 for rec in (ctx.facing_turns or ())
                            if isinstance(rec, dict) and abs(int(rec.get('degrees', 0) or 0)) == 180
                        )
                        deg = next_target_facing_step_deg(
                            ctx.spell_failed_retries - 1,
                            opposite_turns_done=opposite_done,
                        )
                        turned, turn_rec = adjust_facing(retry_state, deg, ctx)
                        if turn_rec is not None:
                            ctx.facing_turns.append(turn_rec)
                        if turned is not None:
                            retry_state = turned
                    return 'continue', retry_state
            # Transient CC / unmapped UI error recovery (e.g. Basilisk 5s Crystal Gaze stun -> `error_0`):
            # Never abort a healthy in-combat fight and flee at 90%+ HP because of a temporary stun;
            # wait in short safety-checked slices (up to 10 x 0.65s = 6.5s) until CC wears off.
            if (result == 'error_0'
                    and ctx.error_0_retries < 10
                    and running()
                    and not after['dead']
                    and after.get('combat')
                    and not after.get('chat_open')
                    and not after.get('game_menu')
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after['target_guid'] == ctx.guid
                    and not after['target_dead']
                    and after.get('target_attackable', True)
                    and after.get('spell_range') == 1
                    and after.get('power', 0) >= sp.min_mana
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.error_0_retries += 1
                ctx.skill_counts['cast_error_0_retries'] = ctx.skill_counts.get('cast_error_0_retries', 0) + 1
                wait_end = min(ctx.finish_deadline or ctx.deadline, clock() + 0.65)
                while running() and clock() < wait_end:
                    sleep(0.05)
                    after = read()
                    if (after['dead'] or not after.get('combat')
                            or retreat_check(after)
                            or multiple(after, ctx.guid)
                            or after['target_guid'] != ctx.guid
                            or after['target_dead']):
                        break
                return 'continue', after
            if (result == 'error_4' and after['combat']
                    and not retreat_check(after) and not multiple(after, ctx.guid)):
                recheck_end = min(ctx.deadline, clock() + 0.35)
                while after['combat'] and clock() < recheck_end:
                    sleep(0.04)
                    after = read()
                    if retreat_check(after) or multiple(after, ctx.guid):
                        break
                    # Stray REASON_NO_TARGET (error_4) from a just-killed Mob #1 in a 2/3-add
                    # chain can land on cast #1 against a live, valid Mob #2. When fresh
                    # telemetry confirms ctx.guid is still targeted, alive, and attackable,
                    # retry up to 2 times instead of aborting `cast_error_4` and fleeing at
                    # 100% HP / 83% MP!
                    if (ctx.error_4_retries < 2
                            and running()
                            and not after.get('dead')
                            and not after.get('chat_open')
                            and not after.get('game_menu')
                            and after.get('target_exists')
                            and not after.get('target_dead')
                            and after.get('target_attackable', True)
                            and after.get('target_guid') == ctx.guid
                            and clock() < (ctx.finish_deadline or ctx.deadline)):
                        ctx.error_4_retries += 1
                        ctx.skill_counts['cast_error_4_retries'] = ctx.skill_counts.get('cast_error_4_retries', 0) + 1
                        return 'continue', after
            # Transient `timeout` recovery (2027-01-02 WPL PAT[4]#3): a single missed/lagged
            # SPELL_CAST_START confirmation (no UI error, target still alive & in range at
            # healthy HP) MUST retry up to 2 times instead of breaking `cast_timeout` and
            # Blink-retreating at 86% HP with Water Elemental alive!
            if (result == 'timeout'
                    and ctx.timeout_retries < 2
                    and running()
                    and not after['dead']
                    and after.get('combat')
                    and not after.get('chat_open')
                    and not after.get('game_menu')
                    and not retreat_check(after)
                    and not multiple(after, ctx.guid)
                    and after.get('target_exists')
                    and after.get('target_guid') == ctx.guid
                    and not after.get('target_dead')
                    and after.get('target_attackable', True)
                    and after.get('power', 0) >= sp.min_mana
                    and clock() < (ctx.finish_deadline or ctx.deadline)):
                ctx.timeout_retries += 1
                ctx.skill_counts['cast_timeout_retries'] = ctx.skill_counts.get('cast_timeout_retries', 0) + 1
                gcd_ms = int(after.get('gcd_remaining_ms') or 0)
                wait_s = min(0.45, max(0.15, (gcd_ms / 1000.0) + 0.05)) if gcd_ms > 0 else 0.18
                sleep(wait_s)
                return 'continue', read()
            return f'break:cast_{result}', after

        ctx.not_ready_retries = 0
        ctx.precast_gate_retries = 0
        ctx.in_progress_fast_retries = 0
        ctx.spell_failed_retries = 0
        ctx.facing_retries = 0
        ctx.error_0_retries = 0
        ctx.error_4_retries = 0
        ctx.timeout_retries = 0
        count_key = 'frostbolt_started' if sp.name == 'frostbolt' else 'fireball_started'
        if count_key in ctx.skill_counts:
            ctx.skill_counts[count_key] += 1

        cast_start = clock()
        iv_active = ctx.icy_veins_active(observed_state, cast_start)
        timer = ctx.cast_timer
        if timer is not None:
            exp_ms = timer.start_cast(
                sp.name,
                observed_state,
                now=cast_start,
                extra_haste=1.20 if (iv_active and not observed_state.get('icy_veins')) else 1.0,
            )
            cast_until = cast_start + max(2.2, (exp_ms / 1000.0) + 1.2)
        else:
            cast_until = cast_start + (2.6 if iv_active else 3.2)
        fallback_cast_s = 1.45 if iv_active else 1.8
        saw_casting = bool(observed_state.get('casting'))
        has_v20_rem = bool(observed_state.get('protocol', 0) >= 20 or int(observed_state.get('cast_remaining_ms') or 0) > 0)
        cur = observed_state
        hp_at_finish = cur.get('target_health', 0)
        pre_overkill_limit = ctx.dynamic_overkill_limit()
        retreat_check = executors.get('below_retreat_health') or below_retreat_health
        while clock() < cast_until:
            t = read()
            cur = t
            now_t = clock()
            if t['casting']:
                saw_casting = True
            if int(t.get('cast_remaining_ms') or 0) > 0:
                has_v20_rem = True
            # Stage 2: Hard safety preemption on every frame (HP/ADD/dead/target/OOR/stop).
            if (t['dead'] or multiple(t, ctx.guid) or retreat_check(t)
                    or not running() or t['target_dead'] or t['target_guid'] != ctx.guid):
                break
            rem_ms = timer.update_from_frame(t, now=now_t) if timer is not None else (9999.0 if t['casting'] else 0.0)
            # Stage 3: T_rem <= 180ms pre-decision window (dynamic overkill & damage tracking).
            if timer is not None and timer.in_pre_decision_window(rem_ms) and not timer.pre_decided:
                timer.pre_decided = True
                pre_overkill_limit = ctx.dynamic_overkill_limit()

            fb_tr = ctx.cooldowns.get('fire_blast')
            fb_ready_close = bool(
                t.get('fire_blast_in_range') == 1
                and (fb_tr is None or fb_tr.ready(t, now_t, min_mana=46, spell_id=SPELL_FIRE_BLAST, require_known=False))
            )
            t_hp_now = int(t.get('target_health') or 0)
            t_max_now = int(t.get('target_max_health') or 0)
            fb_instant_pending = bool(
                fb_ready_close
                and t_hp_now > 0
                and (
                    t.get('target_frozen')
                    or t.get('fingers_of_frost')
                    or (t_max_now > 0 and t_hp_now * 100 <= 35 * t_max_now)
                )
            )
            iv_tr = ctx.cooldowns.get('icy_veins')
            iv_instant_pending = bool(
                iv_tr is not None
                and not t.get('icy_veins')
                and ctx.primary_casts_started() >= 1
                and not (getattr(iv_tr, 'is_active', None) and iv_tr.is_active(t, now_t))
                and iv_tr.ready(t, now_t, min_mana=60, spell_id=SPELL_ICY_VEINS, require_known=True, min_level=20)
                and t_hp_now > 0
                and (t_max_now <= 0 or t_hp_now * 2 >= t_max_now)
            )
            wand_settle_lim = int(getattr(ctx, 'wand_projectile_settle_limit', 0) or 0)
            early_lead_release = (
                timer is not None
                and has_v20_rem
                and saw_casting
                and t.get('casting')
                and 0.0 < rem_ms <= timer.lead_ms
                and not (0 < t_hp_now <= max(pre_overkill_limit, wand_settle_lim))
                and not fb_instant_pending
                and not iv_instant_pending
            )
            cast_ended = (not t['casting']) and (saw_casting or (now_t - cast_start) > fallback_cast_s)
            if early_lead_release or cast_ended:
                if early_lead_release and timer is not None:
                    timer.lead_release_count += 1
                if timer is not None:
                    timer.record_cast_finish(t, sp.spell_id)
                cast_finished_mono = clock()
                hp_at_finish = t.get('target_health', 0)
                ctx.projectile_settle_pending = False
                # Dynamic projectile-in-flight overkill settle:
                # Uses sliding non-crit EMA (`ema_frostbolt_dmg * 0.85`, no 115 HP cap!)
                # so only guaranteed-kill low-HP targets wait up to 0.22s; mid-low HP targets
                # with Fire Blast ready in 20yd range skip waiting and instant-execute immediately.
                overkill_limit = ctx.dynamic_overkill_limit()
                skip_wait_for_fb_exec = bool(
                    fb_ready_close
                    and ctx.ema_frostbolt_dmg > 0.0
                    and hp_at_finish > int(round(ctx.ema_frostbolt_dmg * 0.55))
                )
                if (cast_ended
                        and not skip_wait_for_fb_exec
                        and overkill_limit > 0
                        and t.get('combat')
                        and not t.get('dead')
                        and not t.get('target_dead')
                        and t.get('target_guid') == ctx.guid
                        and 0 < hp_at_finish <= overkill_limit):
                    sleep(0.08)
                    cur = read()
                    if (cur.get('combat')
                            and not cur.get('dead')
                            and not cur.get('target_dead')
                            and cur.get('target_guid') == ctx.guid
                            and 0 < cur.get('target_health', 0) <= overkill_limit
                            and cur.get('target_health', 0) == hp_at_finish):
                        ctx.skill_counts['overkill_waits'] += 1
                        flight_until = min(ctx.finish_deadline or ctx.deadline, clock() + 0.22)
                        while running() and clock() < flight_until:
                            sleep(0.03)
                            cur = read()
                            if (cur['dead'] or multiple(cur, ctx.guid) or retreat_check(cur)
                                    or cur['target_dead'] or cur['target_guid'] != ctx.guid
                                    or not cur['combat']):
                                if cur['target_dead'] or cur['target_guid'] != ctx.guid or not cur['combat']:
                                    ctx.skill_counts['overkill_kills_saved'] += 1
                                break
                            if cur.get('target_health', 0) < hp_at_finish:
                                break
                if (cast_ended
                        and sp.name in ('frostbolt', 'fireball')
                        and cur.get('combat')
                        and not cur.get('dead')
                        and not cur.get('target_dead')
                        and cur.get('target_guid') == ctx.guid
                        and hp_at_finish > 0
                        and cur.get('target_health', 0) == hp_at_finish):
                    ctx.projectile_settle_pending = True
                    ctx.last_primary_cast_finished_mono = cast_finished_mono
                    ctx.last_primary_cast_spell = sp.name
                break
            tight_poll_ms = max(280.0, float(timer.lead_ms) + 120.0) if timer is not None else 260.0
            sleep(0.012 if (timer is not None and rem_ms <= tight_poll_ms) else 0.035)
        return 'continue', cur


COMBAT_SKILL_REGISTRY = {
    'icy_veins': IcyVeinsCombatSkill,
    'brain_freeze_fireball': BrainFreezeFireballCombatSkill,
    'fire_blast': FireBlastCombatSkill,
    'frost_nova': FrostNovaCombatSkill,
    'frostbolt': PrimaryCastSkill,
    'fireball': PrimaryCastSkill,
}


def register_combat_skill(name, cls):
    """Register a custom pluggable combat skill class under `name`."""
    COMBAT_SKILL_REGISTRY[str(name).strip().lower()] = cls


class CombatRotation:
    """Ordered, hot-swappable combat skill pipeline."""

    def __init__(self, modules):
        self.modules = list(modules)

    def names(self):
        return [m.name for m in self.modules if m.enabled]

    def get(self, name):
        key = str(name).strip().lower()
        for m in self.modules:
            if m.name == key:
                return m
        return None

    def set_enabled(self, name, enabled):
        mod = self.get(name)
        if mod is not None:
            mod.spec.enabled = bool(enabled)
        return mod

    def reorder(self, names):
        order = {str(n).strip().lower(): i for i, n in enumerate(names)}
        self.modules.sort(key=lambda m: order.get(m.name, 999))

    def step(self, state, ctx, executors):
        """Run the first eligible skill module in priority order."""
        now = executors['clock']()
        for mod in self.modules:
            if not mod.enabled:
                continue
            if not mod.can_trigger(state, ctx, now):
                continue
            action, state = mod.execute(state, ctx, executors)
            if action != 'fallthrough':
                return action, state
        return 'no_skill', state


def _default_combat_specs(bar):
    return {
        'icy_veins': SkillSpec(
            name='icy_veins',
            kind='instant_self',
            key=bar.icy_veins_key,
            spell_id=bar.icy_veins_spell,
            slot=12,
            enabled=(bar.icy_veins_key is not None),
            priority=5,
            cooldown_s=bar.icy_veins_cooldown_s,
            duration_s=bar.icy_veins_duration_s,
            gcd_s=0.0,
            min_mana=bar.icy_veins_min_mana,
            min_level=bar.icy_veins_min_level,
            min_primary_casts=1,
            min_target_hp_pct=bar.icy_veins_min_target_hp_pct,
            min_target_hp_abs=bar.icy_veins_min_target_hp_abs,
            require_known_spell=True,
            failed_backoff_s=15.0,
        ),
        'brain_freeze_fireball': SkillSpec(
            name='brain_freeze_fireball',
            kind='instant_target',
            key=bar.fireball_key,
            spell_id=bar.fireball_spell,
            slot=1,
            enabled=(bool(getattr(bar, 'brain_freeze_fireball_enabled', False)) and bar.fireball_key is not None),
            priority=15,
            cooldown_s=float(getattr(bar, 'brain_freeze_cooldown_s', 2.0)),
            gcd_s=1.55,
            min_mana=0,
            max_range_yd=35.0,
            require_known_spell=False,
            range_retry_s=1.5,
            failed_backoff_s=1.5,
        ),
        'fire_blast': SkillSpec(
            name='fire_blast',
            kind='instant_target',
            key=bar.fire_blast_key,
            spell_id=bar.fire_blast_spell,
            slot=8,
            enabled=(bar.fire_blast_key is not None),
            priority=20,
            cooldown_s=bar.fire_blast_cooldown_s,
            gcd_s=1.55,
            min_mana=bar.fire_blast_min_mana,
            max_range_yd=20.0,
            min_primary_casts=bar.fire_blast_after_fireballs,
            execute_hp_pct=bar.fire_blast_execute_hp_pct,
            execute_hp_abs=bar.fire_blast_execute_hp_abs,
            execute_min_casts=bar.fire_blast_execute_min_casts,
            weave_enabled=bool(getattr(bar, 'fire_blast_weave_enabled', False)),
            weave_close_casts=bar.fire_blast_weave_close_casts,
            weave_require_close=bar.fire_blast_weave_require_close,
            shatter_combo_enabled=bool(getattr(bar, 'fire_blast_shatter_combo_enabled', True)),
            require_known_spell=False,
            range_retry_s=4.5,
            failed_backoff_s=2.0,
        ),
        'frost_nova': SkillSpec(
            name='frost_nova',
            kind='instant_self',
            key=bar.frost_nova_key,
            spell_id=bar.frost_nova_spell,
            slot=7,
            enabled=False,
            priority=10,
            cooldown_s=bar.nova_cooldown_s,
            gcd_s=1.55,
            min_mana=bar.nova_min_mana,
            max_range_yd=10.0,
            require_melee=True,
            require_known_spell=True,
            failed_backoff_s=2.5,
        ),
        'frostbolt': SkillSpec(
            name='frostbolt',
            kind='cast_target',
            key=bar.frostbolt_key,
            spell_id=bar.frostbolt_spell,
            slot=3,
            enabled=(bar.frostbolt_key is not None),
            priority=50,
            min_mana=25,
            max_range_yd=30.0,
            require_known_spell=True,
        ),
        'fireball': SkillSpec(
            name='fireball',
            kind='cast_target',
            key=bar.fireball_key,
            spell_id=bar.fireball_spell,
            slot=1,
            enabled=(bar.fireball_key is not None),
            priority=60,
            min_mana=25,
            max_range_yd=35.0,
            require_known_spell=False,
        ),
    }


def build_combat_rotation(action_bar=None, *, skill_names=None, overrides=None):
    """Build a `CombatRotation` from `ActionBarConfig` and optional skill list / overrides."""
    bar = action_bar or ActionBarConfig()
    specs = _default_combat_specs(bar)
    names = parse_skill_names(skill_names if skill_names is not None else bar.combat_skills)
    if names is None:
        if bar.prefer_frostbolt:
            names = ('icy_veins', 'brain_freeze_fireball', 'fire_blast', 'frostbolt', 'fireball')
        else:
            names = ('fire_blast', 'fireball')
    modules = []
    seen = set()
    for idx, raw_name in enumerate(names):
        name = raw_name.strip().lower()
        if not name or name in seen:
            continue
        cls = COMBAT_SKILL_REGISTRY.get(name)
        if cls is None:
            raise ValueError(f'unknown combat skill: {name}')
        seen.add(name)
        base = specs.get(name)
        if base is None:
            spec = SkillSpec(name=name, kind='instant_target', enabled=True, priority=idx * 10)
        else:
            spec = SkillSpec(**vars(base))
            spec.priority = idx * 10
            if skill_names is not None or bar.combat_skills is not None:
                # Explicitly listed skills are enabled as long as their hotkey is bound.
                spec.enabled = (spec.key is not None)
        if overrides and name in overrides:
            for k, v in overrides[name].items():
                setattr(spec, k, v)
        modules.append(cls(spec))
    return CombatRotation(modules)


# ---------------------------------------------------------------------------
# Pluggable Escape Skill Pipeline (`frost_nova`, `blink`, ...)
# ---------------------------------------------------------------------------

class EscapeSkillModule:
    """Base interface for pluggable escape skills executed in retreat phases."""
    phases = ()

    def __init__(self, spec):
        self.spec = spec

    @property
    def name(self):
        return self.spec.name

    @property
    def enabled(self):
        return bool(self.spec.enabled)

    def supports_phase(self, phase):
        return phase in self.phases

    def execute(self, phase, state, ctx, executors):
        return None, state


class FrostNovaEscapeSkill(EscapeSkillModule):
    """Instant melee-root Frost Nova during `pre_turn` and reactive `while_running`."""
    phases = ('pre_turn', 'while_running')

    def execute(self, phase, state, ctx, executors):
        sp = self.spec
        if not sp.enabled or sp.key is None or not ctx.get('allow_nova', True):
            return None, state
        if not state.get('combat') or state.get('dead'):
            return None, state
        if int(state.get('gcd_remaining_ms') or 0) > 0:
            deferred = ctx.setdefault('gcd_deferred', [])
            tag = f'{phase}:{sp.name}'
            if tag not in deferred:
                deferred.append(tag)
            return None, state
        if ctx.get('nova_require_close', True) and not executors['melee_threat'](state, ctx['retreat_start_hp']):
            return None, state
        tracker = executors['nova_tracker']
        now = executors['clock']()
        if not tracker.ready(state, now, min_mana=sp.min_mana, spell_id=sp.spell_id):
            return None, state
        res = executors['frost_nova'](state, sp)
        after = res.get('after', state)
        if res.get('succeeded'):
            ctx['retreat_start_hp'] = after.get('health', ctx['retreat_start_hp'])
        event = dict(
            skill=sp.name,
            phase=phase,
            submitted=bool(res.get('submitted')),
            succeeded=bool(res.get('succeeded')),
            reason=res.get('reason'),
            raw=res,
        )
        return event, after


class BlinkEscapeSkill(EscapeSkillModule):
    """Directional 20-yard forward Blink executed ONLY after escape heading alignment.

    Never fires in `pre_turn` (prevents blinking into pursuers or walls).
    Fires in `post_turn` (immediately after `turn_and_confirm` aligns facing) and
    `while_running` (if 15s CD refreshes mid-escape while facing remains aligned and
    forward 20yd path is clear of hard danger).
    """
    phases = ('post_turn', 'while_running')

    def execute(self, phase, state, ctx, executors):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return None, state
        if not state.get('combat') or state.get('dead'):
            return None, state
        if state.get('chat_open') or state.get('game_menu'):
            return None, state
        if int(state.get('gcd_remaining_ms') or 0) > 0:
            deferred = ctx.setdefault('gcd_deferred', [])
            tag = f'{phase}:{sp.name}'
            if tag not in deferred:
                deferred.append(tag)
            return None, state
        tracker = executors.get('blink_tracker')
        now = executors['clock']()
        if tracker is not None and not tracker.ready(
            state,
            now,
            min_mana=sp.min_mana,
            spell_id=sp.spell_id,
            require_known=False,
            min_level=sp.min_level,
        ):
            return None, state

        target_heading = ctx.get('current_heading')
        if sp.require_aligned_heading and target_heading is not None:
            err = abs(angle_error(target_heading % math.tau, state.get('facing', 0.0) % math.tau))
            if err > sp.max_heading_err_rad:
                return dict(
                    skill=sp.name,
                    phase=phase,
                    submitted=False,
                    succeeded=False,
                    reason='heading_unaligned',
                    heading_err_rad=round(err, 4),
                ), state

        forward_safe = executors.get('forward_safe')
        if forward_safe is not None and target_heading is not None:
            if not forward_safe(state, target_heading):
                return dict(
                    skill=sp.name,
                    phase=phase,
                    submitted=False,
                    succeeded=False,
                    reason='hard_danger_ahead',
                ), state

        res = executors['blink'](state, sp, target_heading)
        after = res.get('after', state)
        event = dict(
            skill=sp.name,
            phase=phase,
            submitted=bool(res.get('submitted')),
            succeeded=bool(res.get('succeeded')),
            reason=res.get('reason'),
            confirm=res.get('confirm'),
            displacement_map_dist=res.get('displacement_map_dist', 0.0),
            displacement_est_yd=res.get('displacement_est_yd', 0.0),
            before_pos=res.get('before_pos'),
            after_pos=res.get('after_pos'),
            facing=round(float(state.get('facing', 0.0)), 4),
            target_heading=round(float(target_heading), 4) if target_heading is not None else None,
            raw=res,
        )
        return event, after


class IceBarrierEscapeSkill(EscapeSkillModule):
    """Non-blocking instant Ice Barrier (spell 11426) refresh while running during retreat.

    Runs only in `while_running` (after `pre_turn` Nova and `post_turn` Blink have already
    executed or skipped) and strictly requires `gcd_remaining_ms == 0`, learned `11426`,
    sufficient mana, and cooldown tracker readiness so it never interferes with Nova/Blink
    or spams keys on cooldown.
    """
    phases = ('while_running',)

    def execute(self, phase, state, ctx, executors):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return None, state
        if not state.get('combat') or state.get('dead'):
            return None, state
        if state.get('chat_open') or state.get('game_menu') or state.get('casting'):
            return None, state
        if state.get('ice_barrier'):
            return None, state
        known = state.get('known_spells') or ()
        if sp.spell_id not in known:
            return None, state
        if int(state.get('power') or 0) < sp.min_mana:
            return None, state
        tracker = executors.get('ice_barrier_tracker')
        now = executors['clock']()
        if tracker is not None and not tracker.ready(
            state,
            now,
            min_mana=sp.min_mana,
            spell_id=sp.spell_id,
            require_known=False,
        ):
            return None, state
        if int(state.get('gcd_remaining_ms') or 0) > 0:
            deferred = ctx.setdefault('gcd_deferred', [])
            tag = f'{phase}:{sp.name}'
            if tag not in deferred:
                deferred.append(tag)
            return None, state
        executor = executors.get('ice_barrier')
        if executor is None:
            return None, state
        res = executor(state, sp)
        after = res.get('after', state)
        event = dict(
            skill=sp.name,
            phase=phase,
            submitted=bool(res.get('submitted')),
            succeeded=bool(res.get('succeeded')),
            reason=res.get('reason'),
            confirm=res.get('confirm'),
            raw=res,
        )
        return event, after


class ManaShieldEscapeSkill(EscapeSkillModule):
    """Low-HP Mana Shield (spell 1463) survival fallback while running during retreat.

    Fires ONLY when Ice Barrier is unavailable or on cooldown, the player is unshielded,
    HP is dangerous (`hp_pct <= max(45, bar.mana_shield_hp_pct)`), mana is sufficient,
    bounded cooldown is ready, and `gcd_remaining_ms == 0`.
    """
    phases = ('while_running',)

    def execute(self, phase, state, ctx, executors):
        sp = self.spec
        if not sp.enabled or sp.key is None:
            return None, state
        if not state.get('combat') or state.get('dead'):
            return None, state
        if state.get('chat_open') or state.get('game_menu') or state.get('casting'):
            return None, state
        if state.get('mana_shield') or state.get('ice_barrier'):
            return None, state
        now = executors['clock']()
        # Prefer Ice Barrier whenever it is learned, affordable, and off cooldown.
        ib_key = ctx.get('ice_barrier_key')
        ib_spell = int(ctx.get('ice_barrier_spell') or SPELL_ICE_BARRIER)
        ib_min_mana = int(ctx.get('ice_barrier_min_mana') or 305)
        ib_tracker = executors.get('ice_barrier_tracker')
        ib_ready = (
            ib_key is not None
            and ib_spell in (state.get('known_spells') or ())
            and int(state.get('power') or 0) >= ib_min_mana
            and (
                ib_tracker is None
                or ib_tracker.ready(
                    state, now, min_mana=ib_min_mana, spell_id=ib_spell, require_known=False
                )
            )
        )
        if ib_ready:
            return None, state
        max_hp = int(state.get('max_health') or 0)
        hp = int(state.get('health') or 0)
        hp_thresh_pct = max(45, int(ctx.get('mana_shield_hp_pct') or 20))
        if not (max_hp > 0 and hp * 100 <= hp_thresh_pct * max_hp):
            return None, state
        if int(state.get('power') or 0) < sp.min_mana:
            return None, state
        tracker = executors.get('mana_shield_tracker')
        if tracker is not None and not tracker.ready(
            state,
            now,
            min_mana=sp.min_mana,
            spell_id=sp.spell_id,
            require_known=False,
        ):
            return None, state
        if int(state.get('gcd_remaining_ms') or 0) > 0:
            deferred = ctx.setdefault('gcd_deferred', [])
            tag = f'{phase}:{sp.name}'
            if tag not in deferred:
                deferred.append(tag)
            return None, state
        executor = executors.get('mana_shield')
        if executor is None:
            return None, state
        res = executor(state, sp)
        after = res.get('after', state)
        event = dict(
            skill=sp.name,
            phase=phase,
            submitted=bool(res.get('submitted')),
            succeeded=bool(res.get('succeeded')),
            reason=res.get('reason'),
            confirm=res.get('confirm'),
            raw=res,
        )
        return event, after


ESCAPE_SKILL_REGISTRY = {
    'frost_nova': FrostNovaEscapeSkill,
    'blink': BlinkEscapeSkill,
    'ice_barrier': IceBarrierEscapeSkill,
    'mana_shield': ManaShieldEscapeSkill,
}


def register_escape_skill(name, cls):
    """Register a custom pluggable escape skill class under `name`."""
    ESCAPE_SKILL_REGISTRY[str(name).strip().lower()] = cls


class EscapePipeline:
    """Ordered, phase-aware escape skill pipeline (`pre_turn`, `post_turn`, `while_running`)."""

    def __init__(self, modules):
        self.modules = list(modules)

    def names(self):
        return [m.name for m in self.modules if m.enabled]

    def get(self, name):
        key = str(name).strip().lower()
        for m in self.modules:
            if m.name == key:
                return m
        return None

    def set_enabled(self, name, enabled):
        mod = self.get(name)
        if mod is not None:
            mod.spec.enabled = bool(enabled)
        return mod

    def reorder(self, names):
        order = {str(n).strip().lower(): i for i, n in enumerate(names)}
        self.modules.sort(key=lambda m: order.get(m.name, 999))

    def run_phase(self, phase, state, ctx, executors):
        events = []
        gcd_triggered = False
        for mod in self.modules:
            if not mod.enabled or not mod.supports_phase(phase):
                continue
            if (gcd_triggered
                    and float(getattr(mod.spec, 'gcd_s', 0.0) or 0.0) > 0.0
                    and int(state.get('gcd_remaining_ms') or 0) <= 0):
                continue
            ev, state = mod.execute(phase, state, ctx, executors)
            if ev is not None:
                events.append(ev)
                if ev.get('succeeded') and float(getattr(mod.spec, 'gcd_s', 0.0) or 0.0) > 0.0:
                    gcd_triggered = True
            if state.get('dead') or not executors['running']():
                break
        return events, state


def _default_escape_specs(bar):
    return {
        'frost_nova': SkillSpec(
            name='frost_nova',
            kind='instant_self',
            key=bar.frost_nova_key,
            spell_id=bar.frost_nova_spell,
            slot=7,
            enabled=(bar.frost_nova_key is not None),
            priority=10,
            cooldown_s=bar.nova_cooldown_s,
            min_mana=bar.nova_min_mana,
            max_range_yd=10.0,
            require_melee=True,
            require_known_spell=True,
            failed_backoff_s=2.5,
        ),
        'blink': SkillSpec(
            name='blink',
            kind='instant_self',
            key=bar.blink_key,
            spell_id=bar.blink_spell,
            slot=11,
            enabled=(bar.blink_key is not None),
            priority=20,
            cooldown_s=bar.blink_cooldown_s,
            min_mana=bar.blink_min_mana,
            min_level=bar.blink_min_level,
            max_range_yd=20.0,
            require_aligned_heading=True,
            max_heading_err_rad=0.26,
            require_known_spell=False,
            failed_backoff_s=2.0,
        ),
        'ice_barrier': SkillSpec(
            name='ice_barrier',
            kind='instant_self',
            key=bar.ice_barrier_key,
            spell_id=bar.ice_barrier_spell,
            slot=5,
            enabled=(bar.ice_barrier_key is not None),
            priority=30,
            cooldown_s=bar.ice_barrier_cooldown_s,
            gcd_s=1.55,
            min_mana=bar.ice_barrier_min_mana,
            require_known_spell=True,
            failed_backoff_s=4.0,
        ),
        'mana_shield': SkillSpec(
            name='mana_shield',
            kind='instant_self',
            key=bar.mana_shield_key,
            spell_id=bar.mana_shield_spell,
            slot=0,
            enabled=(bar.mana_shield_key is not None),
            priority=40,
            cooldown_s=10.0,
            gcd_s=1.55,
            min_mana=bar.mana_shield_min_mana,
            require_known_spell=False,
            failed_backoff_s=4.0,
        ),
    }


def build_escape_pipeline(action_bar=None, *, skill_names=None, overrides=None):
    """Build an `EscapePipeline` from `ActionBarConfig` and optional skill list / overrides."""
    bar = action_bar or ActionBarConfig()
    specs = _default_escape_specs(bar)
    names = parse_skill_names(skill_names if skill_names is not None else bar.escape_skills)
    if names is None:
        names = ('frost_nova', 'blink')
    if skill_names is None and names:
        extra = []
        if bar.ice_barrier_key is not None and 'ice_barrier' not in names:
            extra.append('ice_barrier')
        if bar.mana_shield_key is not None and 'mana_shield' not in names:
            extra.append('mana_shield')
        if extra:
            names = tuple(names) + tuple(extra)
    modules = []
    seen = set()
    for idx, raw_name in enumerate(names):
        name = raw_name.strip().lower()
        if not name or name in seen:
            continue
        cls = ESCAPE_SKILL_REGISTRY.get(name)
        if cls is None:
            raise ValueError(f'unknown escape skill: {name}')
        seen.add(name)
        base = specs.get(name)
        if base is None:
            spec = SkillSpec(name=name, kind='instant_self', enabled=True, priority=idx * 10)
        else:
            spec = SkillSpec(**vars(base))
            spec.priority = idx * 10
            if skill_names is not None or bar.escape_skills is not None:
                spec.enabled = (spec.key is not None)
        if overrides and name in overrides:
            for k, v in overrides[name].items():
                setattr(spec, k, v)
        modules.append(cls(spec))
    return EscapePipeline(modules)
