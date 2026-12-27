"""HR-027 & reusable overland/revive transit hardening primitives.

Consolidates the defensive patterns distilled from the 2026-12-28 Ironforge ->
Menethil Harbor live transit retrospective so neither production transit flows
nor ad-hoc recovery entrypoints repeat the same classes of failures:

  a) HR-027 step-0 combat defense (`enforce_step0_combat_guard`,
     `prepare_transit_entry`): on revive landing, transit entry, or script
     handoff, combat self-defense runs BEFORE any buffs, conjuring, resting,
     or movement. Also detects Resurrection Sickness (`max_health` drop vs
     baseline) so a weakened character never marches into full-HP mobs.
  b) Permanent buff & consumable maintenance with fresh-frame reads
     (`fresh_tap_key`, `ensure_permanent_buffs_and_consumables`): maintains
     both Frost/Mage Armor AND Arcane Intellect, checks/conjures Food & Water
     out of combat, and guarantees a fresh observation immediately before every
     keypress (avoiding `input prohibited without fresh foreground observation`
     after cast sleeps).
  c) Monotonic forward-only waypoint re-anchor
     (`reanchor_transit_waypoint_monotonic`): when resuming a transit route
     after combat/retreat, searches `[cur_idx, cur_idx + lookahead]` only
     (`lo = cur_idx`) so the character never snaps backwards into cleared/hot
     mob packs.
  d) Corpse popup readiness wait (`wait_for_corpse_popup_enabled`): explicitly
     distinguishes `corpse_popup_state == 1` (DISABLED countdown button, e.g.
     "10 Seconds until resurrection") from `corpse_popup_state == 2` (enabled
     Accept button at `(960, 232)`), never returning `ready_to_click=True` on
     state 1.
  e) Resilient telemetry read wrapper (`resilient_read`, `make_resilient_read`):
     retries transient `capture interrupted` / `waiting for advancing game
     frames` / `telemetry absent` errors with bounded backoff and `wait_ready`
     fallback, while re-raising programming or fatal errors immediately.
"""
from __future__ import annotations

import inspect
import math
import time
from typing import Callable, Sequence

from .combat import (
    NovaTracker,
    ensure_arcane_intellect,
    ensure_frost_armor,
    handle_ambush,
    has_active_armor,
)
from .constants import ActionBarConfig, load_live_action_bar_config
from .rotation import BlinkTracker, EvocationTracker, IcyVeinsTracker
from .targeting import rest_until_ready

try:
    from client_timed_key import TimedKey
except ImportError:  # pragma: no cover - fallback when scripts/ not on sys.path
    from ..client_timed_key import TimedKey  # type: ignore[no-redef]


__all__ = [
    'CORPSE_POPUP_ABSENT',
    'CORPSE_POPUP_COUNTDOWN_DISABLED',
    'CORPSE_POPUP_ACCEPT_ENABLED',
    'DEFAULT_CORPSE_ACCEPT_POINT',
    'TRANSIENT_READ_SUBSTRINGS',
    'is_transient_read_error',
    'resilient_read',
    'make_resilient_read',
    'wait_for_corpse_popup_enabled',
    'reanchor_transit_waypoint_monotonic',
    'is_resurrection_sickness_suspected',
    'fresh_tap_key',
    'ensure_permanent_buffs_and_consumables',
    'enforce_step0_combat_guard',
    'prepare_transit_entry',
]


CORPSE_POPUP_ABSENT = 0
CORPSE_POPUP_COUNTDOWN_DISABLED = 1
CORPSE_POPUP_ACCEPT_ENABLED = 2
DEFAULT_CORPSE_ACCEPT_POINT = (960, 232)

TRANSIENT_READ_SUBSTRINGS: tuple[str, ...] = (
    'capture interrupted',
    'waiting for advancing game frames',
    'telemetry absent',
    'telemetry unavailable',
    'no telemetry strip',
    'frame decode',
    'stale frame',
)


def is_transient_read_error(exc: BaseException) -> bool:
    """Return True when `exc` is a transient capture/telemetry hiccup safe to retry."""
    if not isinstance(exc, RuntimeError):
        return False
    msg = str(exc).lower()
    return any(token in msg for token in TRANSIENT_READ_SUBSTRINGS)


def _call_read_with_optional_ui_flag(read_fn: Callable, *, allow_ui_open: bool):
    if not allow_ui_open:
        return read_fn()
    try:
        return read_fn(allow_ui_open=True)
    except TypeError:
        return read_fn()


