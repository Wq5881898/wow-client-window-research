"""Pluggable, config-driven Frost Mage wand finisher module.

Implements classic WoW 3.3.5a Frost Mage leveling best practice: when a single
mob is nearly dead (default ``<= 5%`` HP, optionally capped by absolute HP),
player health is comfortable, and instant-cast Fire Blast is on cooldown,
finish the mob with a zero-mana Wand ``Shoot`` instead of committing a full
Frostbolt cast.

Design principles:
  - 100% config-driven (``WandFinisherConfig`` frozen dataclass, zero hardcoding).
  - Safe by default (``enabled=False``, ``wand_key=None``) until the user binds
    a Shoot key in ``action_bar_profile.json``.
  - Pure decision function (``should_use_wand_finisher``) and pure bounded
    executor (``try_wand_finish``) with injectable I/O callbacks for deterministic
    testing and clean integration.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import time
from typing import Any, Callable


WAND_MAX_RANGE_YD: float = 30.0
DEFAULT_POLL_INTERVAL_S: float = 0.2


def estimate_wand_shot_damage(level: int) -> int:
    """Conservative level-scaled single wand shot damage estimate for 2-shot execute gating."""
    lvl = max(1, int(level or 1))
    return max(15, int(round(lvl * 1.9)))


@dataclass(frozen=True)
class WandFinisherConfig:
    """Frozen configuration for single-mob wand execute finishing."""

    enabled: bool = False
    wand_key: str | None = None
    target_hp_pct_max: float = 5.0
    target_hp_abs_max: int | None = None
    auto_two_shot_threshold: bool = False
    two_shot_hp_pct_cap: float = 20.0
    min_player_hp_pct: float = 50.0
    max_attackers: int = 1
    require_in_range: bool = True
    fire_blast_on_cd: bool = True
    max_shots: int = 2
    shoot_wait_s: float = 1.6

    def to_dict(self) -> dict[str, Any]:
        """Serialize config to a plain dict for JSON/round-trip persistence."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> 'WandFinisherConfig':
        """Parse config from a dict (ignoring unknown keys; safe defaults on empty)."""
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise TypeError(
                f'WandFinisherConfig.from_dict expects dict or None, got {type(data).__name__}'
            )

        defaults = cls()

        if 'wand_key' in data:
            raw_key = data['wand_key']
        elif isinstance(data.get('keys'), dict) and 'wand_key' in data['keys']:
            raw_key = data['keys']['wand_key']
        else:
            raw_key = defaults.wand_key

        wand_key = None if raw_key is None else (str(raw_key).strip() or None)

        raw_abs = data.get('target_hp_abs_max', defaults.target_hp_abs_max)
        target_hp_abs_max = None if raw_abs is None else max(0, int(raw_abs))

        return cls(
            enabled=bool(data.get('enabled', defaults.enabled)),
            wand_key=wand_key,
            target_hp_pct_max=max(
                0.0, min(100.0, float(data.get('target_hp_pct_max', defaults.target_hp_pct_max)))
            ),
            target_hp_abs_max=target_hp_abs_max,
            auto_two_shot_threshold=bool(
                data.get('auto_two_shot_threshold', defaults.auto_two_shot_threshold)
            ),
            two_shot_hp_pct_cap=max(
                0.0, min(100.0, float(data.get('two_shot_hp_pct_cap', defaults.two_shot_hp_pct_cap)))
            ),
            min_player_hp_pct=max(
                0.0, min(100.0, float(data.get('min_player_hp_pct', defaults.min_player_hp_pct)))
            ),
            max_attackers=max(1, int(data.get('max_attackers', defaults.max_attackers))),
            require_in_range=bool(data.get('require_in_range', defaults.require_in_range)),
            fire_blast_on_cd=bool(data.get('fire_blast_on_cd', defaults.fire_blast_on_cd)),
            max_shots=max(1, int(data.get('max_shots', defaults.max_shots))),
            shoot_wait_s=max(0.0, float(data.get('shoot_wait_s', defaults.shoot_wait_s))),
        )


