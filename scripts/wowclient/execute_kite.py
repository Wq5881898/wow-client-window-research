"""Pluggable single-mob execute-kite finisher module.

Triggers strictly when a **single** live enemy (e.g. an enraged last mob from
a 2-mob pull) drops the player below the normal retreat HP threshold, while:
  1. Only one live attacker remains (never triggers on 2+ mobs / active adds).
  2. Enemy HP is within the bounded execute burst window
     (`<= max_bolts * est_frostbolt_dmg + est_fire_blast_dmg`).
  3. Player effective HP (`health + shield_absorb`) is **strictly greater** than
     `target_health`.

When triggered (once per fight, fixed bounded window):
  1. **Frost Nova** (if ready & mana allows)
  2. **Blink** away along safe heading (if ready & mana allows)
  3. **Shield**: cast **Ice Barrier** first; if unavailable/on CD, cast **Mana Shield**
  4. **Finish**: up to `max_bolts` (default `2`) **Frostbolts** + **Fire Blast**
  5. If target still alive after `max_bolts` (or a 2nd mob adds), return
     retreat signal immediately (never loops or renews window).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any, Callable

from .constants import (
    ActionBarConfig,
    SPELL_FIRE_BLAST,
    SPELL_FROSTBOLT,
    SPELL_FROST_NOVA,
    SPELL_ICE_BARRIER,
    SPELL_MANA_SHIELD,
)


DEFAULT_ICE_BARRIER_ABSORB = 818   # Lv58 Ice Barrier Rank 4
DEFAULT_MANA_SHIELD_ABSORB = 570   # Lv52 Mana Shield Rank 5
DEFAULT_EST_FROSTBOLT_DMG = 610    # Lv58 Frostbolt Rank 10 baseline hit
DEFAULT_EST_FIRE_BLAST_DMG = 430   # Lv58 Fire Blast baseline hit

# WotLK 3.3.5a base shield absorption by character level (conservative base values, no SP inflation).
_MANA_SHIELD_RANK_TABLE = (
    (60, 715),
    (52, 570),
    (44, 390),
    (36, 300),
    (28, 210),
    (20, 120),
)
_ICE_BARRIER_RANK_TABLE = (
    (58, 818),
    (52, 699),
    (46, 568),
    (40, 454),
)


def estimate_level_shield_absorb(level: int, *, kind: str = 'mana_shield') -> int:
    """Return conservative WoW 3.3.5a base absorb for Ice Barrier or Mana Shield at `level`."""
    lvl = int(level or 0)
    table = _ICE_BARRIER_RANK_TABLE if kind == 'ice_barrier' else _MANA_SHIELD_RANK_TABLE
    if lvl <= 0:
        return DEFAULT_ICE_BARRIER_ABSORB if kind == 'ice_barrier' else DEFAULT_MANA_SHIELD_ABSORB
    for req_lvl, absorb in table:
        if lvl >= req_lvl:
            return absorb
    return 0


def resolve_execute_kite_config(
    state: dict,
    *,
    observed_hit: int = 0,
    ema_frostbolt_dmg: float = 0.0,
    fire_blast_ready: bool = True,
    max_bolts: int = 2,
    window_s: float = 9.0,
) -> ExecuteKiteConfig:
    """Build a level- and live-damage-scaled `ExecuteKiteConfig` (never hard-coded Lv58 values)."""
    lvl = int(state.get('level') or 0)
    obs = max(int(observed_hit or 0), int(round(ema_frostbolt_dmg or 0)))
    if obs > 0:
        est_fb = obs
    elif lvl > 0:
        est_fb = max(45, int(round(lvl * 4.8)))
    else:
        est_fb = DEFAULT_EST_FROSTBOLT_DMG
    est_fblast = int(round(est_fb * 0.70)) if fire_blast_ready else 0
    ib_abs = estimate_level_shield_absorb(lvl, kind='ice_barrier')
    ms_abs = estimate_level_shield_absorb(lvl, kind='mana_shield')
    min_mana = max(60, min(220, int(lvl * 4))) if lvl > 0 else 220
    return ExecuteKiteConfig(
        enabled=True,
        max_bolts=max_bolts,
        ice_barrier_absorb=ib_abs,
        mana_shield_absorb=ms_abs,
        est_frostbolt_dmg=est_fb,
        est_fire_blast_dmg=est_fblast,
        min_mana_to_start=min_mana,
        window_s=window_s,
    )


@dataclass(frozen=True)
class ExecuteKiteConfig:
    """Bounded configuration for single-mob execute-kite finishing."""
    enabled: bool = True
    max_bolts: int = 2
    ice_barrier_absorb: int = DEFAULT_ICE_BARRIER_ABSORB
    mana_shield_absorb: int = DEFAULT_MANA_SHIELD_ABSORB
    est_frostbolt_dmg: int = DEFAULT_EST_FROSTBOLT_DMG
    est_fire_blast_dmg: int = DEFAULT_EST_FIRE_BLAST_DMG
    min_mana_to_start: int = 220
    window_s: float = 9.0


@dataclass
class ExecuteKiteDecision:
    should_kite: bool
    reason: str
    effective_hp: int
    target_hp: int
    shield_absorb: int
    max_execute_dmg: int
    remaining_attackers: int


def estimate_shield_absorb(
    state: dict,
    *,
    ice_barrier_available: bool = False,
    mana_shield_available: bool = False,
    config: ExecuteKiteConfig | None = None,
) -> int:
    """Return total active + immediately castable shield absorption in HP."""
    cfg = config or ExecuteKiteConfig()
    if state.get('ice_barrier'):
        return int(cfg.ice_barrier_absorb)
    if state.get('mana_shield'):
        return int(cfg.mana_shield_absorb)
    if ice_barrier_available:
        return int(cfg.ice_barrier_absorb)
    if mana_shield_available:
        return int(cfg.mana_shield_absorb)
    return 0


def should_trigger_execute_kite(
    state: dict,
    guid: str,
    *,
    multiple: bool = False,
    remaining_attackers: int | None = None,
    observed_hit: int = 0,
    already_used: bool = False,
    ice_barrier_available: bool = False,
    mana_shield_available: bool = False,
    config: ExecuteKiteConfig | None = None,
) -> ExecuteKiteDecision:
    """Evaluate strictly whether single-mob execute-kite should engage instead of retreating."""
    cfg = config or ExecuteKiteConfig()
    hp = int(state.get('health') or 0)
    target_hp = int(state.get('target_health') or 0)
    rem = int(remaining_attackers) if remaining_attackers is not None else (2 if multiple else 1)
    est_bolt = max(int(observed_hit or 0), int(cfg.est_frostbolt_dmg))
    max_exec = int(cfg.max_bolts) * est_bolt + int(cfg.est_fire_blast_dmg)
    absorb = estimate_shield_absorb(
        state,
        ice_barrier_available=ice_barrier_available,
        mana_shield_available=mana_shield_available,
        config=cfg,
    )
    eff_hp = hp + absorb

    def _deny(reason: str) -> ExecuteKiteDecision:
        return ExecuteKiteDecision(
            should_kite=False,
            reason=reason,
            effective_hp=eff_hp,
            target_hp=target_hp,
            shield_absorb=absorb,
            max_execute_dmg=max_exec,
            remaining_attackers=rem,
        )

    if not cfg.enabled:
        return _deny('disabled')
    if already_used:
        return _deny('already_used')
    if state.get('dead') or not state.get('combat'):
        return _deny('not_in_combat')
    if multiple or rem > 1:
        return _deny('multiple_attackers')
    if (not state.get('target_exists')
            or state.get('target_dead')
            or not state.get('target_attackable')
            or state.get('target_guid') != guid):
        return _deny('target_mismatch')
    if target_hp <= 0:
        return _deny('target_hp_unknown')
    if int(state.get('power') or 0) < int(cfg.min_mana_to_start):
        return _deny('insufficient_mana')
    if target_hp > max_exec:
        return _deny('above_execute_line')
    if eff_hp <= target_hp:
        return _deny('effective_hp_not_above_target')
    return ExecuteKiteDecision(
        should_kite=True,
        reason='execute_kite_ready',
        effective_hp=eff_hp,
        target_hp=target_hp,
        shield_absorb=absorb,
        max_execute_dmg=max_exec,
        remaining_attackers=rem,
    )


def run_execute_kite(
    state: dict,
    guid: str,
    *,
    read: Callable[[], dict],
    running: Callable[[], bool],
    multiple: Callable[[dict, str], bool],
    cast_nova: Callable[[dict], tuple[bool, dict]] | None = None,
    kite_blink: Callable[[dict], tuple[bool, dict]] | None = None,
    cast_ice_barrier: Callable[[dict], tuple[bool, dict]] | None = None,
    cast_mana_shield: Callable[[dict], tuple[bool, dict]] | None = None,
    cast_frostbolt: Callable[[dict], tuple[bool, dict]] | None = None,
    cast_fire_blast: Callable[[dict], tuple[bool, dict]] | None = None,
    config: ExecuteKiteConfig | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str, dict, dict[str, Any]]:
    """Run the bounded single-mob execute-kite sequence.

    Returns ``(outcome, latest_state, record)`` where ``outcome`` is one of:
      - ``'killed'``: target died or combat ended cleanly.
      - ``'aborted_add'``: a 2nd mob added mid-execute -> caller retreats immediately.
      - ``'budget_exhausted_retreat'``: `max_bolts` Frostbolts finished and target lives -> retreat.
      - ``'aborted_safety'``: stopped/dead/target switched/window expired.
    """
    cfg = config or ExecuteKiteConfig()
    deadline = clock() + float(cfg.window_s)
    rec: dict[str, Any] = {
        'steps': [],
        'nova': False,
        'blink': False,
        'shield': None,
        'frostbolts_cast': 0,
        'fire_blast_cast': False,
        'target_guid': guid,
    }
    cur = state
    start_xp = int(cur.get('xp') or 0)
    start_lvl = int(cur.get('level') or 0)

    def _done(s: dict) -> str | None:
        if not running():
            return 'aborted_safety'
        if s.get('dead'):
            return 'aborted_safety'
        if (s.get('target_dead')
                or not s.get('combat')
                or int(s.get('xp') or 0) > start_xp
                or int(s.get('level') or 0) != start_lvl):
            return 'killed'
        if multiple(s, guid):
            return 'aborted_add'
        if s.get('target_guid') != guid:
            return 'aborted_safety'
        if clock() >= deadline:
            return 'budget_exhausted_retreat'
        return None

    # 1. Frost Nova
    if cast_nova is not None:
        ok, cur = cast_nova(cur)
        rec['nova'] = bool(ok)
        if ok:
            rec['steps'].append('frost_nova')
        end = _done(cur)
        if end:
            return end, cur, rec

    # 2. Blink away
    if kite_blink is not None:
        ok, cur = kite_blink(cur)
        rec['blink'] = bool(ok)
        if ok:
            rec['steps'].append('blink')
        end = _done(cur)
        if end:
            return end, cur, rec

    # 3. Shield: prefer Ice Barrier, fallback to Mana Shield
    if not cur.get('ice_barrier') and not cur.get('mana_shield'):
        shielded = False
        if cast_ice_barrier is not None:
            ok, cur = cast_ice_barrier(cur)
            if ok:
                rec['shield'] = 'ice_barrier'
                rec['steps'].append('ice_barrier')
                shielded = True
            end = _done(cur)
            if end:
                return end, cur, rec
        if not shielded and cast_mana_shield is not None:
            ok, cur = cast_mana_shield(cur)
            if ok:
                rec['shield'] = 'mana_shield'
                rec['steps'].append('mana_shield')
            end = _done(cur)
            if end:
                return end, cur, rec
    elif cur.get('ice_barrier'):
        rec['shield'] = 'ice_barrier_active'
    elif cur.get('mana_shield'):
        rec['shield'] = 'mana_shield_active'

    # 4. Bounded burst: up to max_bolts (2) Frostbolts + Fire Blast
    for _ in range(max(1, int(cfg.max_bolts))):
        end = _done(cur)
        if end:
            return end, cur, rec
        if cast_frostbolt is None:
            break
        ok, cur = cast_frostbolt(cur)
        if ok:
            rec['frostbolts_cast'] += 1
            rec['steps'].append('frostbolt')
        end = _done(cur)
        if end:
            return end, cur, rec
        if not ok:
            break

    # Optional Fire Blast execute finisher after Frostbolts
    if cast_fire_blast is not None:
        ok, cur = cast_fire_blast(cur)
        if ok:
            rec['fire_blast_cast'] = True
            rec['steps'].append('fire_blast')
        end = _done(cur)
        if end:
            return end, cur, rec

    cur = read()
    end = _done(cur)
    if end:
        return end, cur, rec
    return 'budget_exhausted_retreat', cur, rec