def _call_wait_ready(runtime, *, timeout: float, allow_ui_open: bool):
    wait_fn = getattr(runtime, 'wait_ready', None)
    if not callable(wait_fn):
        raise RuntimeError('wait_ready_unavailable')
    try:
        sig = inspect.signature(wait_fn)
    except (TypeError, ValueError):
        return wait_fn(timeout=timeout)
    kwargs = {}
    if 'timeout' in sig.parameters:
        kwargs['timeout'] = timeout
    if allow_ui_open and 'allow_ui_open' in sig.parameters:
        kwargs['allow_ui_open'] = True
    return wait_fn(**kwargs)


def resilient_read(
    runtime,
    *,
    allow_ui_open: bool = False,
    max_retries: int = 5,
    retry_sleep_s: float = 0.2,
    wait_ready_timeout: float = 15.0,
    sleep: Callable[[float], None] | None = None,
):
    """Read a live telemetry frame, retrying transient capture/telemetry glitches.

    Non-transient exceptions (e.g. TypeError, ValueError, or fatal owner errors)
    propagate immediately without retry.
    """
    eff_sleep = sleep if sleep is not None else getattr(runtime, 'sleep', time.sleep)
    attempts = max(1, int(max_retries))
    last_exc: BaseException | None = None

    for idx in range(attempts):
        try:
            return _call_read_with_optional_ui_flag(runtime.read, allow_ui_open=allow_ui_open)
        except Exception as exc:
            if not is_transient_read_error(exc):
                raise
            last_exc = exc
            if not getattr(runtime, 'running', True):
                raise
            if idx + 1 < attempts and retry_sleep_s > 0.0:
                eff_sleep(retry_sleep_s)

    if getattr(runtime, 'running', True) and callable(getattr(runtime, 'wait_ready', None)):
        try:
            return _call_wait_ready(
                runtime,
                timeout=wait_ready_timeout,
                allow_ui_open=allow_ui_open,
            )
        except Exception:
            if last_exc is not None:
                raise last_exc
            raise

    assert last_exc is not None
    raise last_exc


def make_resilient_read(
    runtime,
    *,
    allow_ui_open: bool = False,
    max_retries: int = 5,
    retry_sleep_s: float = 0.2,
    wait_ready_timeout: float = 15.0,
    sleep: Callable[[float], None] | None = None,
) -> Callable[[], dict]:
    """Return a 0-arg resilient read callable suitable for `handle_ambush` / `walk_to_waypoint`."""
    def _read() -> dict:
        return resilient_read(
            runtime,
            allow_ui_open=allow_ui_open,
            max_retries=max_retries,
            retry_sleep_s=retry_sleep_s,
            wait_ready_timeout=wait_ready_timeout,
            sleep=sleep,
        )

    return _read