def _get_player_hp_pct(state: dict[str, Any]) -> float | None:
    """Compute player HP percentage from state telemetry, or None if unavailable."""
    max_hp = int(state.get('max_health') or 0)
    if max_hp > 0:
        hp = int(state.get('health') or 0)
        return (hp * 100.0) / max_hp
    if 'player_hp_pct' in state and state['player_hp_pct'] is not None:
        return float(state['player_hp_pct'])
    return None


def _get_target_hp_pct(state: dict[str, Any]) -> float | None:
    """Compute target HP percentage from state telemetry, or None if unavailable."""
    t_max = int(state.get('target_max_health') or 0)
    if t_max > 0:
        t_hp = int(state.get('target_health') or 0)
        return (t_hp * 100.0) / t_max
    if 'target_hp_pct' in state and state['target_hp_pct'] is not None:
        return float(state['target_hp_pct'])
    return None


def _is_target_in_range(state: dict[str, Any]) -> bool:
    """Return True if state telemetry confirms the target is in wand range."""
    for key in ('wand_in_range', 'in_range', 'target_in_range'):
        if key in state and state[key] is not None:
            return bool(state[key])

    dist_raw = state.get('target_distance')
    dist = float(dist_raw) if dist_raw is not None else 0.0
    has_valid_dist = 0.0 < dist < 1000.0

    if 'spell_range' in state and state['spell_range'] is not None:
        if int(state['spell_range']) != 1:
            return False
        if has_valid_dist and dist > WAND_MAX_RANGE_YD:
            return False
        return True

    if has_valid_dist:
        return dist <= WAND_MAX_RANGE_YD

    return False


def should_use_wand_finisher(
    state: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    fire_blast_ready: bool = False,
    attacker_count: int = 1,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
) -> tuple[bool, str]:
    """Pure decision gate for whether to execute a wand finish shot.

    Returns ``(True, 'wand_execute_ok')`` only when every safety, priority,
    range, and HP threshold gate passes; otherwise returns
    ``(False, '<specific_reason>')``.
    """
    if not cfg.enabled:
        return False, 'disabled'
    if not cfg.wand_key or not str(cfg.wand_key).strip():
        return False, 'no_wand_key'
    if not isinstance(state, dict):
        return False, 'invalid_state'
    if state.get('dead'):
        return False, 'player_dead'
    if not state.get('combat'):
        return False, 'not_in_combat'
    if state.get('chat_open') or state.get('game_menu'):
        return False, 'ui_blocked'
    if state.get('casting'):
        return False, 'player_casting'

    if 'target_exists' in state and not state.get('target_exists'):
        return False, 'no_target'
    if state.get('target_dead'):
        return False, 'target_dead'
    if 'target_attackable' in state and not state.get('target_attackable'):
        return False, 'target_not_attackable'

    raw_t_hp = state.get('target_health')
    if raw_t_hp is not None and int(raw_t_hp) <= 0:
        return False, 'target_dead'
    if raw_t_hp is None and 'target_hp_pct' not in state:
        return False, 'no_target'

    if int(cfg.max_shots) <= 0 or int(shots_used) >= int(cfg.max_shots):
        return False, 'max_shots_reached'

    if int(attacker_count) > int(cfg.max_attackers):
        return False, 'too_many_attackers'

    if cfg.fire_blast_on_cd and fire_blast_ready:
        return False, 'fire_blast_ready'

    if cfg.require_in_range and not _is_target_in_range(state):
        return False, 'out_of_range'

    player_hp_pct = _get_player_hp_pct(state)
    if player_hp_pct is None:
        return False, 'unknown_player_hp'
    if player_hp_pct + 1e-9 < float(cfg.min_player_hp_pct):
        return False, 'player_hp_too_low'

    target_hp_pct = _get_target_hp_pct(state)
    if target_hp_pct is None:
        return False, 'unknown_target_hp'
    two_shot_killable = False
    if cfg.auto_two_shot_threshold and raw_t_hp is not None and target_hp_pct <= float(cfg.two_shot_hp_pct_cap) + 1e-9:
        rem_shots = max(1, int(cfg.max_shots) - int(shots_used))
        if observed_wand_dmg is not None and float(observed_wand_dmg) > 0:
            est_shot = max(12.0, float(observed_wand_dmg))
        else:
            est_shot = float(estimate_wand_shot_damage(int(state.get('level') or 0)))
        if int(raw_t_hp) <= int(round(rem_shots * est_shot)):
            two_shot_killable = True
    if target_hp_pct > float(cfg.target_hp_pct_max) + 1e-9 and not two_shot_killable:
        return False, 'target_hp_pct_too_high'

    if cfg.target_hp_abs_max is not None:
        if raw_t_hp is None:
            return False, 'unknown_target_hp'
        if int(raw_t_hp) > int(cfg.target_hp_abs_max):
            return False, 'target_hp_abs_too_high'

    return True, 'wand_execute_ok'


