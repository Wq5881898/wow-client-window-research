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


def should_use_mana_gem(state, *, max_power=0, is_multi_add=False,
                        min_cast_mana=25, action_bar=None,
                        allow_dead_target=False):
    """Determine whether to pop the 0-GCD Mana Gem in combat (HR-009)."""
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
    eff_max = max(int(max_power or 0), int(state.get('max_power') or 0))
    emergency_only = bool(getattr(bar, 'mana_gem_emergency_only', True))
    if not emergency_only:
        min_def = int(getattr(bar, 'mana_gem_min_deficit', 450))
        if (eff_max > 0
                and mp * 100 < int(bar.mana_gem_mp_pct) * eff_max
                and (eff_max - mp) >= min_def):
            return True, 'routine_deficit'
        return False, 'above_threshold'

    if is_multi_add:
        add_pct = int(getattr(bar, 'mana_gem_add_mp_pct', 28))
        add_abs = int(getattr(bar, 'mana_gem_add_mp_abs', 650))
        eff_add_abs = min(add_abs, int(eff_max * 0.35)) if eff_max > 0 else add_abs
        if (eff_max > 0 and mp * 100 < add_pct * eff_max) or mp < eff_add_abs:
            return True, 'emergency_multi_add'

    oom_pct = int(getattr(bar, 'mana_gem_oom_mp_pct', 18))
    if eff_max > 0 and mp * 100 < oom_pct * eff_max:
        return True, 'emergency_oom_pct'

    crit_cast_floor = max(int(min_cast_mana or 25), 55)
    if mp < crit_cast_floor:
        return True, 'emergency_cant_cast'

    hp = int(state.get('health') or 0)
    max_hp = int(state.get('max_health') or 0)
    if (not state.get('ice_barrier')
            and bar.ice_barrier_key is not None
            and max_hp > 0
            and hp * 100 < 65 * max_hp
            and mp < int(getattr(bar, 'ice_barrier_min_mana', 305))
            and (eff_max == 0 or mp * 100 < 25 * eff_max)):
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