def wait_for_corpse_popup_enabled(
    runtime,
    *,
    timeout: float = 135.0,
    poll_s: float = 0.25,
    allow_initial_absent_s: float = 0.0,
    read_fn: Callable[[], dict] | None = None,
) -> dict:
    """Wait until the corpse resurrection popup button is ENABLED (`corpse_popup_state == 2`).

    Explicitly distinguishes:
      - `corpse_popup_state == 0` (`CORPSE_POPUP_ABSENT`): popup not shown.
      - `corpse_popup_state == 1` (`CORPSE_POPUP_COUNTDOWN_DISABLED`): countdown
        active ("10 Seconds until resurrection"); button is DISABLED and MUST NOT
        be clicked.
      - `corpse_popup_state == 2` (`CORPSE_POPUP_ACCEPT_ENABLED`): Accept button
        is enabled and safe to click (default `(960, 232)` when raw coordinates
        are unavailable).
    """
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    reader = read_fn or make_resilient_read(runtime, allow_ui_open=True)

    started = clock()
    deadline = started + max(0.0, float(timeout))
    absent_deadline = started + max(0.0, float(allow_initial_absent_s))
    saw_countdown = False
    countdown_polls = 0
    state: dict | None = None

    while getattr(runtime, 'running', True):
        state = reader()
        if not state.get('dead'):
            return dict(
                ready_to_click=False,
                reason='already_alive',
                popup_state=int(state.get('corpse_popup_state', 0) or 0),
                saw_countdown_disabled=saw_countdown,
                countdown_polls=countdown_polls,
                accept_point=None,
                state=state,
            )
        if 'corpse_exists' in state and not state.get('corpse_exists'):
            return dict(
                ready_to_click=False,
                reason='corpse_missing',
                popup_state=int(state.get('corpse_popup_state', 0) or 0),
                saw_countdown_disabled=saw_countdown,
                countdown_polls=countdown_polls,
                accept_point=None,
                state=state,
            )
        if 'corpse_popup_state' not in state:
            return dict(
                ready_to_click=False,
                reason='corpse_popup_telemetry_unavailable',
                popup_state=None,
                saw_countdown_disabled=saw_countdown,
                countdown_polls=countdown_polls,
                accept_point=None,
                state=state,
            )

        ps = int(state['corpse_popup_state'])
        if ps == CORPSE_POPUP_ACCEPT_ENABLED:
            px = int(state.get('corpse_popup_x') or 0)
            py = int(state.get('corpse_popup_y') or 0)
            point = (px, py) if (px > 0 and py > 0) else DEFAULT_CORPSE_ACCEPT_POINT
            return dict(
                ready_to_click=True,
                reason='popup_enabled',
                popup_state=CORPSE_POPUP_ACCEPT_ENABLED,
                saw_countdown_disabled=saw_countdown,
                countdown_polls=countdown_polls,
                accept_point=point,
                state=state,
            )

        if ps == CORPSE_POPUP_COUNTDOWN_DISABLED:
            saw_countdown = True
            countdown_polls += 1
        elif ps == CORPSE_POPUP_ABSENT:
            if saw_countdown or clock() >= absent_deadline:
                return dict(
                    ready_to_click=False,
                    reason=(
                        'popup_disappeared_during_countdown'
                        if saw_countdown
                        else 'popup_absent'
                    ),
                    popup_state=CORPSE_POPUP_ABSENT,
                    saw_countdown_disabled=saw_countdown,
                    countdown_polls=countdown_polls,
                    accept_point=None,
                    state=state,
                )

        if clock() >= deadline:
            return dict(
                ready_to_click=False,
                reason='countdown_timeout' if saw_countdown else 'popup_timeout',
                popup_state=ps,
                saw_countdown_disabled=saw_countdown,
                countdown_polls=countdown_polls,
                accept_point=None,
                state=state,
            )
        sleep(poll_s)

    return dict(
        ready_to_click=False,
        reason='interrupted',
        popup_state=int(state.get('corpse_popup_state', 0)) if state else None,
        saw_countdown_disabled=saw_countdown,
        countdown_polls=countdown_polls,
        accept_point=None,
        state=state,
    )


def reanchor_transit_waypoint_monotonic(
    pos_xy: Sequence[float],
    waypoints: Sequence[Sequence[float]],
    cur_idx: int,
    *,
    lookahead: int = 25,
    dist_fn: Callable[[Sequence[float], Sequence[float]], float] | None = None,
) -> int:
    """Monotonic forward-only waypoint re-anchor (`lo = cur_idx`) for transit resumption.

    Never moves the cursor backwards (`result >= cur_idx`), preventing post-retreat
    backtracking loops (e.g. WP 450 -> 440 -> 430 -> 420) when resuming a road route.
    """
    n = len(waypoints)
    if n == 0:
        return 0
    lo = max(0, min(int(cur_idx), n - 1))
    hi = min(n, lo + max(0, int(lookahead)) + 1)

    def _dist(a: Sequence[float], b: Sequence[float]) -> float:
        if dist_fn is not None:
            return float(dist_fn(a, b))
        return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))

    best_idx = lo
    best_dist = _dist(pos_xy, waypoints[lo])
    for i in range(lo + 1, hi):
        d = _dist(pos_xy, waypoints[i])
        if d < best_dist:
            best_dist = d
            best_idx = i
    return best_idx


def is_resurrection_sickness_suspected(
    state: dict | None,
    *,
    expected_max_health: int | None = None,
    min_ratio: float = 0.75,
) -> dict:
    """Detect Spirit Healer Resurrection Sickness via severe `max_health` drop."""
    if not state or expected_max_health is None or int(expected_max_health) <= 0:
        return dict(suspected=False, ratio=None, observed_max_health=None, expected_max_health=expected_max_health)
    observed = int(state.get('max_health') or 0)
    expected = int(expected_max_health)
    if observed <= 0:
        return dict(suspected=False, ratio=None, observed_max_health=observed, expected_max_health=expected)
    ratio = observed / float(expected)
    return dict(
        suspected=(ratio < float(min_ratio)),
        ratio=round(ratio, 4),
        observed_max_health=observed,
        expected_max_health=expected,
    )