def _check_tick_termination(
    cur: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    start_xp: int,
    start_level: int,
    target_guid: Any,
) -> tuple[str | None, bool]:
    """Inspect a fresh state snapshot on a wait tick.

    Returns ``(stop_reason, killed)`` where ``stop_reason`` is ``None`` if the
    finisher may safely continue waiting/shooting.
    """
    if not isinstance(cur, dict):
        return 'invalid_state', False
    if cur.get('dead'):
        return 'player_dead', False

    if cur.get('target_dead'):
        return 'target_killed', True
    if start_xp > 0 and int(cur.get('xp') or 0) > start_xp:
        return 'target_killed', True
    if start_level > 0 and int(cur.get('level') or 0) > start_level:
        return 'target_killed', True
    raw_t_hp = cur.get('target_health')
    if raw_t_hp is not None and int(raw_t_hp) <= 0 and cur.get('target_exists', True):
        return 'target_killed', True

    if not cur.get('combat'):
        return 'combat_exited', False
    if 'target_exists' in cur and not cur.get('target_exists'):
        return 'target_lost', False
    if target_guid and cur.get('target_guid') and cur.get('target_guid') != target_guid:
        return 'target_changed', False
    if 'target_attackable' in cur and not cur.get('target_attackable'):
        return 'target_not_attackable', False
    if cur.get('chat_open') or cur.get('game_menu'):
        return 'ui_blocked', False

    state_attackers = cur.get('attacker_count')
    if state_attackers is not None and int(state_attackers) > int(cfg.max_attackers):
        return 'too_many_attackers', False

    player_hp_pct = _get_player_hp_pct(cur)
    if player_hp_pct is not None and player_hp_pct + 1e-9 < float(cfg.min_player_hp_pct):
        return 'player_hp_too_low', False

    if cfg.require_in_range and not _is_target_in_range(cur):
        return 'out_of_range', False

    return None, False


