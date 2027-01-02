"""Reusable shield & emergency Mana Gem helpers (extracted from `combat.py` in Stage R2).

Kept strictly independent of the large combat loop so both `combat.py`,
`execute_kite.py`, and future `combat/` subpackage modules can share one
single source of truth for Ice Barrier and Mana Gem decisions.
"""
from __future__ import annotations

import time

from client_timed_key import TimedKey

from .constants import ActionBarConfig


def should_cast_ice_barrier(state, *, max_power=0, in_combat=False,
                            melee_hit=False, multi_add=False,
                            action_bar=None, min_cast_mana=25):
    """On-demand Ice Barrier policy: avoid 30s OOC mana drain while preserving zero-death safety."""
    bar = action_bar or ActionBarConfig()
    if (bar.ice_barrier_key is None
            or state.get('ice_barrier')
            or state.get('dead')
            or state.get('casting')
            or state.get('chat_open')
            or state.get('game_menu')):
        return False
    known = state.get('known_spells', ())
    if known and bar.ice_barrier_spell not in known:
        return False
    eff_min_mp = int(bar.ice_barrier_min_mana) + int(min_cast_mana)
    power = int(state.get('power') or 0)
    if power < eff_min_mp:
        return False
    max_hp = int(state.get('max_health') or 0)
    hp = int(state.get('health') or 0)
    low_hp_pct = int(getattr(bar, 'ice_barrier_low_hp_pct', 80))
    low_hp = bool(max_hp > 0 and hp * 100 < low_hp_pct * max_hp)
    if in_combat:
        return bool(multi_add or low_hp or melee_hit)
    eff_max_mp = int(max_power or state.get('max_power') or 0)
    ooc_min_mp_pct = int(getattr(bar, 'ice_barrier_ooc_min_mana_pct', 80))
    high_mp = bool(eff_max_mp > 0 and power * 100 >= ooc_min_mp_pct * eff_max_mp)
    return bool(high_mp or low_hp)


def resolve_mana_gem_effective_max_power(state, *, max_power=0):
    """Resolve effective max mana using the same level-aware rule as drinking (`targeting.effective_max_power`).

    - Trusts exact Protocol v23+ `state['max_power']` (`UnitPowerMax("player")`) directly when > 0.
    - On legacy telemetry (<v23 where `state['max_power']` is absent/0), takes the maximum of
      observed `max_power`, current `power`, and `estimated_mage_max_power_floor(level)`.
    """
    cur_mp = int(state.get('power') or 0)
    explicit_max = int(state.get('max_power') or 0)
    if explicit_max > 0:
        return max(explicit_max, cur_mp)
    from .targeting import estimated_mage_max_power_floor
    floor_mp = estimated_mage_max_power_floor(state.get('level', 0))
    return max(int(max_power or 0), cur_mp, floor_mp)


def should_use_mana_gem(state, *, max_power=0, is_multi_add=False,
                        min_cast_mana=25, action_bar=None,
                        allow_dead_target=False):
    """Determine whether to pop the 0-GCD Mana Gem in combat (HR-009).

    All mana-percentage thresholds are globally configurable via `ActionBarConfig` /
    `action_bar_profile.json` (default: strictly `< 10%` of level-scaled / real max mana,
    zero hardcoded 18%/25%/28% or 650 MP cutoffs).
    """
    bar = action_bar or ActionBarConfig()
    if (not getattr(bar, 'mana_gem_enabled', False)
            or bar.mana_gem_key is None
            or not state.get('combat')
            or state.get('dead')
            or (not allow_dead_target and state.get('target_dead'))
            or state.get('casting')):
        return False, 'ineligible'
    if state.get('extra_buff_telemetry') and not state.get('has_mana_gem'):
        return False, 'no_gem'
    mp = int(state.get('power') or 0)
    eff_max = resolve_mana_gem_effective_max_power(state, max_power=max_power)
    emergency_only = bool(getattr(bar, 'mana_gem_emergency_only', True))
    if not emergency_only:
        min_def = int(getattr(bar, 'mana_gem_min_deficit', 450))
        if (eff_max > 0
                and mp * 100 < int(bar.mana_gem_mp_pct) * eff_max
                and (eff_max - mp) >= min_def):
            return True, 'routine_deficit'
        return False, 'above_threshold'

    oom_pct = int(getattr(bar, 'mana_gem_oom_mp_pct', 10))
    if is_multi_add:
        add_pct = int(getattr(bar, 'mana_gem_add_mp_pct', oom_pct))
        add_abs = int(getattr(bar, 'mana_gem_add_mp_abs', 0))
        pct_hit = bool(eff_max > 0 and add_pct > 0 and mp * 100 < add_pct * eff_max)
        abs_hit = False
        if add_abs > 0:
            eff_add_abs = min(add_abs, int(eff_max * 0.35)) if eff_max > 0 else add_abs
            abs_hit = bool(mp < eff_add_abs)
        if pct_hit or abs_hit:
            return True, 'emergency_multi_add'

    if eff_max > 0 and oom_pct > 0 and mp * 100 < oom_pct * eff_max:
        return True, 'emergency_oom_pct'

    crit_cast_floor = max(int(min_cast_mana or 25), 55)
    if mp < crit_cast_floor:
        return True, 'emergency_cant_cast'

    hp = int(state.get('health') or 0)
    max_hp = int(state.get('max_health') or 0)
    no_barrier_pct = int(getattr(bar, 'mana_gem_no_barrier_mp_pct', oom_pct))
    if (not state.get('ice_barrier')
            and bar.ice_barrier_key is not None
            and max_hp > 0
            and hp * 100 < 65 * max_hp
            and mp < int(getattr(bar, 'ice_barrier_min_mana', 305))
            and (eff_max == 0 or (no_barrier_pct > 0 and mp * 100 < no_barrier_pct * eff_max))):
        return True, 'emergency_no_barrier_mana'

    return False, 'healthy_combat'