def fresh_tap_key(
    runtime,
    vk,
    *,
    hold_s: float = 0.065,
    read_fn: Callable[[], dict] | None = None,
    allow_ui_open: bool = False,
    allow_in_combat: bool = False,
    lease_type=TimedKey,
) -> dict:
    """Read a fresh foreground frame immediately before tapping `vk` via `send_key(vk, down)`.

    Eliminates two live failure modes:
      1. Stale fresh-frame guard errors (`input prohibited without fresh foreground
         observation`) after `time.sleep(...)` waits during conjuring/buffing.
      2. Wrong `send_key` signature (`send_key(vk, duration=...)` TypeError).
    """
    if vk is None:
        return dict(submitted=False, reason='key_unconfigured', state=None)
    reader = read_fn or make_resilient_read(runtime, allow_ui_open=allow_ui_open)
    sleep = getattr(runtime, 'sleep', time.sleep)
    state = reader()
    if (
        not getattr(runtime, 'running', True)
        or state.get('dead')
        or (state.get('combat') and not allow_in_combat)
        or (not allow_ui_open and (state.get('chat_open') or state.get('game_menu')))
    ):
        return dict(submitted=False, reason='gate_closed', state=state)

    with lease_type(lambda down: runtime.send_key(vk, down), hold_s):
        sleep(hold_s)
    return dict(submitted=True, reason='sent', state=state)


def _poll_cast_with_fresh_reads(
    runtime,
    wait_s: float,
    *,
    read_fn: Callable[[], dict],
    poll_s: float = 0.25,
) -> tuple[dict, bool]:
    """Wait up to `wait_s` while polling fresh frames; return `(state, interrupted_by_combat)`."""
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    end = clock() + max(0.0, float(wait_s))
    state = read_fn()
    while getattr(runtime, 'running', True) and clock() < end:
        if state.get('dead') or state.get('combat'):
            return state, bool(state.get('combat'))
        remaining = end - clock()
        if remaining <= 0.0:
            break
        sleep(min(poll_s, remaining))
        state = read_fn()
        if state.get('dead') or state.get('combat'):
            return state, bool(state.get('combat'))
        if not state.get('casting') and (clock() - (end - wait_s)) >= 0.6:
            # Cast finished early (or telemetry confirms no longer casting).
            break
    return state, bool(state.get('combat'))