def try_wand_finish(
    state: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    tap_key_fn: Callable[[str], Any],
    read_fn: Callable[[], dict[str, Any]],
    sleep_fn: Callable[[float], Any],
    clock_fn: Callable[[], float] = time.monotonic,
    fire_blast_ready: bool = False,
    attacker_count: int = 1,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
) -> dict[str, Any]:
    """Bounded executor that fires up to ``cfg.max_shots`` wand shots.

    Returns ``dict(used=bool, killed=bool, shots=int, reason=str, state=dict, observed_shot_dmg=int|None)``.
    On every wait tick, checks player death, target death, combat exit,
    player HP drop, range loss, UI block, and ``max_shots`` budget.
    """
    ok, reason = should_use_wand_finisher(
        state,
        cfg,
        fire_blast_ready=fire_blast_ready,
        attacker_count=attacker_count,
        shots_used=shots_used,
        observed_wand_dmg=observed_wand_dmg,
    )
    if not ok:
        return dict(used=False, killed=False, shots=0, reason=reason, state=state, observed_shot_dmg=None)

    wand_key = str(cfg.wand_key).strip()
    start_xp = int(state.get('xp') or 0)
    start_level = int(state.get('level') or 0)
    target_guid = state.get('target_guid')
    wait_s = max(0.0, float(cfg.shoot_wait_s))
    step_cap = max(0.01, float(poll_interval_s))
    remaining_budget = max(0, int(cfg.max_shots) - int(shots_used))

    cur = state
    shots_fired = 0
    observed_shot_dmg: int | None = None

    for shot_idx in range(remaining_budget):
        if shot_idx > 0:
            eff_attackers = (
                int(cur['attacker_count'])
                if isinstance(cur, dict) and cur.get('attacker_count') is not None
                else attacker_count
            )
            ok_next, reason_next = should_use_wand_finisher(
                cur,
                cfg,
                fire_blast_ready=fire_blast_ready,
                attacker_count=eff_attackers,
                shots_used=int(shots_used) + shots_fired,
                observed_wand_dmg=(observed_shot_dmg if observed_shot_dmg is not None else observed_wand_dmg),
            )
            if not ok_next:
                return dict(
                    used=shots_fired > 0,
                    killed=False,
                    shots=shots_fired,
                    reason=reason_next,
                    state=cur,
                    observed_shot_dmg=observed_shot_dmg,
                )

        hp_before_shot = int(cur.get('target_health') or 0) if isinstance(cur, dict) and cur.get('target_health') is not None else None
        tap_key_fn(wand_key)
        shots_fired += 1

        if wait_s <= 0.0:
            cur = read_fn()
            if hp_before_shot is not None and isinstance(cur, dict) and cur.get('target_health') is not None:
                delta_hp = hp_before_shot - int(cur.get('target_health') or 0)
                if delta_hp > 0:
                    observed_shot_dmg = delta_hp
            stop_reason, killed = _check_tick_termination(
                cur,
                cfg,
                start_xp=start_xp,
                start_level=start_level,
                target_guid=target_guid,
            )
            if stop_reason is not None:
                return dict(
                    used=True,
                    killed=killed,
                    shots=shots_fired,
                    reason=stop_reason,
                    state=cur,
                    observed_shot_dmg=observed_shot_dmg,
                )
            continue

        t0 = float(clock_fn())
        slept_s = 0.0
        while True:
            elapsed = max(float(clock_fn()) - t0, slept_s)
            remaining = wait_s - elapsed
            if remaining <= 1e-9:
                break
            dt = min(step_cap, remaining)
            sleep_fn(dt)
            slept_s += dt
            cur = read_fn()
            if hp_before_shot is not None and isinstance(cur, dict) and cur.get('target_health') is not None:
                delta_hp = hp_before_shot - int(cur.get('target_health') or 0)
                if delta_hp > 0:
                    observed_shot_dmg = delta_hp
            stop_reason, killed = _check_tick_termination(
                cur,
                cfg,
                start_xp=start_xp,
                start_level=start_level,
                target_guid=target_guid,
            )
            if stop_reason is not None:
                return dict(
                    used=True,
                    killed=killed,
                    shots=shots_fired,
                    reason=stop_reason,
                    state=cur,
                    observed_shot_dmg=observed_shot_dmg,
                )

        # Fail-safe: if first wand shot dealt 0 damage across full shoot_wait_s (e.g. Shoot unbound
        # or no wand equipped), fall back immediately to Frostbolt instead of wasting a 2nd GCD.
        if shot_idx == 0 and hp_before_shot is not None and observed_shot_dmg is None and wait_s >= 0.8:
            if isinstance(cur, dict) and cur.get('target_health') is not None and int(cur.get('target_health') or 0) >= hp_before_shot:
                return dict(
                    used=True,
                    killed=False,
                    shots=shots_fired,
                    reason='wand_no_damage',
                    state=cur,
                    observed_shot_dmg=None,
                )

    return dict(
        used=shots_fired > 0,
        killed=False,
        shots=shots_fired,
        reason='max_shots_reached',
        state=cur,
        observed_shot_dmg=observed_shot_dmg,
    )


__all__ = [
    'DEFAULT_POLL_INTERVAL_S',
    'WAND_MAX_RANGE_YD',
    'WandFinisherConfig',
    'estimate_wand_shot_damage',
    'should_use_wand_finisher',
    'try_wand_finish',
]