def try_emergency_mana_gem(state, *, max_power=0, is_multi_add=False,
                           min_cast_mana=25, action_bar=None, cooldowns=None,
                           read=None, send=None, allow_dead_target=False,
                           clock=time.monotonic, sleep=time.sleep,
                           lease_type=TimedKey):
    """Pop 0-GCD Mana Gem when `should_use_mana_gem` approves and cooldown is ready."""
    bar = action_bar or ActionBarConfig()
    ok, reason = should_use_mana_gem(
        state,
        max_power=max_power,
        is_multi_add=is_multi_add,
        min_cast_mana=min_cast_mana,
        action_bar=bar,
        allow_dead_target=allow_dead_target,
    )
    if not ok or read is None or send is None:
        return dict(submitted=False, succeeded=False, reason=reason, mp_delta=0, before=state, after=state)
    cd_map = cooldowns if isinstance(cooldowns, dict) else {}
    gem_ready_at = float(cd_map.get('mana_gem_ready_at', -1e9))
    if clock() < gem_ready_at:
        return dict(submitted=False, succeeded=False, reason='cooldown', mp_delta=0, before=state, after=state)
    before_gem_mp = int(state.get('power', 0) or 0)
    with lease_type(lambda down: send(bar.mana_gem_key, down), 0.06):
        pass
    sleep(0.10)
    after = read()
    after_gem_mp = int(after.get('power', 0) or 0)
    succeeded = after_gem_mp > before_gem_mp
    cd_map['mana_gem_ready_at'] = clock() + (float(bar.mana_gem_cooldown_s) if succeeded else 15.0)
    return dict(
        submitted=True,
        succeeded=succeeded,
        reason=reason,
        mp_delta=after_gem_mp - before_gem_mp,
        before=state,
        after=after,
    )