def ensure_permanent_buffs_and_consumables(
    runtime,
    state: dict | None = None,
    *,
    action_bar=None,
    min_mana: int = 60,
    conjure_food: bool = True,
    conjure_water: bool = True,
    conjure_cast_wait_s: float = 3.2,
    buff_gcd_wait_s: float = 1.5,
    force_consumable_check: bool = False,
    read_fn: Callable[[], dict] | None = None,
    lease_type=TimedKey,
) -> dict:
    """Maintain permanent buffs (Frost/Mage Armor + Arcane Intellect) and conjured supplies OOC.

    Always obtains a fresh frame read immediately before every keypress so prior
    cast waits never trip the fresh-foreground-observation guard, and aborts
    immediately if combat begins at any point.
    """
    bar = action_bar if action_bar is not None else load_live_action_bar_config()
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    base_reader = read_fn or make_resilient_read(runtime)

    fresh_reads = 0

    def _fresh_read() -> dict:
        nonlocal fresh_reads
        fresh_reads += 1
        return base_reader()

    def _allowed(s: dict) -> bool:
        return bool(
            getattr(runtime, 'running', True)
            and not s.get('dead')
            and not s.get('combat')
            and not s.get('chat_open')
            and not s.get('game_menu')
        )

    cur = state if state is not None else _fresh_read()
    rec: dict = dict(
        ok=False,
        reason='init',
        frost_armor=None,
        arcane_intellect=None,
        conjured_food=None,
        conjured_water=None,
        fresh_reads=0,
        state=cur,
    )

    if cur.get('dead'):
        rec.update(ok=False, reason='player_dead', fresh_reads=fresh_reads, state=cur)
        return rec
    if cur.get('combat'):
        rec.update(ok=False, reason='in_combat', fresh_reads=fresh_reads, state=cur)
        return rec

    # 1. Permanent Armor buff (Frost/Ice Armor or configured Mage Armor)
    cur = _fresh_read()
    if cur.get('dead') or cur.get('combat'):
        rec.update(
            ok=False,
            reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
            fresh_reads=fresh_reads,
            state=cur,
        )
        return rec
    armor_res = ensure_frost_armor(
        cur,
        read=_fresh_read,
        send=runtime.send_key,
        allowed=_allowed,
        action_bar=bar,
        min_mana=min_mana,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )
    rec['frost_armor'] = armor_res
    cur = armor_res.get('after') or cur
    if cur.get('dead') or cur.get('combat'):
        rec.update(
            ok=False,
            reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
            fresh_reads=fresh_reads,
            state=cur,
        )
        return rec

    # If armor was just cast, wait out GCD using fresh reads so AI doesn't collide with GCD
    # and the fresh-frame guard stays warm.
    if armor_res.get('submitted') and buff_gcd_wait_s > 0.0:
        cur, in_combat = _poll_cast_with_fresh_reads(
            runtime,
            buff_gcd_wait_s,
            read_fn=_fresh_read,
            poll_s=0.25,
        )
        if cur.get('dead') or in_combat:
            rec.update(
                ok=False,
                reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
                fresh_reads=fresh_reads,
                state=cur,
            )
            return rec

    # 2. Arcane Intellect (always maintained alongside Frost Armor when known & OOC)
    cur = _fresh_read()
    if cur.get('dead') or cur.get('combat'):
        rec.update(
            ok=False,
            reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
            fresh_reads=fresh_reads,
            state=cur,
        )
        return rec
    ai_res = ensure_arcane_intellect(
        cur,
        read=_fresh_read,
        send=runtime.send_key,
        allowed=_allowed,
        action_bar=bar,
        min_mana=min_mana,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )
    rec['arcane_intellect'] = ai_res
    cur = ai_res.get('after') or cur
    if cur.get('dead') or cur.get('combat'):
        rec.update(
            ok=False,
            reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
            fresh_reads=fresh_reads,
            state=cur,
        )
        return rec

    if ai_res.get('submitted') and buff_gcd_wait_s > 0.0:
        cur, in_combat = _poll_cast_with_fresh_reads(
            runtime,
            buff_gcd_wait_s,
            read_fn=_fresh_read,
            poll_s=0.25,
        )
        if cur.get('dead') or in_combat:
            rec.update(
                ok=False,
                reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
                fresh_reads=fresh_reads,
                state=cur,
            )
            return rec

    # 3. Consumables check & conjure (Food + Water) with fresh-frame reads before each keypress
    has_cons_tel = bool(cur.get('consumables_telemetry')) or force_consumable_check
    if has_cons_tel:
        if conjure_food and not cur.get('has_food') and getattr(bar, 'conjure_food_key', None) is not None:
            cur = _fresh_read()
            if cur.get('dead') or cur.get('combat'):
                rec.update(
                    ok=False,
                    reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
                    fresh_reads=fresh_reads,
                    state=cur,
                )
                return rec
            if int(cur.get('power') or 0) >= int(min_mana):
                tap = fresh_tap_key(
                    runtime,
                    bar.conjure_food_key,
                    read_fn=_fresh_read,
                    lease_type=lease_type,
                )
                if tap.get('submitted'):
                    cur, in_combat = _poll_cast_with_fresh_reads(
                        runtime,
                        conjure_cast_wait_s,
                        read_fn=_fresh_read,
                    )
                    rec['conjured_food'] = dict(submitted=True, has_food=bool(cur.get('has_food')))
                    if cur.get('dead') or in_combat:
                        rec.update(
                            ok=False,
                            reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
                            fresh_reads=fresh_reads,
                            state=cur,
                        )
                        return rec
                else:
                    rec['conjured_food'] = dict(submitted=False, reason=tap.get('reason'))
            else:
                rec['conjured_food'] = dict(submitted=False, reason='low_mana')

        if conjure_water and not cur.get('has_water') and getattr(bar, 'conjure_water_key', None) is not None:
            cur = _fresh_read()
            if cur.get('dead') or cur.get('combat'):
                rec.update(
                    ok=False,
                    reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
                    fresh_reads=fresh_reads,
                    state=cur,
                )
                return rec
            if int(cur.get('power') or 0) >= int(min_mana):
                tap = fresh_tap_key(
                    runtime,
                    bar.conjure_water_key,
                    read_fn=_fresh_read,
                    lease_type=lease_type,
                )
                if tap.get('submitted'):
                    cur, in_combat = _poll_cast_with_fresh_reads(
                        runtime,
                        conjure_cast_wait_s,
                        read_fn=_fresh_read,
                    )
                    rec['conjured_water'] = dict(submitted=True, has_water=bool(cur.get('has_water')))
                    if cur.get('dead') or in_combat:
                        rec.update(
                            ok=False,
                            reason='player_dead' if cur.get('dead') else 'interrupted_by_combat',
                            fresh_reads=fresh_reads,
                            state=cur,
                        )
                        return rec
                else:
                    rec['conjured_water'] = dict(submitted=False, reason=tap.get('reason'))
            else:
                rec['conjured_water'] = dict(submitted=False, reason='low_mana')

    rec.update(ok=True, reason='ready', fresh_reads=fresh_reads, state=cur)
    return rec


