"""Pluggable, telemetry-gated Frost Mage Counterspell (spell 2139, F9) interrupt module.

Design principles:
  - Strictly read-only telemetry gated: if `target_casting_telemetry` is False or
    `target_casting` is False, immediately returns without disturbing the rotation.
  - Requires confirmed learned spell `2139` (Counterspell), bound hotkey (`F9`),
    ready cooldown (24s), healthy player HP (`>= min_player_hp_pct`), and safe mana
    (`>= min_cast_mana`).
  - Within `max_range_yd` (30 yd): fires instant off-GCD Counterspell immediately.
  - Slightly beyond 30 yd (`30 < dist <= max_close_range_yd` = 36 yd) and `in_bounds`:
    performs a single bounded forward close-in step (at most `max_close_step_s` = 0.95s),
    aborting immediately on boundary exit, obstacle stall, safety abort, or if the
    target stops casting; casts Counterspell only if range <= 30 yd is reached while
    the target is still casting, otherwise cleanly returns to the normal combat loop.
  - If range is unknown/uncertain or > `max_close_range_yd`, never joins the rotation.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import time
from typing import Any, Callable

from client_timed_key import TimedKey

from .constants import (
    EVENT_CAST_SUCCEEDED,
    EVENT_UI_ERROR,
    REASON_NOT_READY,
    REASON_RANGE,
    SPELL_COUNTERSPELL,
    VK_W,
    parse_key_spec,
)
from .rotation import SkillCooldownTracker


@dataclass(frozen=True)
class CounterspellConfig:
    """Frozen configuration for reactive ranged-caster Counterspell interrupts."""

    enabled: bool = True
    cooldown_s: float = 24.0
    max_range_yd: float = 30.0
    max_close_range_yd: float = 36.0
    max_close_step_s: float = 0.95
    min_cast_mana: int = 120
    min_player_hp_pct: float = 35.0
    interrupt_own_cast: bool = False
    tap_s: float = 0.06
    confirm_timeout_s: float = 0.35
    obstacle_grace_s: float = 0.22
    obstacle_stall_s: float = 0.16
    poll_interval_s: float = 0.04

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> 'CounterspellConfig':
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise TypeError(
                f'CounterspellConfig.from_dict expects dict or None, got {type(data).__name__}'
            )
        d = cls()
        return cls(
            enabled=bool(data.get('enabled', d.enabled)),
            cooldown_s=max(0.0, float(data.get('cooldown_s', d.cooldown_s))),
            max_range_yd=max(1.0, float(data.get('max_range_yd', d.max_range_yd))),
            max_close_range_yd=max(
                float(data.get('max_range_yd', d.max_range_yd)),
                float(data.get('max_close_range_yd', d.max_close_range_yd)),
            ),
            max_close_step_s=max(0.0, float(data.get('max_close_step_s', d.max_close_step_s))),
            min_cast_mana=max(0, int(data.get('min_cast_mana', d.min_cast_mana))),
            min_player_hp_pct=max(
                0.0, min(100.0, float(data.get('min_player_hp_pct', d.min_player_hp_pct)))
            ),
            interrupt_own_cast=bool(data.get('interrupt_own_cast', d.interrupt_own_cast)),
            tap_s=max(0.01, float(data.get('tap_s', d.tap_s))),
            confirm_timeout_s=max(0.05, float(data.get('confirm_timeout_s', d.confirm_timeout_s))),
            obstacle_grace_s=max(0.0, float(data.get('obstacle_grace_s', d.obstacle_grace_s))),
            obstacle_stall_s=max(0.02, float(data.get('obstacle_stall_s', d.obstacle_stall_s))),
            poll_interval_s=max(0.01, float(data.get('poll_interval_s', d.poll_interval_s))),
        )


class CounterspellTracker(SkillCooldownTracker):
    """Tracks Counterspell (spell 2139, 24s CD) across fights within a session."""

    def __init__(self, cooldown_s: float = 24.0):
        super().__init__(cooldown_s=cooldown_s)


def _player_hp_pct(state: dict[str, Any]) -> float | None:
    max_hp = int(state.get('max_health') or 0)
    if max_hp > 0:
        hp = int(state.get('health') or 0)
        return (hp * 100.0) / max_hp
    if 'player_hp_pct' in state and state['player_hp_pct'] is not None:
        return float(state['player_hp_pct'])
    return None


def _resolve_key(key: Any) -> Any:
    if key is None:
        return None
    if isinstance(key, str):
        raw = key.strip()
        if not raw or raw.lower() in ('none', 'null', 'off', 'disabled'):
            return None
        return parse_key_spec(raw)
    return key


def _classify_range(state: dict[str, Any], cfg: CounterspellConfig) -> str:
    """Classify target distance for Counterspell: 'in_range', 'close_in_needed', or 'out_of_range'."""
    dist_raw = state.get('target_distance')
    dist = float(dist_raw) if dist_raw is not None else 0.0
    has_dist = 0.0 < dist < 1000.0
    if has_dist:
        if dist <= float(cfg.max_range_yd) + 1e-9:
            return 'in_range'
        if dist <= float(cfg.max_close_range_yd) + 1e-9:
            return 'close_in_needed'
        return 'out_of_range'
    # Stock 3.3.5a without UnitDistance: rely only on explicit in-range telemetry.
    if state.get('fire_blast_in_range') == 1:
        return 'in_range'
    if state.get('spell_range') == 1:
        return 'in_range'
    return 'out_of_range'


def should_counterspell(
    state: dict[str, Any],
    cfg: CounterspellConfig,
    *,
    tracker: CounterspellTracker | SkillCooldownTracker | None = None,
    now: float | None = None,
    key: Any = None,
    target_guid: Any = None,
    in_bounds: Callable[[dict[str, Any]], bool] | None = None,
    allow_close_in: bool = True,
) -> tuple[bool, str]:
    """Pure decision gate for reactive Counterspell interrupts.

    Returns ``(True, 'in_range')`` or ``(True, 'close_in_needed')`` only when
    telemetry positively confirms target casting and every safety/spell/CD/range
    guard passes; otherwise returns ``(False, '<specific_reason>')``.
    """
    if not cfg.enabled:
        return False, 'disabled'
    if _resolve_key(key) is None:
        return False, 'key_unbound'
    if not isinstance(state, dict):
        return False, 'invalid_state'
    if not state.get('target_casting_telemetry'):
        return False, 'no_telemetry'
    if not state.get('target_casting'):
        return False, 'target_not_casting'
    if state.get('dead'):
        return False, 'player_dead'
    if not state.get('combat'):
        return False, 'not_in_combat'
    if state.get('chat_open') or state.get('game_menu'):
        return False, 'ui_blocked'
    if state.get('casting') and not cfg.interrupt_own_cast:
        return False, 'player_casting'
    if 'target_exists' in state and not state.get('target_exists'):
        return False, 'no_target'
    if state.get('target_dead'):
        return False, 'target_dead'
    if 'target_attackable' in state and not state.get('target_attackable'):
        return False, 'target_not_attackable'
    if target_guid is not None and state.get('target_guid') != target_guid:
        return False, 'target_mismatch'

    known = state.get('known_spells')
    if not isinstance(known, (list, tuple, set, frozenset)) or SPELL_COUNTERSPELL not in known:
        return False, 'spell_not_known'

    if int(state.get('power') or 0) < int(cfg.min_cast_mana):
        return False, 'low_mana'

    hp_pct = _player_hp_pct(state)
    if hp_pct is None or hp_pct + 1e-9 < float(cfg.min_player_hp_pct):
        return False, 'player_hp_too_low'

    now_t = float(now) if now is not None else time.monotonic()
    if tracker is not None and not tracker.ready(
        state,
        now_t,
        min_mana=int(cfg.min_cast_mana),
        spell_id=SPELL_COUNTERSPELL,
        require_known=True,
    ):
        return False, 'on_cooldown'

    range_cls = _classify_range(state, cfg)
    if range_cls == 'in_range':
        return True, 'in_range'
    if range_cls == 'close_in_needed':
        if not allow_close_in or float(cfg.max_close_step_s) <= 0.0:
            return False, 'close_in_disallowed'
        if in_bounds is not None and not in_bounds(state):
            return False, 'out_of_bounds'
        return True, 'close_in_needed'
    return False, 'out_of_range'


def _new_events_since(state: dict[str, Any], before_serial: int) -> list[dict[str, Any]]:
    events = state.get('events') or ()
    return [
        e for e in events
        if isinstance(e, dict)
        and 0 < (int(e.get('serial', 0) or 0) - before_serial) % 65536 < 32768
    ]


def try_counterspell_target(
    state: dict[str, Any],
    target_guid: Any,
    cfg: CounterspellConfig,
    *,
    read: Callable[[], dict[str, Any]],
    send: Callable[[Any, bool], Any],
    running: Callable[[], bool],
    key: Any,
    tracker: CounterspellTracker | SkillCooldownTracker | None = None,
    in_bounds: Callable[[dict[str, Any]], bool] | None = None,
    abort_fn: Callable[[dict[str, Any]], bool] | None = None,
    allow_close_in: bool = True,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Any] = time.sleep,
    lease_type: Any = TimedKey,
) -> dict[str, Any]:
    """Bounded Counterspell executor with optional safe close-in while target casts.

    Returns ``dict(attempted, succeeded, closed_in, close_step_s, reason, state)``.
    """
    resolved_key = _resolve_key(key)
    ok, mode = should_counterspell(
        state,
        cfg,
        tracker=tracker,
        now=float(clock()),
        key=resolved_key,
        target_guid=target_guid,
        in_bounds=in_bounds,
        allow_close_in=allow_close_in,
    )
    if not ok:
        return dict(
            attempted=False,
            succeeded=False,
            closed_in=False,
            close_step_s=0.0,
            reason=mode,
            state=state,
        )

    cur = state
    closed_in = False
    close_step_s = 0.0

    if mode == 'close_in_needed':
        closed_in = True
        step_cap = float(cfg.max_close_step_s)
        poll_s = float(cfg.poll_interval_s)
        step_start = float(clock())
        zero_speed_since: float | None = None
        abort_reason: str | None = None
        reached_range = False

        with lease_type(lambda down: send(VK_W, down), step_cap) as lease:
            while True:
                now_t = float(clock())
                elapsed = now_t - step_start
                if elapsed >= step_cap - 1e-9:
                    break
                if hasattr(lease, 'expired') and hasattr(lease.expired, 'wait'):
                    if lease.expired.wait(min(poll_s, max(0.005, step_cap - elapsed))):
                        break
                else:
                    sleep(min(poll_s, max(0.005, step_cap - elapsed)))
                cur = read()
                now_t = float(clock())
                elapsed = now_t - step_start
                if (
                    not running()
                    or not isinstance(cur, dict)
                    or cur.get('dead')
                    or not cur.get('combat')
                    or cur.get('chat_open')
                    or cur.get('game_menu')
                    or cur.get('target_dead')
                    or cur.get('target_guid') != target_guid
                    or (abort_fn is not None and abort_fn(cur))
                ):
                    abort_reason = 'safety_abort'
                    break
                if not cur.get('target_casting'):
                    abort_reason = 'target_stopped_casting'
                    break
                if in_bounds is not None and not in_bounds(cur):
                    abort_reason = 'out_of_bounds'
                    break
                if _classify_range(cur, cfg) == 'in_range':
                    reached_range = True
                    break
                if elapsed >= float(cfg.obstacle_grace_s) - 1e-9:
                    spd = float(cur.get('speed') or 0.0)
                    if spd <= 0.0:
                        if zero_speed_since is None:
                            zero_speed_since = now_t
                        elif (now_t - zero_speed_since) >= float(cfg.obstacle_stall_s) - 1e-9:
                            abort_reason = 'obstacle_stall'
                            break
                    else:
                        zero_speed_since = None
                else:
                    zero_speed_since = None

        close_step_s = round(max(0.0, float(clock()) - step_start), 3)
        cur = read()

        if (
            abort_reason is not None
            or not running()
            or not isinstance(cur, dict)
            or cur.get('dead')
            or not cur.get('combat')
            or cur.get('target_dead')
            or cur.get('target_guid') != target_guid
            or (abort_fn is not None and abort_fn(cur))
        ):
            final_reason = abort_reason or 'safety_abort'
            if tracker is not None:
                tracker.record_backoff(float(clock()), 1.2)
            return dict(
                attempted=False,
                succeeded=False,
                closed_in=True,
                close_step_s=close_step_s,
                reason=final_reason,
                state=cur,
            )
        if not cur.get('target_casting'):
            if tracker is not None:
                tracker.record_backoff(float(clock()), 1.0)
            return dict(
                attempted=False,
                succeeded=False,
                closed_in=True,
                close_step_s=close_step_s,
                reason='target_stopped_casting',
                state=cur,
            )
        if not reached_range and _classify_range(cur, cfg) != 'in_range':
            if tracker is not None:
                tracker.record_range_backoff(float(clock()), 1.5)
            return dict(
                attempted=False,
                succeeded=False,
                closed_in=True,
                close_step_s=close_step_s,
                reason='still_out_of_range',
                state=cur,
            )

    # Confirmed in range and target is still casting: press Counterspell (off-GCD instant).
    before = cur
    before_serial = int(before.get('event_serial', 0) or 0)
    tap_s = float(cfg.tap_s)
    with lease_type(lambda down: send(resolved_key, down), tap_s):
        sleep(tap_s)

    end = float(clock()) + float(cfg.confirm_timeout_s)
    after = before
    while True:
        after = read()
        if not isinstance(after, dict):
            break
        new_events = _new_events_since(after, before_serial)
        serial_advanced = 0 < (int(after.get('event_serial', 0) or 0) - before_serial) % 65536 < 32768

        # 1) Explicit UNIT_SPELLCAST_SUCCEEDED for Counterspell (2139).
        if any(
            e.get('kind') == EVENT_CAST_SUCCEEDED and e.get('spell') == SPELL_COUNTERSPELL
            for e in new_events
        ) or (
            serial_advanced
            and after.get('event_kind') == EVENT_CAST_SUCCEEDED
            and after.get('event_spell') == SPELL_COUNTERSPELL
        ):
            if tracker is not None:
                tracker.record_success(float(clock()))
            return dict(
                attempted=True,
                succeeded=True,
                closed_in=closed_in,
                close_step_s=close_step_s,
                reason='succeeded',
                state=after,
            )

        # 2) Explicit UI error rejection (out of range / not ready / facing / etc.).
        err_events = [
            e for e in new_events
            if e.get('kind') == EVENT_UI_ERROR and int(e.get('reason', 0) or 0) != 0
        ]
        if err_events:
            err_reason = int(err_events[-1].get('reason', 0) or 0)
            if tracker is not None:
                if err_reason == REASON_RANGE:
                    tracker.record_range_backoff(float(clock()), 1.5)
                elif err_reason == REASON_NOT_READY:
                    tracker.record_backoff(float(clock()), 2.0)
                else:
                    tracker.record_backoff(float(clock()), 1.5)
            out_reason = (
                'out_of_range'
                if err_reason == REASON_RANGE
                else ('not_ready' if err_reason == REASON_NOT_READY else f'error_{err_reason}')
            )
            return dict(
                attempted=True,
                succeeded=False,
                closed_in=closed_in,
                close_step_s=close_step_s,
                reason=out_reason,
                state=after,
            )
        if (
            serial_advanced
            and after.get('event_kind') == EVENT_UI_ERROR
            and int(after.get('last_reason', 0) or 0) != 0
        ):
            err_reason = int(after.get('last_reason', 0) or 0)
            if tracker is not None:
                if err_reason == REASON_RANGE:
                    tracker.record_range_backoff(float(clock()), 1.5)
                elif err_reason == REASON_NOT_READY:
                    tracker.record_backoff(float(clock()), 2.0)
                else:
                    tracker.record_backoff(float(clock()), 1.5)
            out_reason = (
                'out_of_range'
                if err_reason == REASON_RANGE
                else ('not_ready' if err_reason == REASON_NOT_READY else f'error_{err_reason}')
            )
            return dict(
                attempted=True,
                succeeded=False,
                closed_in=closed_in,
                close_step_s=close_step_s,
                reason=out_reason,
                state=after,
            )

        # 3) Live target stopped casting while still alive and in combat -> interrupt confirmed.
        if (
            after.get('target_casting_telemetry')
            and not after.get('target_casting')
            and after.get('combat')
            and not after.get('dead')
            and not after.get('target_dead')
            and after.get('target_guid') == target_guid
        ):
            if tracker is not None:
                tracker.record_success(float(clock()))
            return dict(
                attempted=True,
                succeeded=True,
                closed_in=closed_in,
                close_step_s=close_step_s,
                reason='interrupted',
                state=after,
            )

        if (
            after.get('dead')
            or not after.get('combat')
            or after.get('target_dead')
            or after.get('target_guid') != target_guid
            or not running()
        ):
            break
        if float(clock()) >= end:
            break
        sleep(float(cfg.poll_interval_s))

    if tracker is not None:
        tracker.record_backoff(float(clock()), 1.5)
    return dict(
        attempted=True,
        succeeded=False,
        closed_in=closed_in,
        close_step_s=close_step_s,
        reason='unconfirmed',
        state=after,
    )


__all__ = [
    'CounterspellConfig',
    'CounterspellTracker',
    'should_counterspell',
    'try_counterspell_target',
]