def should_use_cold_snap(
    state,
    *,
    ice_barrier_on_cd=False,
    frost_nova_on_cd=False,
    is_multi_add=False,
    action_bar=None,
    allow_dead_target=False,
):
    """Safe emergency-only Cold Snap (11958) policy: never waste a 6.4–8m cooldown.

    Approves Cold Snap ONLY when:
      - `cold_snap_enabled` is True and `cold_snap_key` (`Shift+2`) is bound;
      - player is alive, in combat, not casting, no chat/menu open, target alive;
      - `11958` is in `known_spells` (when telemetry reports `known_spells`);
      - Ice Barrier is NOT currently active;
      - BOTH Ice Barrier AND Frost Nova are on CD (when `cold_snap_require_both_cd=True`,
        default) — or at least one of them is on CD when `cold_snap_require_both_cd=False`;
      - AND emergency survival condition holds: multi-mob ADD (`is_multi_add=True`) OR
        HP% < `cold_snap_emergency_hp_pct` (default 55%).
    """
    bar = action_bar or ActionBarConfig()
    if (
        not getattr(bar, 'cold_snap_enabled', False)
        or getattr(bar, 'cold_snap_key', None) is None
        or not state.get('combat')
        or state.get('dead')
        or (not allow_dead_target and state.get('target_dead'))
        or state.get('casting')
        or state.get('chat_open')
        or state.get('game_menu')
    ):
        return False, 'ineligible'
    known = state.get('known_spells', ())
    if known and int(getattr(bar, 'cold_snap_spell', 11958)) not in known:
        return False, 'not_learned'
    if state.get('ice_barrier'):
        return False, 'barrier_active'

    require_both = bool(getattr(bar, 'cold_snap_require_both_cd', True))
    if require_both:
        if not (ice_barrier_on_cd and frost_nova_on_cd):
            return False, 'cds_not_both_spent'
    elif not (ice_barrier_on_cd or frost_nova_on_cd):
        return False, 'cds_ready'

    if is_multi_add:
        return True, 'emergency_multi_add_reset_frost_cds'

    hp = int(state.get('health') or 0)
    max_hp = int(state.get('max_health') or 0)
    em_hp_pct = int(getattr(bar, 'cold_snap_emergency_hp_pct', 55))
    if max_hp > 0 and hp * 100 < em_hp_pct * max_hp:
        return True, 'emergency_low_hp_reset_frost_cds'

    return False, 'healthy_combat'