def _is_under_attack_snapshot(state: dict, *, prev_hp: int | None = None) -> bool:
    """Lightweight under-attack check matching `recovery.is_under_attack` without circular imports."""
    if not state or state.get('dead'):
        return False
    if state.get('combat'):
        return True
    if prev_hp is not None and int(state.get('health') or 0) < int(prev_hp):
        return True
    if state.get('target_attacking_player'):
        return True
    return False


def enforce_step0_combat_guard(
    runtime,
    state: dict | None = None,
    *,
    origin: str = 'transit_entry',
    action_bar=None,
    combat_config=None,
    retreat_config=None,
    ambush_state=None,
    nova_tracker=None,
    blink_tracker=None,
    session_cooldowns: dict | None = None,
    heading_fn=None,
    in_bounds=None,
    nav3d=None,
    retreat_goal_world=None,
    escape_paths=None,
    prev_hp: int | None = None,
    expected_max_health: int | None = None,
    settle_timeout_s: float = 0.5,
    max_cycles: int = 3,
    read_fn: Callable[[], dict] | None = None,
    handle_ambush_fn=None,
    lease_type=TimedKey,
) -> dict:
    """HR-027 Step-0 combat self-defense gate for revive, transit entry, and script handoff.

    Runs BEFORE any buffs, conjuring, resting, or movement:
      - Reads a fresh frame via resilient read (tolerating transient capture glitches).
      - If combat / attack is active, immediately releases held movement keys,
        waits for `speed == 0.0` (preventing moving-cast failures), and dispatches
        to `handle_ambush` with resilient read until combat clears or `max_cycles`
        is reached.
      - Also reports `resurrection_sickness` check against `expected_max_health`.
    """
    bar = action_bar if action_bar is not None else load_live_action_bar_config()
    clock = getattr(runtime, 'clock', time.monotonic)
    sleep = getattr(runtime, 'sleep', time.sleep)
    reader = read_fn or make_resilient_read(runtime)

    cur = state if state is not None else reader()
    weakness = is_resurrection_sickness_suspected(
        cur,
        expected_max_health=expected_max_health,
    )

    if cur.get('dead'):
        return dict(
            ok=False,
            status='player_dead',
            combat_triggered=False,
            ambush_results=[],
            resurrection_sickness=weakness['suspected'],
            weakness_check=weakness,
            state=cur,
        )

    if not _is_under_attack_snapshot(cur, prev_hp=prev_hp):
        return dict(
            ok=True,
            status='peaceful',
            combat_triggered=False,
            ambush_results=[],
            resurrection_sickness=weakness['suspected'],
            weakness_check=weakness,
            state=cur,
        )

    from .recovery import AmbushResponse

    ambush = ambush_state if ambush_state is not None else AmbushResponse(clock=clock)
    nova = nova_tracker if nova_tracker is not None else NovaTracker(bar.nova_cooldown_s)
    blink = blink_tracker if blink_tracker is not None else BlinkTracker(bar.blink_cooldown_s)
    cooldowns = (
        session_cooldowns
        if session_cooldowns is not None
        else {'icy_veins': IcyVeinsTracker(bar.icy_veins_cooldown_s, duration_s=bar.icy_veins_duration_s)}
    )
    ambush_runner = handle_ambush_fn or handle_ambush
    ambush_results = []

    for _cycle in range(max(1, int(max_cycles))):
        if not getattr(runtime, 'running', True) or cur.get('dead') or not cur.get('combat'):
            break

        # Stop movement and settle momentum to speed == 0.0 before casting.
        release_keys = getattr(runtime, 'release_all_keys', None)
        if callable(release_keys):
            release_keys()
        if float(cur.get('speed') or 0.0) > 0.0 and settle_timeout_s > 0.0:
            settle_end = clock() + float(settle_timeout_s)
            while (
                getattr(runtime, 'running', True)
                and not cur.get('dead')
                and cur.get('combat')
                and float(cur.get('speed') or 0.0) > 0.0
                and clock() < settle_end
            ):
                sleep(0.03)
                cur = reader()

        if cur.get('dead') or not cur.get('combat') or not getattr(runtime, 'running', True):
            break

        ambush.fight_used = False
        ambush.retreat_used = False
        out = ambush_runner(
            cur,
            origin,
            ambush_state=ambush,
            read=reader,
            send=runtime.send_key,
            running=lambda: getattr(runtime, 'running', True),
            multiple=getattr(runtime, 'multiple_attackers', lambda: False),
            attacker_count=getattr(runtime, 'attacker_count', None),
            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
            enable_two_mob_kite=True,
            nova_tracker=nova,
            blink_tracker=blink,
            session_cooldowns=cooldowns,
            heading_fn=heading_fn,
            in_bounds=in_bounds,
            action_bar=bar,
            combat_config=combat_config,
            retreat_config=retreat_config,
            max_level_delta=(
                combat_config.effective_ambush_level_delta()
                if combat_config is not None
                else 4
            ),
            max_hp_cap=(
                combat_config.counterattack_max_hp
                if combat_config is not None
                else None
            ),
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        ambush_results.append(out)
        cur = out.get('state') or cur

    weakness = is_resurrection_sickness_suspected(
        cur,
        expected_max_health=expected_max_health,
    )
    if cur.get('dead'):
        status = 'player_dead'
        ok = False
    elif cur.get('combat'):
        status = 'combat_unresolved'
        ok = False
    else:
        status = 'combat_cleared'
        ok = True

    return dict(
        ok=ok,
        status=status,
        combat_triggered=True,
        ambush_results=ambush_results,
        resurrection_sickness=weakness['suspected'],
        weakness_check=weakness,
        state=cur,
    )


def prepare_transit_entry(
    runtime,
    *,
    origin: str = 'transit_entry',
    action_bar=None,
    combat_config=None,
    retreat_config=None,
    expected_max_health: int | None = None,
    prev_hp: int | None = None,
    ensure_buffs: bool = True,
    ensure_consumables: bool = True,
    allow_rest: bool = True,
    rest_min_hp_pct: int = 85,
    rest_min_mana: int = 600,
    rest_timeout_s: float = 35.0,
    evocation_tracker=None,
    heading_fn=None,
    in_bounds=None,
    nav3d=None,
    retreat_goal_world=None,
    escape_paths=None,
    read_fn: Callable[[], dict] | None = None,
    handle_ambush_fn=None,
    rest_fn=None,
    lease_type=TimedKey,
) -> dict:
    """Unified HR-027 entry/revive/handoff gate before overland transit movement.

    Enforces deterministic execution order:
      Step 0: `enforce_step0_combat_guard` (ALWAYS first — before buffs/conjuring/rest/move).
      Step 0b: Resurrection Sickness guard (`expected_max_health` baseline check).
      Step 1: Out-of-combat permanent buffs (Frost Armor + Arcane Intellect) &
              consumable replenishment (Food + Water) with fresh-frame reads.
      Step 2: Rest to safe HP/MP thresholds (re-entering step-0 combat guard if
              ambushed during prep or rest).
    """
    bar = action_bar if action_bar is not None else load_live_action_bar_config()
    reader = read_fn or make_resilient_read(runtime)
    order: list[str] = []

    # Step 0: HR-027 immediate combat self-defense BEFORE anything else.
    order.append('step0_combat_guard')
    guard = enforce_step0_combat_guard(
        runtime,
        origin=origin,
        action_bar=bar,
        combat_config=combat_config,
        retreat_config=retreat_config,
        heading_fn=heading_fn,
        in_bounds=in_bounds,
        nav3d=nav3d,
        retreat_goal_world=retreat_goal_world,
        escape_paths=escape_paths,
        prev_hp=prev_hp,
        expected_max_health=expected_max_health,
        read_fn=reader,
        handle_ambush_fn=handle_ambush_fn,
        lease_type=lease_type,
    )
    state = guard['state']
    if not guard['ok']:
        return dict(
            ok=False,
            status=guard['status'],
            order=order,
            combat_guard=guard,
            prep=None,
            rest=None,
            resurrection_sickness=guard['resurrection_sickness'],
            state=state,
        )

    # Step 0b: Halt before marching into hostile zones with Resurrection Sickness.
    if guard['resurrection_sickness']:
        order.append('resurrection_sickness_halt')
        return dict(
            ok=False,
            status='resurrection_sickness_detected',
            order=order,
            combat_guard=guard,
            prep=None,
            rest=None,
            resurrection_sickness=True,
            state=state,
        )

    # Step 1: Out-of-combat permanent buffs & consumables.
    prep = None
    if ensure_buffs or ensure_consumables:
        order.append('buffs_and_consumables')
        prep = ensure_permanent_buffs_and_consumables(
            runtime,
            state,
            action_bar=bar,
            conjure_food=ensure_consumables,
            conjure_water=ensure_consumables,
            read_fn=reader,
            lease_type=lease_type,
        )
        state = prep['state']
        if prep['reason'] == 'interrupted_by_combat' or state.get('combat'):
            order.append('post_prep_combat_guard')
            re_guard = enforce_step0_combat_guard(
                runtime,
                state,
                origin=f'{origin}_post_prep',
                action_bar=bar,
                combat_config=combat_config,
                retreat_config=retreat_config,
                heading_fn=heading_fn,
                in_bounds=in_bounds,
                nav3d=nav3d,
                retreat_goal_world=retreat_goal_world,
                escape_paths=escape_paths,
                expected_max_health=expected_max_health,
                read_fn=reader,
                handle_ambush_fn=handle_ambush_fn,
                lease_type=lease_type,
            )
            state = re_guard['state']
            if not re_guard['ok']:
                return dict(
                    ok=False,
                    status=re_guard['status'],
                    order=order,
                    combat_guard=re_guard,
                    prep=prep,
                    rest=None,
                    resurrection_sickness=re_guard['resurrection_sickness'],
                    state=state,
                )
        elif state.get('dead'):
            return dict(
                ok=False,
                status='player_dead',
                order=order,
                combat_guard=guard,
                prep=prep,
                rest=None,
                resurrection_sickness=False,
                state=state,
            )

    # Step 2: Rest if below HP/MP thresholds (re-guarding if ambushed during rest).
    rest_state = None
    max_hp = max(1, int(state.get('max_health') or 1))
    need_rest = (
        allow_rest
        and not state.get('dead')
        and not state.get('combat')
        and (
            int(state.get('health') or 0) < (rest_min_hp_pct / 100.0) * max_hp
            or int(state.get('power') or 0) < int(rest_min_mana)
        )
    )
    if need_rest:
        order.append('rest_until_ready')
        evoc = evocation_tracker if evocation_tracker is not None else EvocationTracker(bar.evocation_cooldown_s)
        eff_rest = rest_fn or rest_until_ready
        rest_state = eff_rest(
            runtime,
            min_hp_pct=rest_min_hp_pct,
            min_mana=rest_min_mana,
            evocation_tracker=evoc,
            action_bar=bar,
            timeout=rest_timeout_s,
        )
        state = rest_state
        if state.get('combat'):
            order.append('post_rest_combat_guard')
            post_guard = enforce_step0_combat_guard(
                runtime,
                state,
                origin=f'{origin}_post_rest',
                action_bar=bar,
                combat_config=combat_config,
                retreat_config=retreat_config,
                heading_fn=heading_fn,
                in_bounds=in_bounds,
                nav3d=nav3d,
                retreat_goal_world=retreat_goal_world,
                escape_paths=escape_paths,
                expected_max_health=expected_max_health,
                read_fn=reader,
                handle_ambush_fn=handle_ambush_fn,
                lease_type=lease_type,
            )
            state = post_guard['state']
            if not post_guard['ok']:
                return dict(
                    ok=False,
                    status=post_guard['status'],
                    order=order,
                    combat_guard=post_guard,
                    prep=prep,
                    rest=rest_state,
                    resurrection_sickness=post_guard['resurrection_sickness'],
                    state=state,
                )

    return dict(
        ok=(not state.get('dead') and not state.get('combat')),
        status='ready' if (not state.get('dead') and not state.get('combat')) else 'not_ready',
        order=order,
        combat_guard=guard,
        prep=prep,
        rest=rest_state,
        resurrection_sickness=False,
        state=state,
    )
