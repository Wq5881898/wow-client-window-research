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
DEFAULT_PROJECTILE_WAIT_S: float = 0.75
DEFAULT_PROJECTILE_POLL_S: float = 0.05


def estimate_wand_shot_damage(level: int) -> int:
    """Conservative level-scaled single wand shot damage estimate before live observation.

    At Lv52, yields ~75 dmg/shot (~150 HP for 2 shots, ~225 HP for 3 shots), matching a
    mid-tier Lv45-52 wand (e.g. 56-104 avg 80) before live `observed_wand_dmg` EMA takes over.
    """
    lvl = max(1, int(level or 1))
    return max(15, int(round(lvl * 1.45)))


def estimate_primary_bolt_damage(level: int) -> int:
    """Conservative level-scaled non-crit Frostbolt/Fireball damage fallback when unobserved."""
    lvl = max(1, int(level or 1))
    return max(25, int(round(lvl * 7.0 - 20)))


@dataclass(frozen=True)
class WandFinisherConfig:
    """Frozen configuration for single-mob wand execute finishing."""

    enabled: bool = False
    wand_key: str | None = None
    target_hp_pct_max: float = 5.0
    target_hp_abs_max: int | None = None
    auto_two_shot_threshold: bool = False
    strict_shot_budget_cap: bool = False
    two_shot_hp_pct_cap: float = 20.0
    min_player_hp_pct: float = 50.0
    max_attackers: int = 1
    require_in_range: bool = True
    fire_blast_on_cd: bool = True
    prefer_wand_over_fire_blast_in_two_shot: bool = False
    max_shots: int = 2
    finish_extension_shots: int = 2
    shoot_wait_s: float = 1.6
    auto_repeat_shoot: bool = False
    projectile_wait_s: float = DEFAULT_PROJECTILE_WAIT_S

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
            strict_shot_budget_cap=bool(
                data.get('strict_shot_budget_cap', defaults.strict_shot_budget_cap)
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
            prefer_wand_over_fire_blast_in_two_shot=bool(
                data.get(
                    'prefer_wand_over_fire_blast_in_two_shot',
                    defaults.prefer_wand_over_fire_blast_in_two_shot,
                )
            ),
            max_shots=max(1, int(data.get('max_shots', defaults.max_shots))),
            finish_extension_shots=max(
                0,
                int(data.get('finish_extension_shots', defaults.finish_extension_shots)),
            ),
            shoot_wait_s=max(0.0, float(data.get('shoot_wait_s', defaults.shoot_wait_s))),
            auto_repeat_shoot=bool(data.get('auto_repeat_shoot', defaults.auto_repeat_shoot)),
            projectile_wait_s=max(0.0, float(data.get('projectile_wait_s', defaults.projectile_wait_s))),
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


def estimate_wand_two_shot_budget_hp(
    state: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
) -> int:
    """Return the HP ceiling strictly killable within remaining wand shots (default 2).

    Prefers live ``observed_wand_dmg`` over conservative level-scaled estimation,
    and respects ``two_shot_hp_pct_cap`` and optional ``target_hp_abs_max``.
    """
    rem_shots = max(0, int(cfg.max_shots) - int(shots_used))
    if rem_shots <= 0:
        return 0
    t_max = int(state.get('target_max_health') or 0) if isinstance(state, dict) else 0
    if observed_wand_dmg is not None and float(observed_wand_dmg) > 0:
        est_shot = max(12.0, float(observed_wand_dmg))
    else:
        lvl = int(state.get('level') or 0) if isinstance(state, dict) else 0
        est_shot = float(estimate_wand_shot_damage(lvl))
    raw_two_shot = int(round(rem_shots * est_shot))
    if t_max > 0:
        cap_two_shot = int(round(t_max * float(cfg.two_shot_hp_pct_cap) / 100.0))
        budget = min(raw_two_shot, cap_two_shot)
    else:
        budget = raw_two_shot
    if cfg.target_hp_abs_max is not None:
        budget = min(budget, int(cfg.target_hp_abs_max))
    return max(0, budget)


def is_wand_two_shot_killable(
    state: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
) -> tuple[bool, int]:
    """Return ``(killable, budget_hp)`` for whether target HP fits in remaining wand shots."""
    if not isinstance(state, dict):
        return False, 0
    raw_t_hp = state.get('target_health')
    if raw_t_hp is None or int(raw_t_hp) <= 0:
        return False, 0
    target_hp_pct = _get_target_hp_pct(state)
    if target_hp_pct is None or target_hp_pct > float(cfg.two_shot_hp_pct_cap) + 1e-9:
        return False, 0
    rem_shots = max(0, int(cfg.max_shots) - int(shots_used))
    if rem_shots <= 0:
        return False, 0
    if observed_wand_dmg is not None and float(observed_wand_dmg) > 0:
        est_shot = max(12.0, float(observed_wand_dmg))
    else:
        lvl = int(state.get('level') or 0)
        est_shot = float(estimate_wand_shot_damage(lvl))
    budget = int(round(rem_shots * est_shot))
    if cfg.target_hp_abs_max is not None:
        budget = min(budget, int(cfg.target_hp_abs_max))
    return (int(raw_t_hp) <= budget and budget > 0), max(0, budget)


def should_defer_fire_blast_for_wand(
    state: dict[str, Any],
    cfg: WandFinisherConfig | None,
    *,
    attacker_count: int = 1,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
) -> bool:
    """Return True when 200+ mana Fire Blast should yield to 0-mana 2-shot Wand finish."""
    if cfg is None or not cfg.enabled or not cfg.prefer_wand_over_fire_blast_in_two_shot:
        return False
    if not cfg.wand_key or not str(cfg.wand_key).strip():
        return False
    if not isinstance(state, dict):
        return False
    if state.get('dead') or not state.get('combat') or state.get('casting'):
        return False
    if state.get('chat_open') or state.get('game_menu'):
        return False
    if 'target_exists' in state and not state.get('target_exists'):
        return False
    if state.get('target_dead'):
        return False
    if 'target_attackable' in state and not state.get('target_attackable'):
        return False
    if int(attacker_count) > int(cfg.max_attackers):
        return False
    if cfg.require_in_range and not _is_target_in_range(state):
        return False
    player_hp_pct = _get_player_hp_pct(state)
    if player_hp_pct is None or player_hp_pct + 1e-9 < float(cfg.min_player_hp_pct):
        return False
    killable, _ = is_wand_two_shot_killable(
        state,
        cfg,
        shots_used=shots_used,
        observed_wand_dmg=observed_wand_dmg,
    )
    return bool(killable)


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

    if cfg.fire_blast_on_cd and fire_blast_ready and not cfg.prefer_wand_over_fire_blast_in_two_shot:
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
    if cfg.auto_two_shot_threshold or cfg.prefer_wand_over_fire_blast_in_two_shot or cfg.strict_shot_budget_cap:
        two_shot_killable, _ = is_wand_two_shot_killable(
            state,
            cfg,
            shots_used=shots_used,
            observed_wand_dmg=observed_wand_dmg,
        )

    if cfg.strict_shot_budget_cap and not two_shot_killable:
        return False, 'target_hp_exceeds_shot_budget'

    if cfg.fire_blast_on_cd and fire_blast_ready:
        if not (cfg.prefer_wand_over_fire_blast_in_two_shot and two_shot_killable):
            return False, 'fire_blast_ready'

    allow_two_shot_override = bool(cfg.auto_two_shot_threshold and two_shot_killable)
    if target_hp_pct > float(cfg.target_hp_pct_max) + 1e-9 and not allow_two_shot_override:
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


def estimate_wand_finisher_budget_hp(
    state: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
) -> int:
    """Return the effective wand-execute HP ceiling for the current target & shot budget."""
    rem_shots = max(0, int(cfg.max_shots) - int(shots_used))
    if rem_shots <= 0:
        return 0
    t_max = int(state.get('target_max_health') or 0) if isinstance(state, dict) else 0
    pct_cap_hp = int(round(t_max * float(cfg.target_hp_pct_max) / 100.0)) if t_max > 0 else 0
    two_shot_hp = 0
    if cfg.auto_two_shot_threshold:
        if observed_wand_dmg is not None and float(observed_wand_dmg) > 0:
            est_shot = max(12.0, float(observed_wand_dmg))
        else:
            lvl = int(state.get('level') or 0) if isinstance(state, dict) else 0
            est_shot = float(estimate_wand_shot_damage(lvl))
        raw_two_shot = int(round(rem_shots * est_shot))
        cap_two_shot = int(round(t_max * float(cfg.two_shot_hp_pct_cap) / 100.0)) if t_max > 0 else raw_two_shot
        two_shot_hp = min(raw_two_shot, cap_two_shot)
    if cfg.strict_shot_budget_cap:
        if observed_wand_dmg is not None and float(observed_wand_dmg) > 0:
            est_shot = max(12.0, float(observed_wand_dmg))
        else:
            lvl = int(state.get('level') or 0) if isinstance(state, dict) else 0
            est_shot = float(estimate_wand_shot_damage(lvl))
        raw_shot_cap = int(round(rem_shots * est_shot))
        cap_two_shot = int(round(t_max * float(cfg.two_shot_hp_pct_cap) / 100.0)) if t_max > 0 else raw_shot_cap
        budget = min(raw_shot_cap, cap_two_shot)
    else:
        budget = max(pct_cap_hp, two_shot_hp)
    if cfg.target_hp_abs_max is not None:
        budget = min(budget, int(cfg.target_hp_abs_max))
    return max(0, budget)


def should_wait_for_projectile_before_wand(
    state: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    observed_bolt_dmg: float | None = None,
    fire_blast_ready: bool = False,
    attacker_count: int = 1,
    shots_used: int = 0,
    observed_wand_dmg: float | None = None,
) -> tuple[bool, int]:
    """Decide whether a just-released Frostbolt/Fireball warrants a bounded impact wait.

    Returns ``(should_wait, hp_threshold)`` where ``hp_threshold`` equals
    ``est_bolt_dmg + wand_budget_hp`` when safety guards pass, else ``0``.
    Prevents queueing a wasteful 2.5s Frostbolt while an in-flight bolt is about
    to kill the mob or drop it directly into 2-wand-shot execute range.
    """
    if not cfg.enabled or not cfg.wand_key or not str(cfg.wand_key).strip():
        return False, 0
    if float(cfg.projectile_wait_s) <= 0.0:
        return False, 0
    if not isinstance(state, dict):
        return False, 0
    if state.get('dead') or not state.get('combat'):
        return False, 0
    if state.get('chat_open') or state.get('game_menu'):
        return False, 0
    if 'target_exists' in state and not state.get('target_exists'):
        return False, 0
    if state.get('target_dead'):
        return False, 0
    if 'target_attackable' in state and not state.get('target_attackable'):
        return False, 0
    if int(cfg.max_shots) <= 0 or int(shots_used) >= int(cfg.max_shots):
        return False, 0
    if int(attacker_count) > int(cfg.max_attackers):
        return False, 0
    fb_defer_only_two_shot = bool(cfg.fire_blast_on_cd and fire_blast_ready)
    if fb_defer_only_two_shot and not cfg.prefer_wand_over_fire_blast_in_two_shot:
        return False, 0
    if cfg.require_in_range and not _is_target_in_range(state):
        return False, 0

    player_hp_pct = _get_player_hp_pct(state)
    if player_hp_pct is None or player_hp_pct + 1e-9 < float(cfg.min_player_hp_pct):
        return False, 0

    raw_t_hp = state.get('target_health')
    if raw_t_hp is None:
        return False, 0
    t_hp = int(raw_t_hp)
    if t_hp <= 0:
        return False, 0

    if observed_bolt_dmg is not None and float(observed_bolt_dmg) > 0:
        bolt_dmg = float(observed_bolt_dmg)
    else:
        bolt_dmg = float(estimate_primary_bolt_damage(int(state.get('level') or 0)))

    if fb_defer_only_two_shot:
        wand_budget = estimate_wand_two_shot_budget_hp(
            state,
            cfg,
            shots_used=shots_used,
            observed_wand_dmg=observed_wand_dmg,
        )
        if wand_budget <= 0:
            return False, 0
    else:
        wand_budget = estimate_wand_finisher_budget_hp(
            state,
            cfg,
            shots_used=shots_used,
            observed_wand_dmg=observed_wand_dmg,
        )
    threshold = int(round(bolt_dmg)) + int(wand_budget)
    return (t_hp <= threshold), threshold


def wait_for_projectile_landing(
    state: dict[str, Any],
    *,
    target_guid: Any,
    read_fn: Callable[[], dict[str, Any]],
    sleep_fn: Callable[[float], Any],
    clock_fn: Callable[[], float] = time.monotonic,
    running_fn: Callable[[], bool] = lambda: True,
    abort_fn: Callable[[dict[str, Any]], bool] | None = None,
    max_wait_s: float = DEFAULT_PROJECTILE_WAIT_S,
    poll_interval_s: float = DEFAULT_PROJECTILE_POLL_S,
) -> dict[str, Any]:
    """Bounded poll loop waiting for an in-flight projectile to land before wand/nuke decision.

    Exits immediately on target HP drop, target death/XP gain, combat exit,
    player death, stop signal, target change, or safety abort (ADD / low HP).
    """
    wait_s = max(0.0, float(max_wait_s))
    step_cap = max(0.01, float(poll_interval_s))
    hp_before = int(state.get('target_health') or 0) if isinstance(state, dict) else 0
    start_xp = int(state.get('xp') or 0) if isinstance(state, dict) else 0
    start_level = int(state.get('level') or 0) if isinstance(state, dict) else 0

    cur = state
    t0 = float(clock_fn())
    slept_s = 0.0
    while True:
        if not running_fn():
            return dict(outcome='stopped', killed=False, damage_delta=0, waited_s=slept_s, state=cur)
        elapsed = max(float(clock_fn()) - t0, slept_s)
        remaining = wait_s - elapsed
        if remaining <= 1e-9:
            break
        dt = min(step_cap, remaining)
        sleep_fn(dt)
        slept_s += dt
        cur = read_fn()
        if not isinstance(cur, dict):
            return dict(outcome='invalid_state', killed=False, damage_delta=0, waited_s=slept_s, state=cur)
        if cur.get('dead'):
            return dict(outcome='player_dead', killed=False, damage_delta=0, waited_s=slept_s, state=cur)
        raw_t_hp = cur.get('target_health')
        if (
            cur.get('target_dead')
            or (start_xp > 0 and int(cur.get('xp') or 0) > start_xp)
            or (start_level > 0 and int(cur.get('level') or 0) > start_level)
            or (raw_t_hp is not None and int(raw_t_hp) <= 0 and cur.get('target_exists', True))
        ):
            return dict(outcome='target_killed', killed=True, damage_delta=max(0, hp_before), waited_s=slept_s, state=cur)
        if not cur.get('combat'):
            return dict(outcome='combat_exited', killed=False, damage_delta=0, waited_s=slept_s, state=cur)
        if target_guid and cur.get('target_guid') and cur.get('target_guid') != target_guid:
            return dict(outcome='target_changed', killed=False, damage_delta=0, waited_s=slept_s, state=cur)
        if abort_fn is not None and abort_fn(cur):
            return dict(outcome='aborted', killed=False, damage_delta=0, waited_s=slept_s, state=cur)
        if raw_t_hp is not None and 0 < int(raw_t_hp) < hp_before:
            return dict(
                outcome='damage_landed',
                killed=False,
                damage_delta=hp_before - int(raw_t_hp),
                waited_s=slept_s,
                state=cur,
            )

    return dict(outcome='timeout', killed=False, damage_delta=0, waited_s=slept_s, state=cur)


def _check_extension_gate(
    cur: dict[str, Any],
    cfg: WandFinisherConfig,
    *,
    start_xp: int,
    start_level: int,
    target_guid: Any,
    attacker_count: int,
    observed_shot_dmg: int | None,
    consecutive_zero_dmg: int,
) -> tuple[bool, str, bool]:
    """Check whether bounded 1-shot finish extension may fire another wand shot.

    Returns ``(allow, reason, killed)`` where ``allow`` is True only when every
    safety guard passes, this call has already confirmed positive wand damage,
    fewer than 2 consecutive rounds dealt zero damage, and the remaining target
    HP is strictly inside the 1-shot finish window (``<= 1.35 * observed_shot_dmg``).
    """
    stop_reason, killed = _check_tick_termination(
        cur,
        cfg,
        start_xp=start_xp,
        start_level=start_level,
        target_guid=target_guid,
    )
    if stop_reason is not None:
        return False, stop_reason, killed

    if cur.get('casting'):
        return False, 'player_casting', False

    eff_attackers = (
        int(cur['attacker_count'])
        if cur.get('attacker_count') is not None
        else int(attacker_count)
    )
    if eff_attackers > int(cfg.max_attackers):
        return False, 'too_many_attackers', False

    player_hp_pct = _get_player_hp_pct(cur)
    if player_hp_pct is None:
        return False, 'unknown_player_hp', False
    if player_hp_pct + 1e-9 < float(cfg.min_player_hp_pct):
        return False, 'player_hp_too_low', False

    if observed_shot_dmg is None or int(observed_shot_dmg) <= 0:
        return False, 'max_shots_reached', False

    if int(consecutive_zero_dmg) >= 2:
        return False, 'wand_consecutive_no_damage', False

    raw_t_hp = cur.get('target_health')
    if raw_t_hp is None:
        return False, 'max_shots_reached', False
    t_hp = int(raw_t_hp)
    if t_hp <= 0:
        return False, 'target_killed', True

    one_shot_limit = int(round(float(observed_shot_dmg) * 1.35))
    if t_hp > one_shot_limit:
        return False, 'max_shots_reached', False

    return True, 'wand_extension_ok', False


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
    """Bounded executor that fires up to ``cfg.max_shots`` wand shots plus optional 1-shot finish extensions.

    Returns ``dict(used=bool, killed=bool, shots=int, extension_shots=int, reason=str, state=dict, observed_shot_dmg=int|None)``.
    Entry strictly honors ``should_use_wand_finisher`` (``cfg.max_shots``). After base
    shots complete, if the mob survives within ``<= 1.35 * observed_shot_dmg`` HP and
    all safety / confirmed-damage / consecutive-zero-damage guards pass, allows up to
    ``cfg.finish_extension_shots`` bounded extra shots (hard cap ``max_shots + finish_extension_shots``).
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
        return dict(
            used=False,
            killed=False,
            shots=0,
            extension_shots=0,
            reason=reason,
            state=state,
            observed_shot_dmg=None,
        )

    wand_key = str(cfg.wand_key).strip()
    start_xp = int(state.get('xp') or 0)
    start_level = int(state.get('level') or 0)
    target_guid = state.get('target_guid')
    wait_s = max(0.0, float(cfg.shoot_wait_s))
    step_cap = max(0.01, float(poll_interval_s))
    remaining_budget = max(0, int(cfg.max_shots) - int(shots_used))
    extension_budget = max(0, int(cfg.finish_extension_shots))
    max_total_shots = remaining_budget + extension_budget

    cur = state
    shots_fired = 0
    extension_shots_fired = 0
    observed_shot_dmg: int | None = None
    consecutive_zero_dmg = 0

    for shot_idx in range(max_total_shots):
        in_extension = shot_idx >= remaining_budget
        if in_extension:
            ext_ok, ext_reason, ext_killed = _check_extension_gate(
                cur,
                cfg,
                start_xp=start_xp,
                start_level=start_level,
                target_guid=target_guid,
                attacker_count=attacker_count,
                observed_shot_dmg=observed_shot_dmg,
                consecutive_zero_dmg=consecutive_zero_dmg,
            )
            if not ext_ok:
                return dict(
                    used=shots_fired > 0,
                    killed=ext_killed,
                    shots=shots_fired,
                    extension_shots=extension_shots_fired,
                    reason=ext_reason,
                    state=cur,
                    observed_shot_dmg=observed_shot_dmg,
                )
        elif shot_idx > 0:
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
                # If a subsequent base shot only tripped the stricter remaining-shot HP/FireBlast
                # threshold after a low roll on Shot 1, let the bounded 1-shot extension gate
                # keep shooting when remaining HP is within 1.35x confirmed wand damage.
                if extension_budget > 0 and reason_next in ('target_hp_pct_too_high', 'fire_blast_ready'):
                    ext_ok, ext_reason, ext_killed = _check_extension_gate(
                        cur,
                        cfg,
                        start_xp=start_xp,
                        start_level=start_level,
                        target_guid=target_guid,
                        attacker_count=eff_attackers,
                        observed_shot_dmg=observed_shot_dmg,
                        consecutive_zero_dmg=consecutive_zero_dmg,
                    )
                    if not ext_ok:
                        return dict(
                            used=shots_fired > 0,
                            killed=ext_killed,
                            shots=shots_fired,
                            extension_shots=extension_shots_fired,
                            reason=(reason_next if ext_reason == 'max_shots_reached' else ext_reason),
                            state=cur,
                            observed_shot_dmg=observed_shot_dmg,
                        )
                else:
                    return dict(
                        used=shots_fired > 0,
                        killed=False,
                        shots=shots_fired,
                        extension_shots=extension_shots_fired,
                        reason=reason_next,
                        state=cur,
                        observed_shot_dmg=observed_shot_dmg,
                    )

        # Wait out any residual GCD (e.g. after Fire Blast early-lead exit) before tapping wand_key,
        # so WoW never swallows Shot 1 with REASON_NOT_READY and triggers a false wand_no_damage.
        skip_retap_auto_repeat = bool(
            shot_idx > 0 and cfg.auto_repeat_shoot and observed_shot_dmg is not None
        )
        if not skip_retap_auto_repeat and isinstance(cur, dict) and int(cur.get('gcd_remaining_ms') or 0) > 0:
            gcd_wait_s = min(1.6, int(cur.get('gcd_remaining_ms') or 0) / 1000.0 + 0.08)
            gcd_step = min(step_cap, 0.05)
            gcd_t0 = float(clock_fn())
            gcd_slept = 0.0
            while isinstance(cur, dict) and int(cur.get('gcd_remaining_ms') or 0) > 0:
                gcd_elapsed = max(float(clock_fn()) - gcd_t0, gcd_slept)
                gcd_rem = gcd_wait_s - gcd_elapsed
                if gcd_rem <= 1e-9:
                    break
                dt_g = min(gcd_step, gcd_rem)
                sleep_fn(dt_g)
                gcd_slept += dt_g
                cur = read_fn()
                stop_reason, killed = _check_tick_termination(
                    cur,
                    cfg,
                    start_xp=start_xp,
                    start_level=start_level,
                    target_guid=target_guid,
                )
                if stop_reason is not None:
                    return dict(
                        used=shots_fired > 0,
                        killed=killed,
                        shots=shots_fired,
                        extension_shots=extension_shots_fired,
                        reason=stop_reason,
                        state=cur,
                        observed_shot_dmg=observed_shot_dmg,
                    )
            if gcd_slept > 0.0 and shot_idx == 0:
                eff_attackers_gcd = (
                    int(cur['attacker_count'])
                    if isinstance(cur, dict) and cur.get('attacker_count') is not None
                    else attacker_count
                )
                ok_post_gcd, reason_post_gcd = should_use_wand_finisher(
                    cur,
                    cfg,
                    fire_blast_ready=fire_blast_ready,
                    attacker_count=eff_attackers_gcd,
                    shots_used=int(shots_used),
                    observed_wand_dmg=observed_wand_dmg,
                )
                if not ok_post_gcd:
                    return dict(
                        used=False,
                        killed=False,
                        shots=0,
                        extension_shots=0,
                        reason=reason_post_gcd,
                        state=cur,
                        observed_shot_dmg=observed_shot_dmg,
                    )

        hp_before_shot = (
            int(cur.get('target_health') or 0)
            if isinstance(cur, dict) and cur.get('target_health') is not None
            else None
        )
        shot_first_dmg: int | None = None
        last_hp_seen = hp_before_shot
        if not skip_retap_auto_repeat:
            tap_key_fn(wand_key)
        shots_fired += 1
        if in_extension:
            extension_shots_fired += 1

        if wait_s <= 0.0:
            cur = read_fn()
            if last_hp_seen is not None and isinstance(cur, dict) and cur.get('target_health') is not None:
                cur_hp = int(cur.get('target_health') or 0)
                delta_hp = last_hp_seen - cur_hp
                if delta_hp > 0:
                    shot_first_dmg = delta_hp
                    if cur_hp > 0:
                        observed_shot_dmg = (
                            max(observed_shot_dmg, delta_hp)
                            if observed_shot_dmg is not None
                            else delta_hp
                        )
                    last_hp_seen = cur_hp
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
                    extension_shots=extension_shots_fired,
                    reason=stop_reason,
                    state=cur,
                    observed_shot_dmg=observed_shot_dmg,
                )
            if shot_first_dmg is not None and shot_first_dmg > 0:
                consecutive_zero_dmg = 0
            elif hp_before_shot is not None:
                consecutive_zero_dmg += 1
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
            if last_hp_seen is not None and isinstance(cur, dict) and cur.get('target_health') is not None:
                cur_hp = int(cur.get('target_health') or 0)
                delta_hp = last_hp_seen - cur_hp
                if delta_hp > 0:
                    if shot_first_dmg is None:
                        shot_first_dmg = delta_hp
                    if cur_hp > 0:
                        observed_shot_dmg = (
                            max(observed_shot_dmg, delta_hp)
                            if observed_shot_dmg is not None
                            else delta_hp
                        )
                    last_hp_seen = cur_hp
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
                    extension_shots=extension_shots_fired,
                    reason=stop_reason,
                    state=cur,
                    observed_shot_dmg=observed_shot_dmg,
                )

        if shot_first_dmg is not None and shot_first_dmg > 0:
            consecutive_zero_dmg = 0
        elif hp_before_shot is not None:
            consecutive_zero_dmg += 1

        # Fail-safe: if first wand shot dealt 0 damage across full shoot_wait_s (e.g. Shoot unbound
        # or no wand equipped), fall back immediately to Frostbolt instead of wasting a 2nd GCD.
        if shot_idx == 0 and hp_before_shot is not None and shot_first_dmg is None and wait_s >= 0.8:
            if isinstance(cur, dict) and cur.get('target_health') is not None and int(cur.get('target_health') or 0) >= hp_before_shot:
                return dict(
                    used=True,
                    killed=False,
                    shots=shots_fired,
                    extension_shots=extension_shots_fired,
                    reason='wand_no_damage',
                    state=cur,
                    observed_shot_dmg=None,
                )

    return dict(
        used=shots_fired > 0,
        killed=False,
        shots=shots_fired,
        extension_shots=extension_shots_fired,
        reason='max_shots_reached',
        state=cur,
        observed_shot_dmg=observed_shot_dmg,
    )


__all__ = [
    'DEFAULT_POLL_INTERVAL_S',
    'DEFAULT_PROJECTILE_POLL_S',
    'DEFAULT_PROJECTILE_WAIT_S',
    'WAND_MAX_RANGE_YD',
    'WandFinisherConfig',
    'estimate_primary_bolt_damage',
    'estimate_wand_finisher_budget_hp',
    'estimate_wand_shot_damage',
    'estimate_wand_two_shot_budget_hp',
    'is_wand_two_shot_killable',
    'should_defer_fire_blast_for_wand',
    'should_use_wand_finisher',
    'should_wait_for_projectile_before_wand',
    'try_wand_finish',
    'wait_for_projectile_landing',
]