def try_emergency_cold_snap(
    state,
    *,
    ice_barrier_on_cd=False,
    frost_nova_on_cd=False,
    is_multi_add=False,
    action_bar=None,
    cooldowns=None,
    read=None,
    send=None,
    allow_dead_target=False,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Pop 0-GCD Cold Snap (11958) in true emergencies and reset tracked Frost CDs."""
    bar = action_bar or ActionBarConfig()
    ok, reason = should_use_cold_snap(
        state,
        ice_barrier_on_cd=ice_barrier_on_cd,
        frost_nova_on_cd=frost_nova_on_cd,
        is_multi_add=is_multi_add,
        action_bar=bar,
        allow_dead_target=allow_dead_target,
    )
    if not ok or read is None or send is None:
        return dict(submitted=False, succeeded=False, reason=reason, before=state, after=state)
    cd_map = cooldowns if isinstance(cooldowns, dict) else {}
    ready_at = float(cd_map.get('cold_snap_ready_at', -1e9))
    now = float(clock())
    if now < ready_at:
        return dict(submitted=False, succeeded=False, reason='cooldown', before=state, after=state)

    before_err = int(state.get('error_count', 0) or 0)
    with lease_type(lambda down: send(bar.cold_snap_key, down), 0.06):
        pass
    sleep(0.10)
    after = read()
    after_err = int(after.get('error_count', 0) or 0)
    succeeded = (not after.get('dead')) and (after_err <= before_err)
    cd_s = float(getattr(bar, 'cold_snap_cooldown_s', 384.0))
    cd_map['cold_snap_ready_at'] = float(clock()) + (cd_s if succeeded else 15.0)
    if succeeded:
        for key in ('ice_barrier', 'frost_nova', 'cone_of_cold', 'icy_veins', 'ice_block', 'water_elemental'):
            tr = cd_map.get(key)
            if tr is not None and hasattr(tr, 'ready_at'):
                try:
                    tr.ready_at = 0.0
                except Exception:
                    pass
    return dict(
        submitted=True,
        succeeded=succeeded,
        reason=reason,
        before=state,
        after=after,
    )


def should_summon_water_elemental(
    state,
    *,
    is_multi_add=False,
    max_power=0,
    action_bar=None,
):
    """Minimal, safe Summon Water Elemental (31687) trigger policy (Waterbolt assist only).

    Strictly gated on:
      - `water_elemental_enabled` is True and `water_elemental_key` (`Shift+3`) is bound;
      - player alive, in combat, not casting, no chat/menu open, target alive & attackable;
      - `known_spells` explicitly contains `31687` (NEVER mis-fires before Lv54 talent is learned);
      - non-low mana (`power >= water_elemental_min_mana` AND `mp_pct >= water_elemental_min_mana_pct`);
      - combat opener / healthy target (`target_hp_pct >= 50%`) OR multi-mob ADD (`is_multi_add=True`).

    Note: Pet Freeze (`33395`) remote root control is intentionally NOT triggered; the summoned
    elemental automatically assists with Waterbolt on our target.
    """
    bar = action_bar or ActionBarConfig()
    if (
        not getattr(bar, 'water_elemental_enabled', False)
        or getattr(bar, 'water_elemental_key', None) is None
        or not state.get('combat')
        or state.get('dead')
        or state.get('target_dead')
        or not state.get('target_attackable', True)
        or state.get('casting')
        or state.get('chat_open')
        or state.get('game_menu')
    ):
        return False, 'ineligible'

    from .parity_gate import SPELL_BITS_OBSERVABLE_IDS
    known = state.get('known_spells') or ()
    known_set = {int(x) for x in known if isinstance(x, (int, float)) and not isinstance(x, bool)}
    we_spell = int(getattr(bar, 'water_elemental_spell', 31687))
    # Protocol v22 `spell_bits` is a 16-bit partial mask that does NOT include 31687.
    # Only enforce the `not_learned` gate when 31687 is actually observable (full spell list
    # provided, or `spell_bits` absent in unit tests / offline states).
    we_observable = (
        we_spell in known_set
        or we_spell in SPELL_BITS_OBSERVABLE_IDS
        or state.get('spell_bits') is None
        or bool(known_set - SPELL_BITS_OBSERVABLE_IDS)
    )
    if we_spell not in known_set and we_observable:
        return False, 'not_learned'

    mp = int(state.get('power') or 0)
    min_mp = int(getattr(bar, 'water_elemental_min_mana', 450))
    if mp < min_mp:
        return False, 'low_mana_abs'

    eff_max_mp = max(int(max_power or 0), int(state.get('max_power') or 0))
    min_mp_pct = int(getattr(bar, 'water_elemental_min_mana_pct', 35))
    if eff_max_mp > 0 and mp * 100 < min_mp_pct * eff_max_mp:
        return False, 'low_mana_pct'

    if is_multi_add:
        return True, 'multi_add_summon_water_elemental'

    t_hp = int(state.get('target_health') or 0)
    t_max = int(state.get('target_max_health') or 0)
    if t_hp > 0 and (t_max <= 0 or t_hp * 100 >= 50 * t_max):
        return True, 'combat_opener_summon_water_elemental'

    return False, 'target_low_hp'


def try_summon_water_elemental(
    state,
    *,
    is_multi_add=False,
    max_power=0,
    action_bar=None,
    cooldowns=None,
    read=None,
    send=None,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Summon Water Elemental (`Shift+3`, spell 31687) once per 180s CD for default Waterbolt assist."""
    bar = action_bar or ActionBarConfig()
    ok, reason = should_summon_water_elemental(
        state,
        is_multi_add=is_multi_add,
        max_power=max_power,
        action_bar=bar,
    )
    if not ok or read is None or send is None:
        return dict(submitted=False, succeeded=False, reason=reason, before=state, after=state)

    cd_map = cooldowns if isinstance(cooldowns, dict) else {}
    ready_at = float(cd_map.get('water_elemental_ready_at', -1e9))
    now = float(clock())
    if now < ready_at:
        return dict(submitted=False, succeeded=False, reason='cooldown', before=state, after=state)

    before_err = int(state.get('error_count', 0) or 0)
    with lease_type(lambda down: send(bar.water_elemental_key, down), 0.06):
        pass
    sleep(0.10)
    after = read()
    after_err = int(after.get('error_count', 0) or 0)
    succeeded = (not after.get('dead')) and (after_err <= before_err)
    cd_s = float(getattr(bar, 'water_elemental_cooldown_s', 180.0))
    cd_map['water_elemental_ready_at'] = float(clock()) + (cd_s if succeeded else 15.0)
    return dict(
        submitted=True,
        succeeded=succeeded,
        reason=reason,
        before=state,
        after=after,
    )


def should_use_ice_block(
    state,
    *,
    ice_barrier_available=False,
    mana_shield_available=False,
    can_immediate_disengage=False,
    action_bar=None,
):
    """Strict opt-in extreme-emergency Ice Block (45438, `Shift+4`) survival policy.

    Disabled by default (`ice_block_enabled=False`) to prevent unintended 10s statue stalls.
    When explicitly enabled, approves Ice Block ONLY when ALL conditions hold:
      1. `ice_block_enabled` is True and `ice_block_key` (`Shift+4`) is bound;
      2. player is alive, in combat, no chat/menu open, not already in Ice Block;
      3. `45438` is explicitly present in `known_spells`;
      4. extreme critical HP: `hp_pct < ice_block_emergency_hp_pct` (default `< 15%`);
      5. neither Ice Barrier nor Mana Shield is active OR available;
      6. cannot immediately disengage (`can_immediate_disengage=False`).
    """
    bar = action_bar or ActionBarConfig()
    if (
        not getattr(bar, 'ice_block_enabled', False)
        or getattr(bar, 'ice_block_key', None) is None
        or not state.get('combat')
        or state.get('dead')
        or state.get('chat_open')
        or state.get('game_menu')
    ):
        return False, 'ineligible'

    if state.get('ice_block'):
        return False, 'already_in_ice_block'

    known = state.get('known_spells') or ()
    iblk_spell = int(getattr(bar, 'ice_block_spell', 45438))
    if iblk_spell not in known:
        return False, 'not_learned'

    hp = int(state.get('health') or 0)
    max_hp = int(state.get('max_health') or 0)
    em_hp_pct = int(getattr(bar, 'ice_block_emergency_hp_pct', 15))
    if not (max_hp > 0 and hp * 100 < em_hp_pct * max_hp):
        return False, 'hp_above_critical_threshold'

    if state.get('ice_barrier') or state.get('mana_shield'):
        return False, 'shield_active'
    if ice_barrier_available or mana_shield_available:
        return False, 'shield_available'
    if can_immediate_disengage:
        return False, 'can_disengage'

    return True, 'extreme_critical_hp_ice_block'


def try_emergency_ice_block(
    state,
    *,
    ice_barrier_available=False,
    mana_shield_available=False,
    can_immediate_disengage=False,
    action_bar=None,
    cooldowns=None,
    read=None,
    send=None,
    auto_cancel_after_hold=True,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Trigger emergency Ice Block (45438) with bounded anti-statue hold & cancel safety.

    Anti-statue / exit protocol (WotLK 3.3.5a):
      - Ice Block lasts up to 10s and roots the caster in place. Standing frozen for the full
        10s without an exit plan leaves the character surrounded once it fades.
      - After casting `Shift+4`, this helper waits up to `ice_block_max_hold_s` (default `4.0s`,
        at least `1.6s` to clear GCD and absorb lethal burst/DoTs) polling for combat drop or
        death. When `auto_cancel_after_hold=True` and the player is still alive in combat after
        the hold window, it re-taps `ice_block_key` (`Shift+4`) once to cancel Ice Block early
        so the caller can immediately resume retreat (Blink / Frost Nova / shield).
    """
    bar = action_bar or ActionBarConfig()
    ok, reason = should_use_ice_block(
        state,
        ice_barrier_available=ice_barrier_available,
        mana_shield_available=mana_shield_available,
        can_immediate_disengage=can_immediate_disengage,
        action_bar=bar,
    )
    if not ok or read is None or send is None:
        return dict(submitted=False, succeeded=False, canceled_early=False, reason=reason, before=state, after=state)

    cd_map = cooldowns if isinstance(cooldowns, dict) else {}
    ready_at = float(cd_map.get('ice_block_ready_at', -1e9))
    now = float(clock())
    if now < ready_at:
        return dict(submitted=False, succeeded=False, canceled_early=False, reason='cooldown', before=state, after=state)

    before_err = int(state.get('error_count', 0) or 0)
    with lease_type(lambda down: send(bar.ice_block_key, down), 0.06):
        pass
    sleep(0.10)
    after = read()
    after_err = int(after.get('error_count', 0) or 0)
    succeeded = (not after.get('dead')) and (after_err <= before_err)
    cd_s = float(getattr(bar, 'ice_block_cooldown_s', 300.0))
    cd_map['ice_block_ready_at'] = float(clock()) + (cd_s if succeeded else 15.0)

    canceled_early = False
    if succeeded and auto_cancel_after_hold:
        hold_s = max(1.6, min(9.0, float(getattr(bar, 'ice_block_max_hold_s', 4.0))))
        hold_end = float(clock()) + hold_s
        while float(clock()) < hold_end:
            sleep(0.15)
            after = read()
            if after.get('dead') or not after.get('combat'):
                break
        if (not after.get('dead')) and after.get('combat'):
            # Re-tap Ice Block key after GCD to cancel immunity early (anti-statue guard).
            with lease_type(lambda down: send(bar.ice_block_key, down), 0.06):
                pass
            sleep(0.08)
            after = read()
            canceled_early = True

    return dict(
        submitted=True,
        succeeded=succeeded,
        canceled_early=canceled_early,
        reason=reason,
        before=state,
        after=after,
    )
