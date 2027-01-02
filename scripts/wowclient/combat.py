"""Combat casting, facing correction, hotkey Frost Nova, ambush response, and escape.

Key fixes consolidated here (replacing `eastvale_nova_owner_1120.py` + `eastvale_forward_owner_1120.py`):
  1. `cast_spell_guarded`: Fixes the `guarded=True` premature `spell_failed` return bug.
     In WoW 3.3.5a, `UNIT_SPELLCAST_FAILED` (`kind=3`, `reason=0`) can arrive 1 tick
     before `UI_ERROR_MESSAGE` (`kind=5`, `reason=5` facing). We now wait up to
     `error_grace_s` (default 0.22s) for the matching UI error code before falling back
     to `'spell_failed'`.
  2. `OPPOSITE_THEN_SIDES = (180, 90, 270)`: For WoW's +-90 deg (180 deg) front cast cone,
     an `error_5` means the target is behind the player; turning 180 deg first places the
     entire rear hemisphere in front, with 90/270 flanks covering melee hitbox clipping.
  3. `cast_instant_hotkey`: Triggers Frost Nova (`4`) / Frost Armor (`3`) directly via
     verified action bar hotkeys (~50ms, works while moving with W held) instead of slow
     character-by-character `/cast ...` chat typing.
  4. Unified `retreat_with_nova` & `handle_ambush`: Shares `client_attacker_guard`,
     `client_ambush_response`, and `client_forward_escape` across login, post-revive exit,
     and patrol.
"""
from dataclasses import dataclass, field
import inspect
import math
import random
import threading
import time

from client_ambush_response import AmbushResponse, acquire_attacker, actionable_attacker
from client_attacker_guard import ZERO, attacker_binding, below_retreat_health, may_finish
from client_facing_cast import cast_feedback, cast_with_facing
from .turning import turn_and_confirm_pluggable as turn_and_confirm
from client_forward_escape import ForwardEscape, angle_error
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .config import (
    CombatKiteConfig,
    DEFAULT_MAX_TARGET_LEVEL_DELTA,
    RetreatPolicyConfig,
    estimated_ordinary_mob_max_hp,
    is_below_retreat_health,
    resolve_counterattack_max_hp,
)
from .constants import (
    ActionBarConfig,
    DUSKWOOD_XY_RATIO,
    ELWYNN_XY_RATIO,
    EVENT_CAST_FAILED,
    EVENT_CAST_SUCCEEDED,
    EVENT_UI_ERROR,
    HASH_DUST_DEVIL,
    HASH_LUPOS,
    HASH_MORBENT_FEL,
    HASH_MORLADIM,
    HASH_STITCHES,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_WESTFALL,
    REASON_FACING,
    REASON_IN_PROGRESS,
    REASON_MANA,
    REASON_NOT_READY,
    REASON_RANGE,
    SPELL_BLINK,
    SPELL_ICE_BARRIER,
    SPELL_ICY_VEINS,
    SPELL_MAGE_ARMOR,
    SPELL_MANA_SHIELD,
    ZERO_GUID,
    VK_A,
    VK_D,
    VK_ESCAPE,
    VK_S,
    VK_W,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_map_id,
    zone_norm_to_world,
    zone_xy_ratio,
    zone_yd_scale,
)
from .cast_timer import CastTimer
from .navigation import (
    LAND_RUN_SPEED_MIN,
    WESTFALL_EAST_DRY_LAND_X,
    _ray_hits_hard_danger,
    choose_safe_retreat_decision,
    clamp_escape_heading,
    forward_vector,
    heading_to,
    is_westfall_river_dry_land,
    world_dist,
    xy,
)
from .rotation import (
    BlinkTracker,
    CombatContext,
    OPPOSITE_THEN_TRIAD,
    SkillCooldownTracker,
    TARGET_FACING_TRIAD_STEP_DEG,
    TRIAD_FACING_OFFSETS,
    build_combat_rotation,
    build_escape_pipeline,
    next_target_facing_step_deg,
)

OPPOSITE_THEN_SIDES = (180, 90, 270)
QUARTER_THEN_OPPOSITE = (90, 180, 270)
AMBUSH_TRIAD_TURN_PLAN = (
    (math.pi, 'attacker_bound_after_180'),
    (math.radians(120.0), 'attacker_bound_after_triad'),
    (math.radians(240.0), 'attacker_bound_after_triad'),
)
AMBUSH_PURE_TRIAD_TURN_PLAN = (
    (math.radians(120.0), 'attacker_bound_after_triad'),
    (math.radians(240.0), 'attacker_bound_after_triad'),
    (0.0, 'attacker_bound_after_triad'),
)
BACKSTEP_SEPARATION_HOLD_S = 0.90  # ~4.05 yd (~3 steps) at WoW 3.3.5a 4.5 yd/s backpedal speed
BACKSTEP_STRAFE_FALLBACK_S = 0.55  # ~3.8 yd lateral strafe if backed against a wall/stump


def step_back_separate_from_target(
    cur_s,
    *,
    read,
    send,
    running,
    in_bounds=None,
    abort_fn=None,
    step_s=BACKSTEP_SEPARATION_HOLD_S,
    strafe_s=BACKSTEP_STRAFE_FALLBACK_S,
    prefer_strafe_key=VK_A,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Step backward ~3 steps (`VK_S` ~0.90s ≈ 4 yd) to separate from an overlapping/LoS-blocked mob.

    Universal combat & ambush recovery primitive:
      - Breaks WoW 3.3.5a hitbox overlap (`r ~= 0` causing persistent `error_5` facing loops)
        and small gravestone/tree-stump LoS blocks (`error_6`) without triggering full-HP retreats.
      - Continuously guards `in_bounds`, `running`, `dead`, `chat_open`/`game_menu`, and `abort_fn`
        (e.g. `<30%` HP or `3+` adds).
      - If backpedal stalls against an obstacle (`speed <= 0` for 0.20s after 0.30s grace),
        automatically executes a bounded lateral strafe (`VK_A` / `VK_D`) to still separate.
      - Waits briefly (`<= 0.30s`) for `speed == 0` settle so the next cast can start cleanly.
    Returns `(state, reason)` where `reason` is `'backstep'`, `'strafe_fallback'`, `'out_of_bounds'`,
    or `'safety'`.
    """
    if in_bounds is not None and not in_bounds(cur_s):
        return cur_s, 'out_of_bounds'
    if (cur_s.get('dead') or not running() or cur_s.get('chat_open') or cur_s.get('game_menu')
            or (abort_fn is not None and abort_fn(cur_s))):
        return cur_s, 'safety'

    def _run_move_key(vk, hold_s):
        st_m = cur_s
        started = clock()
        zero_since = None
        abort_reason = None
        with lease_type(lambda down: send(vk, down), float(hold_s)) as mv_lease:
            while not mv_lease.expired.wait(0.04):
                st_m = read()
                now_t = clock()
                if (st_m.get('dead') or not running() or st_m.get('chat_open') or st_m.get('game_menu')
                        or (abort_fn is not None and abort_fn(st_m))):
                    abort_reason = 'safety'
                    break
                if in_bounds is not None and not in_bounds(st_m):
                    abort_reason = 'out_of_bounds'
                    break
                if (now_t - started) >= 0.30 - 1e-9:
                    if float(st_m.get('speed') or 0.0) <= 0.0:
                        if zero_since is None:
                            zero_since = now_t
                        elif (now_t - zero_since) >= 0.20 - 1e-9:
                            abort_reason = 'obstacle_stall'
                            break
                    else:
                        zero_since = None
        return read(), abort_reason

    cur_s, reason = _run_move_key(VK_S, step_s)
    outcome = 'backstep'
    if reason == 'obstacle_stall' and strafe_s > 0.0:
        cur_s, s_reason = _run_move_key(prefer_strafe_key, strafe_s)
        outcome = 'strafe_fallback' if s_reason not in ('safety', 'out_of_bounds') else s_reason
    elif reason in ('safety', 'out_of_bounds'):
        outcome = reason

    settle_end = clock() + 0.30
    while running() and clock() < settle_end and cur_s.get('speed') and not cur_s.get('dead'):
        sleep(0.03)
        cur_s = read()
    return cur_s, outcome

COMBAT_FRAME_READ_MAX_RETRIES = 3
COMBAT_FRAME_READ_BACKOFF_S = (0.15, 0.20, 0.25)
COMBAT_FRAME_READ_MAX_WINDOW_S = 1.5


def _is_transient_combat_frame_error(exc):
    """Return True only for transient stale / advancing-frame RuntimeErrors during combat."""
    if not isinstance(exc, RuntimeError):
        return False
    msg = str(exc).lower()
    return (
        'waiting for advancing game frames' in msg
        or 'stale frame' in msg
        or 'stale_frame' in msg
    )


def _read_combat_resilient(read, *, max_retries=COMBAT_FRAME_READ_MAX_RETRIES,
                           backoff_schedule=COMBAT_FRAME_READ_BACKOFF_S,
                           max_window_s=COMBAT_FRAME_READ_MAX_WINDOW_S,
                           running=None, clock=time.monotonic, sleep=time.sleep,
                           stats=None):
    """Read a live combat frame with strictly bounded retries on transient stale-frame hiccups.

    Only retries `waiting for advancing game frames` / transient stale-frame `RuntimeError`s:
      - At most `max_retries` retries (clamped to `<= 3`);
      - Short backoff (`0.15s–0.25s`, clamped to remaining window);
      - Hard total tolerance window `<= max_window_s` (clamped to `<= 1.5s`);
      - Records `combat_frame_read_retries`, `combat_frame_read_recoveries`, and
        `combat_frame_read_failures` into `stats` when provided.
    Non-transient errors, `running() == False`, or exceeding the retry/time cap re-raise
    immediately so callers abort cleanly into safe retreat / `safe_finish`.
    """
    cap_retries = max(0, min(int(max_retries), COMBAT_FRAME_READ_MAX_RETRIES))
    cap_window = max(0.0, min(float(max_window_s), COMBAT_FRAME_READ_MAX_WINDOW_S))
    started = clock()
    retries_used = 0
    while True:
        try:
            frame = read()
            if retries_used > 0 and stats is not None:
                stats['combat_frame_read_recoveries'] = int(stats.get('combat_frame_read_recoveries', 0)) + 1
            return frame
        except RuntimeError as exc:
            if not _is_transient_combat_frame_error(exc):
                raise
            if running is not None and not running():
                if stats is not None:
                    stats['combat_frame_read_failures'] = int(stats.get('combat_frame_read_failures', 0)) + 1
                raise
            elapsed = max(0.0, clock() - started)
            if retries_used >= cap_retries or elapsed >= cap_window:
                if stats is not None:
                    stats['combat_frame_read_failures'] = int(stats.get('combat_frame_read_failures', 0)) + 1
                raise
            delay = (
                float(backoff_schedule[min(retries_used, len(backoff_schedule) - 1)])
                if backoff_schedule
                else 0.15
            )
            delay = max(0.0, min(delay, cap_window - elapsed))
            retries_used += 1
            if stats is not None:
                stats['combat_frame_read_retries'] = int(stats.get('combat_frame_read_retries', 0)) + 1
            if delay > 0.0:
                sleep(delay)
            if running is not None and not running():
                if stats is not None:
                    stats['combat_frame_read_failures'] = int(stats.get('combat_frame_read_failures', 0)) + 1
                raise


def _wrap_combat_read(read, *, running=None, clock=time.monotonic, sleep=time.sleep,
                      stats=None, max_retries=COMBAT_FRAME_READ_MAX_RETRIES,
                      backoff_schedule=COMBAT_FRAME_READ_BACKOFF_S,
                      max_window_s=COMBAT_FRAME_READ_MAX_WINDOW_S):
    if getattr(read, '_is_combat_resilient', False):
        return read

    def _safe_read():
        return _read_combat_resilient(
            read,
            max_retries=max_retries,
            backoff_schedule=backoff_schedule,
            max_window_s=max_window_s,
            running=running,
            clock=clock,
            sleep=sleep,
            stats=stats,
        )

    _safe_read._is_combat_resilient = True
    return _safe_read


def cast_spell_guarded(key, spell_id, guid, *, read, send, can_cast,
                       deadline=None, tap_s=0.065, wait_s=0.85,
                       error_grace_s=0.22, retreat_health_fn=None,
                       initial_state=None,
                       clock=time.monotonic,
                       sleep=time.sleep, lease_type=TimedKey):
    """Press action-bar hotkey `key` for `spell_id` and classify new cast feedback.

    Waits briefly (`error_grace_s`) after `UNIT_SPELLCAST_FAILED` so a trailing
    `UI_ERROR_MESSAGE` (e.g. `error_5` facing) is not lost as generic `spell_failed`.
    When `initial_state` is supplied (already freshly read by caller), skips the
    redundant pre-tap full `read()`.
    """
    retreat_check = retreat_health_fn or below_retreat_health
    before = initial_state if initial_state is not None else read()
    if deadline is not None and clock() >= deadline:
        return 'facing_budget', before
    if not can_cast(before):
        return 'precast_gate', before

    with lease_type(lambda down: send(key, down), tap_s):
        sleep(tap_s)

    end = clock() + wait_s
    if deadline is not None:
        end = min(end, deadline)

    failed_seen_at = None
    last_state = before
    while clock() < end:
        state = read()
        last_state = state
        if state['target_guid'] != guid:
            return 'identity', state
        if state.get('dead') or retreat_check(state):
            return 'cast_interrupted', state
        feedback = cast_feedback(before, state, guid, spell_id)
        if feedback is not None:
            if feedback != 'spell_failed':
                return feedback, state
            if failed_seen_at is None:
                failed_seen_at = clock()
            if (clock() - failed_seen_at) >= error_grace_s:
                return 'spell_failed', state
        sleep(0.025)

    if failed_seen_at is not None:
        return 'spell_failed', last_state
    return 'timeout', last_state


class NovaTracker:
    """Tracks Frost Nova hotkey cooldown across fights and retreats."""

    def __init__(self, cooldown_s=25.0):
        self.cooldown_s = cooldown_s
        self.last_cast_mono = -1e9
        self.retry_after_mono = -1e9

    def ready(self, state, now, *, min_mana=55, spell_id=122):
        return (
            (now - self.last_cast_mono) >= self.cooldown_s
            and now >= self.retry_after_mono
            and spell_id in state.get('known_spells', ())
            and state.get('power', 0) >= min_mana
            and not state.get('dead')
            and not state.get('chat_open')
            and not state.get('game_menu')
        )


def cast_instant_hotkey(key, spell_id, *, read, send, allowed,
                        confirm_timeout=0.45, tap_s=0.065,
                        clock=time.monotonic, sleep=time.sleep,
                        lease_type=TimedKey):
    """Trigger an instant hotkey spell (e.g. Frost Nova `4`, Frost Armor `3`) without chat."""
    before = read()
    if not allowed(before):
        return dict(submitted=False, succeeded=False, reason='gate_closed', before=before, after=before)

    with lease_type(lambda down: send(key, down), tap_s):
        sleep(tap_s)

    end = clock() + confirm_timeout
    after = before
    while clock() < end:
        after = read()
        events = [
            e for e in after.get('events', ())
            if 0 < (e['serial'] - before['event_serial']) % 65536 < 32768
            and e['spell'] == spell_id
        ]
        if any(e['kind'] == EVENT_CAST_SUCCEEDED for e in events):
            return dict(submitted=True, succeeded=True, reason='succeeded', before=before, after=after, events=events)
        if events:
            return dict(submitted=True, succeeded=False, reason='failed_event', before=before, after=after, events=events)
        sleep(0.03)
    return dict(submitted=True, succeeded=False, reason='unconfirmed', before=before, after=after, events=[])


def has_active_armor(state, action_bar=None):
    """True when the configured Mage armor buff (Frost/Ice Armor or Mage Armor) is active."""
    if not state:
        return False
    bar = action_bar or ActionBarConfig()
    want_mage = (bar.effective_armor_spell == SPELL_MAGE_ARMOR)
    if state.get('mage_armor_telemetry'):
        if want_mage:
            return bool(state.get('mage_armor'))
        return bool(state.get('frost_armor')) and not bool(state.get('mage_armor'))
    if want_mage and 'mage_armor' in state:
        return bool(state.get('mage_armor'))
    return bool(state.get('frost_armor') or state.get('armor_active'))


def ensure_frost_armor(state, *, read, send, allowed, action_bar=None,
                       min_mana=60, clock=time.monotonic,
                       sleep=time.sleep, lease_type=TimedKey):
    """Ensure the configured Mage armor (Frost/Ice Armor or Mage Armor) is active out of combat."""
    bar = action_bar or ActionBarConfig()
    armor_key = bar.effective_armor_key
    armor_spell = bar.effective_armor_spell
    if has_active_armor(state, bar):
        return dict(submitted=False, succeeded=True, reason='already_active', before=state, after=state)
    if (armor_key is None
            or armor_spell not in state.get('known_spells', ())
            or state.get('power', 0) < min_mana
            or state.get('dead')
            or state.get('combat')
            or state.get('casting')
            or state.get('chat_open')
            or state.get('game_menu')):
        return dict(submitted=False, succeeded=False, reason='not_ready', before=state, after=state)
    return cast_instant_hotkey(
        armor_key,
        armor_spell,
        read=read,
        send=send,
        allowed=allowed,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )


def ensure_arcane_intellect(state, *, read, send, allowed, action_bar=None,
                            min_mana=60, clock=time.monotonic,
                            sleep=time.sleep, lease_type=TimedKey):
    """Ensure Arcane Intellect (`F3`, spell 1459) is cast when missing, learned, and out of combat."""
    bar = action_bar or ActionBarConfig()
    if state.get('arcane_intellect'):
        return dict(submitted=False, succeeded=True, reason='already_active', before=state, after=state)
    if (bar.arcane_intellect_key is None
            or bar.arcane_intellect_spell not in state.get('known_spells', ())
            or state.get('power', 0) < min_mana
            or state.get('dead')
            or state.get('combat')
            or state.get('casting')
            or state.get('chat_open')
            or state.get('game_menu')):
        return dict(submitted=False, succeeded=False, reason='not_ready', before=state, after=state)
    # Wait out any active GCD (e.g. immediately after casting Frost Armor) so F3 is never swallowed.
    if int(state.get('gcd_remaining_ms') or 0) > 0:
        gcd_deadline = clock() + min(1.8, int(state.get('gcd_remaining_ms') or 0) / 1000.0 + 0.15)
        while clock() < gcd_deadline and allowed(state) and int(state.get('gcd_remaining_ms') or 0) > 0:
            sleep(0.06)
            state = read()
        if not allowed(state) or state.get('arcane_intellect'):
            return dict(
                submitted=False,
                succeeded=bool(state.get('arcane_intellect')),
                reason='already_active' if state.get('arcane_intellect') else 'interrupted_during_gcd',
                before=state,
                after=state,
            )
    return cast_instant_hotkey(
        bar.arcane_intellect_key,
        bar.arcane_intellect_spell,
        read=read,
        send=send,
        allowed=allowed,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )


from .combat_shields import (
    should_cast_ice_barrier,
    should_summon_water_elemental,
    should_use_ice_block,
    should_use_mana_gem,
    try_emergency_ice_block,
    try_emergency_mana_gem,
    try_summon_water_elemental,
)


def ensure_ice_barrier(state, *, read, send, allowed, action_bar=None,
                       tracker=None, min_mana=None, allow_in_combat=False,
                       clock=time.monotonic, sleep=time.sleep,
                       lease_type=TimedKey):
    """Pre-cast Ice Barrier (spell 11426, 30s CD, 60s absorb + 100% pushback immunity)."""
    bar = action_bar or ActionBarConfig()
    if state.get('ice_barrier'):
        return dict(submitted=False, succeeded=True, reason='already_active', before=state, after=state)
    eff_min_mana = int(bar.ice_barrier_min_mana if min_mana is None else min_mana)
    known = state.get('known_spells', ())
    if (bar.ice_barrier_key is None
            or (known and bar.ice_barrier_spell not in known)
            or state.get('power', 0) < eff_min_mana
            or state.get('dead')
            or (state.get('combat') and not allow_in_combat)
            or state.get('casting')
            or state.get('chat_open')
            or state.get('game_menu')):
        return dict(submitted=False, succeeded=False, reason='not_ready', before=state, after=state)
    now = clock()
    if tracker is not None and not tracker.ready(
        state, now, min_mana=eff_min_mana, spell_id=bar.ice_barrier_spell, require_known=False
    ):
        return dict(submitted=False, succeeded=False, reason='cooldown', before=state, after=state)
    res = cast_instant_hotkey(
        bar.ice_barrier_key,
        bar.ice_barrier_spell,
        read=read,
        send=send,
        allowed=allowed,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )
    if res.get('succeeded') or res.get('after', {}).get('ice_barrier'):
        res['succeeded'] = True
        if tracker is not None:
            tracker.record_success(clock())
    elif res.get('submitted') and tracker is not None:
        tracker.record_backoff(clock(), 4.0)
    return res


def try_hotkey_retreat_shield(state, *, read, send, allowed, key, spell_id, buff_field,
                              tracker=None, min_mana=0,
                              failed_backoff_s=4.0, cooldown_backoff_s=6.0,
                              tap_s=0.065, confirm_timeout=0.35,
                              clock=time.monotonic, sleep=time.sleep,
                              lease_type=TimedKey):
    """Non-blocking instant self-shield tap (`Ice Barrier` / `Mana Shield`) during retreat.

    Never releases movement keys (`W` stays held in the caller's lease). Enforces
    `gcd_remaining_ms == 0`, mana, buff absence, and bounded cooldown/backoff tracking
    so failed or on-CD casts immediately record backoff and let running continue.
    """
    before = state
    if key is None:
        return dict(submitted=False, succeeded=False, reason='hotkey_unbound', confirm=None, before=before, after=before)
    if before.get(buff_field):
        return dict(submitted=False, succeeded=True, reason='already_active', confirm='buff', before=before, after=before)
    if int(before.get('gcd_remaining_ms') or 0) > 0:
        return dict(submitted=False, succeeded=False, reason='gcd_active', confirm=None, before=before, after=before)
    now = clock()
    if tracker is not None and not tracker.ready(
        before, now, min_mana=min_mana, spell_id=spell_id, require_known=False
    ):
        return dict(submitted=False, succeeded=False, reason='not_ready', confirm=None, before=before, after=before)
    if not allowed(before) or int(before.get('power') or 0) < int(min_mana):
        return dict(submitted=False, succeeded=False, reason='gate_closed', confirm=None, before=before, after=before)

    before_serial = before.get('event_serial', 0)
    with lease_type(lambda down: send(key, down), tap_s):
        sleep(tap_s)

    end = clock() + confirm_timeout
    after = before
    succeeded = False
    reason = 'unconfirmed'
    confirm = None

    while clock() < end:
        after = read()
        if after.get('dead'):
            reason = 'player_dead'
            break
        if after.get(buff_field):
            succeeded = True
            reason = 'succeeded'
            confirm = 'buff'
            break
        events = after.get('events', ())
        new_events = [
            e for e in events
            if 0 < (e['serial'] - before_serial) % 65536 < 32768
        ]
        ui_errs = [e['reason'] for e in new_events if e['kind'] == EVENT_UI_ERROR]
        if REASON_NOT_READY in ui_errs:
            reason = 'cooldown'
            break
        if REASON_MANA in ui_errs:
            reason = 'low_mana'
            break
        if any(e['kind'] == EVENT_CAST_FAILED and e.get('spell', 0) in (0, spell_id) for e in new_events):
            reason = 'failed_event'
            break
        if any(e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell', 0) in (0, spell_id) for e in new_events):
            succeeded = True
            reason = 'succeeded'
            confirm = 'cast_event'
            break
        if (not events
                and after.get('cast_succeeded', 0) != before.get('cast_succeeded', 0)
                and after.get('event_spell', 0) in (0, spell_id)):
            succeeded = True
            reason = 'succeeded'
            confirm = 'counter'
            break
        sleep(0.03)

    if tracker is not None:
        if succeeded:
            tracker.record_success(clock())
        elif reason == 'cooldown':
            tracker.record_backoff(clock(), max(float(failed_backoff_s), float(cooldown_backoff_s)))
        else:
            tracker.record_backoff(clock(), float(failed_backoff_s))

    return dict(
        submitted=True,
        succeeded=succeeded,
        reason=reason,
        confirm=confirm,
        before=before,
        after=after,
    )


def try_hotkey_fire_blast(state, guid, *, read, send, can_cast,
                          action_bar=None, tap_s=0.065, confirm_timeout=0.38,
                          clock=time.monotonic, sleep=time.sleep,
                          lease_type=TimedKey):
    """Attempt instant Fire Blast hotkey weave (20 yd range, 8s CD, zero cast pushback).

    Prioritizes explicit `UNIT_SPELLCAST_SUCCEEDED` for `bar.fire_blast_spell` (2136)
    so an in-flight Fireball (`133`) landing and dropping target HP or emitting a
    trailing `133` completion event is never misclassified as Fire Blast success (which
    would lock out Fire Blast for 8.5s and stall 1.55s GCD). Retains a safe legacy
    fallback (`spell == 0` cast-succeeded or eventless counter advance when
    `event_spell` is not another known spell) and exits promptly with `'target_gone'`
    if the target dies or disappears without a Fire Blast cast event.
    """
    bar = action_bar or ActionBarConfig()
    if bar.fire_blast_key is None:
        return 'hotkey_unbound', state
    if not can_cast(state) or state.get('power', 0) < bar.fire_blast_min_mana:
        return 'not_ready', state

    before = state
    before_serial = before.get('event_serial', 0)
    with lease_type(lambda down: send(bar.fire_blast_key, down), tap_s):
        sleep(tap_s)

    end = clock() + confirm_timeout
    after = before
    while clock() < end:
        after = read()
        if after['dead']:
            return 'player_dead', after

        events = after.get('events', ())
        new_events = [
            e for e in events
            if 0 < (e['serial'] - before_serial) % 65536 < 32768
        ]
        # 1) Primary v19+ confirmation: explicit Fire Blast (2136) cast-succeeded event.
        if any(
            e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell') == bar.fire_blast_spell
            for e in new_events
        ):
            return 'succeeded', after
        serial_advanced = 0 < (after.get('event_serial', 0) - before_serial) % 65536 < 32768
        if (serial_advanced
                and after.get('event_kind') == EVENT_CAST_SUCCEEDED
                and after.get('event_spell') == bar.fire_blast_spell):
            return 'succeeded', after

        # 2) Explicit UI error rejection (>20yd range, facing, still on CD).
        ui_errs = [e['reason'] for e in new_events if e['kind'] == EVENT_UI_ERROR]
        if REASON_RANGE in ui_errs:
            return 'out_of_range', after
        if REASON_FACING in ui_errs:
            return 'facing', after
        if REASON_NOT_READY in ui_errs:
            return 'cooldown', after

        # 3) Safe legacy fallback for unmapped pre-v19 probes (`spell == 0` only;
        #    never accept another mapped spell such as Fireball 133).
        if any(
            e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell', 0) == 0
            for e in new_events
        ):
            return 'succeeded', after
        if (not events
                and after.get('cast_succeeded', 0) != before.get('cast_succeeded', 0)
                and after.get('event_spell', 0) in (0, bar.fire_blast_spell)):
            return 'succeeded', after

        # 4) Target died or vanished (e.g. finished by an in-flight Fireball) without
        #    a Fire Blast cast event: exit immediately without locking 8.5s Fire Blast CD.
        if after['target_guid'] != guid or after['target_dead']:
            return 'target_gone', after

        sleep(0.03)
    return 'unconfirmed', after


def try_hotkey_brain_freeze_fireball(state, guid, *, read, send, can_cast,
                                     action_bar=None, tap_s=0.065, confirm_timeout=0.38,
                                     clock=time.monotonic, sleep=time.sleep,
                                     lease_type=TimedKey):
    """Attempt instant 0-mana Brain Freeze Fireball proc via `bar.fireball_key`.

    Strictly requires `state.get('brain_freeze') == True` before tapping `bar.fireball_key`
    so a stale call can never trigger a slow 3.0s normal Fireball cast. Confirms via
    explicit `EVENT_CAST_SUCCEEDED` for `bar.fireball_spell` (133) OR `brain_freeze` buff
    consumption on subsequent telemetry frames.
    """
    bar = action_bar or ActionBarConfig()
    if bar.fireball_key is None:
        return 'hotkey_unbound', state
    if not state.get('brain_freeze'):
        return 'no_proc', state
    if not can_cast(state):
        return 'not_ready', state

    before = state
    before_serial = before.get('event_serial', 0)
    with lease_type(lambda down: send(bar.fireball_key, down), tap_s):
        sleep(tap_s)

    end = clock() + confirm_timeout
    after = before
    while clock() < end:
        after = read()
        if after.get('dead'):
            return 'player_dead', after

        events = after.get('events', ())
        new_events = [
            e for e in events
            if 0 < (e['serial'] - before_serial) % 65536 < 32768
        ]
        if any(
            e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell') == bar.fireball_spell
            for e in new_events
        ):
            return 'succeeded', after
        serial_advanced = 0 < (after.get('event_serial', 0) - before_serial) % 65536 < 32768
        if (serial_advanced
                and after.get('event_kind') == EVENT_CAST_SUCCEEDED
                and after.get('event_spell') == bar.fireball_spell):
            return 'succeeded', after

        ui_errs = [e['reason'] for e in new_events if e['kind'] == EVENT_UI_ERROR]
        if REASON_RANGE in ui_errs:
            return 'out_of_range', after
        if REASON_FACING in ui_errs:
            return 'facing', after
        if REASON_NOT_READY in ui_errs:
            return 'cooldown', after

        # Brain Freeze buff consumed on frame without UI error -> instant Fireball launched!
        if not after.get('brain_freeze') and not after.get('casting'):
            return 'succeeded', after

        if any(
            e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell', 0) == 0
            for e in new_events
        ):
            return 'succeeded', after

        if after.get('target_guid') != guid or after.get('target_dead'):
            return 'target_gone', after

        sleep(0.03)
    return 'unconfirmed', after


def try_hotkey_nova(state, *, read, send, allowed, tracker,
                    action_bar=None, failed_backoff_s=2.5,
                    clock=time.monotonic, sleep=time.sleep,
                    lease_type=TimedKey):
    """Fire Frost Nova via configured action-bar hotkey if bound, learned, off CD, and enough mana.

    Only records full `cooldown_s` (25s) when `cast_instant_hotkey` confirms
    `succeeded=True`; on `failed_event` (e.g. residual server CD `error_3`) or
    `unconfirmed`, applies a short retry backoff (`failed_backoff_s`) instead
    of locking out Nova for 25 seconds.
    """
    bar = action_bar or ActionBarConfig()
    if bar.frost_nova_key is None:
        return dict(submitted=False, succeeded=False, reason='hotkey_unbound', before=state, after=state)
    now = clock()
    if not tracker.ready(state, now, min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell):
        return dict(submitted=False, succeeded=False, reason='not_ready', before=state, after=state)
    res = cast_instant_hotkey(
        bar.frost_nova_key,
        bar.frost_nova_spell,
        read=read,
        send=send,
        allowed=allowed,
        clock=clock,
        sleep=sleep,
        lease_type=lease_type,
    )
    if res.get('succeeded'):
        tracker.last_cast_mono = clock()
        tracker.retry_after_mono = -1e9
    elif res.get('submitted'):
        tracker.retry_after_mono = clock() + failed_backoff_s
    return res


def try_hotkey_blink(state, *, read, send, allowed, tracker=None,
                     action_bar=None, key=None, spell_id=None,
                     min_mana=None, min_level=None,
                     tap_s=0.065, confirm_timeout=0.35,
                     failed_backoff_s=2.0,
                     clock=time.monotonic, sleep=time.sleep,
                     lease_type=TimedKey):
    """Fire Blink (spell 1953) via configured action-bar hotkey (`-` / Slot 11).

    Confirms success via either:
      1. `UNIT_SPELLCAST_SUCCEEDED` for spell `1953` or unmapped `0` (since v19
         probe does not map Blink's name in `spell_id()`), OR
      2. Instantaneous forward teleport displacement (`world_dist >= 0.0040`).
    Records full 15.5s CD on confirmation, or short retry backoff on cooldown/unconfirmed.
    """
    bar = action_bar or ActionBarConfig()
    blink_vk = bar.blink_key if key is None else key
    blink_sp = bar.blink_spell if spell_id is None else spell_id
    mana_req = bar.blink_min_mana if min_mana is None else min_mana
    lvl_req = bar.blink_min_level if min_level is None else min_level

    before = state
    before_pos = list(xy(before))
    if blink_vk is None:
        return dict(
            submitted=False, succeeded=False, reason='hotkey_unbound', confirm=None,
            displacement_map_dist=0.0, displacement_est_yd=0.0,
            before_pos=before_pos, after_pos=before_pos, before=before, after=before,
        )
    now = clock()
    if tracker is not None and not tracker.ready(
        before, now, min_mana=mana_req, spell_id=blink_sp, require_known=False, min_level=lvl_req
    ):
        return dict(
            submitted=False, succeeded=False, reason='not_ready', confirm=None,
            displacement_map_dist=0.0, displacement_est_yd=0.0,
            before_pos=before_pos, after_pos=before_pos, before=before, after=before,
        )
    lvl = int(before.get('level') or 0)
    if (not allowed(before)
            or before.get('power', 0) < mana_req
            or (lvl_req > 0 and lvl > 0 and lvl < lvl_req)):
        return dict(
            submitted=False, succeeded=False, reason='gate_closed', confirm=None,
            displacement_map_dist=0.0, displacement_est_yd=0.0,
            before_pos=before_pos, after_pos=before_pos, before=before, after=before,
        )

    before_serial = before.get('event_serial', 0)
    with lease_type(lambda down: send(blink_vk, down), tap_s):
        sleep(tap_s)

    xy_ratio = zone_xy_ratio(before.get('zone_hash'))
    yd_scale = zone_yd_scale(before.get('zone_hash'))
    end = clock() + confirm_timeout
    after = before
    succeeded = False
    reason = 'unconfirmed'
    confirm = None
    max_jump = 0.0

    while clock() < end:
        after = read()
        if after.get('dead'):
            reason = 'player_dead'
            break
        cur_jump = (
            world_dist(xy(before), xy(after), xy_ratio)
            if after.get('zone_hash') == before.get('zone_hash')
            else 0.0
        )
        if cur_jump > max_jump:
            max_jump = cur_jump

        events = after.get('events', ())
        new_events = [
            e for e in events
            if 0 < (e['serial'] - before_serial) % 65536 < 32768
        ]
        ui_errs = [e['reason'] for e in new_events if e['kind'] == EVENT_UI_ERROR]
        if REASON_NOT_READY in ui_errs:
            reason = 'cooldown'
            break
        if REASON_MANA in ui_errs:
            reason = 'low_mana'
            break
        if any(e['kind'] == EVENT_CAST_FAILED and e.get('spell', 0) in (0, blink_sp) for e in new_events):
            reason = 'failed_event'
            break
        if any(e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell', 0) in (0, blink_sp) for e in new_events):
            succeeded = True
            reason = 'succeeded'
            confirm = 'cast_event'
            # Let one short frame land so after_pos reflects post-blink coordinates.
            if max_jump < 0.0040:
                sleep(0.05)
                after = read()
                if after.get('zone_hash') == before.get('zone_hash'):
                    max_jump = max(max_jump, world_dist(xy(before), xy(after), xy_ratio))
            break
        if max_jump >= 0.0040:
            succeeded = True
            reason = 'succeeded'
            confirm = 'displacement'
            break
        if (not events
                and after.get('cast_succeeded', 0) != before.get('cast_succeeded', 0)
                and after.get('event_spell', 0) in (0, blink_sp)):
            succeeded = True
            reason = 'succeeded'
            confirm = 'counter'
            break
        sleep(0.03)

    if tracker is not None:
        if succeeded:
            tracker.record_success(clock())
        else:
            tracker.record_backoff(clock(), failed_backoff_s)

    return dict(
        submitted=True,
        succeeded=succeeded,
        reason=reason,
        confirm=confirm,
        displacement_map_dist=round(max_jump, 5),
        displacement_est_yd=round(max_jump * yd_scale, 1),
        before_pos=before_pos,
        after_pos=list(xy(after)),
        before=before,
        after=after,
    )


def try_hotkey_icy_veins(state, *, read, send, can_cast,
                         action_bar=None, key=None, spell_id=None,
                         min_mana=None, min_level=None,
                         tap_s=0.065, confirm_timeout=0.35,
                         clock=time.monotonic, sleep=time.sleep,
                         lease_type=TimedKey):
    """Fire 0-GCD Icy Veins (spell 12472) via configured action-bar hotkey (`=` / Slot 12).

    Confirms success via either:
      1. `state['icy_veins']` buff bit 7 becoming True, OR
      2. `UNIT_SPELLCAST_SUCCEEDED` for spell `12472` (or unmapped `0`).
    Returns `(result, latest_state)`.
    """
    bar = action_bar or ActionBarConfig()
    iv_vk = bar.icy_veins_key if key is None else key
    iv_sp = bar.icy_veins_spell if spell_id is None else spell_id
    mana_req = bar.icy_veins_min_mana if min_mana is None else min_mana
    lvl_req = bar.icy_veins_min_level if min_level is None else min_level

    before = state
    if iv_vk is None:
        return 'unbound', before
    if before.get('icy_veins'):
        return 'already_active', before
    lvl = int(before.get('level') or 0)
    if (not can_cast(before)
            or before.get('power', 0) < mana_req
            or (lvl_req > 0 and lvl > 0 and lvl < lvl_req)):
        return 'gate_closed', before

    before_serial = before.get('event_serial', 0)
    with lease_type(lambda down: send(iv_vk, down), tap_s):
        sleep(tap_s)

    end = clock() + confirm_timeout
    after = before
    while clock() < end:
        after = read()
        if after.get('dead'):
            return 'player_dead', after
        if after.get('icy_veins'):
            return 'succeeded', after
        events = after.get('events', ())
        new_events = [
            e for e in events
            if 0 < (e['serial'] - before_serial) % 65536 < 32768
        ]
        if any(
            e['kind'] == EVENT_CAST_SUCCEEDED and e.get('spell', 0) in (0, iv_sp)
            for e in new_events
        ):
            return 'succeeded', after
        serial_advanced = 0 < (after.get('event_serial', 0) - before_serial) % 65536 < 32768
        if (serial_advanced
                and after.get('event_kind') == EVENT_CAST_SUCCEEDED
                and after.get('event_spell', 0) in (0, iv_sp)):
            return 'succeeded', after
        ui_errs = [e['reason'] for e in new_events if e['kind'] == EVENT_UI_ERROR]
        if REASON_NOT_READY in ui_errs:
            return 'cooldown', after
        if REASON_MANA in ui_errs:
            return 'low_mana', after
        if any(
            e['kind'] == EVENT_CAST_FAILED and e.get('spell', 0) in (0, iv_sp)
            for e in new_events
        ):
            return 'failed_event', after
        if (not events
                and after.get('cast_succeeded', 0) != before.get('cast_succeeded', 0)
                and after.get('event_spell', 0) in (0, iv_sp)):
            return 'succeeded', after
        sleep(0.03)
    return 'unconfirmed', after


@dataclass
class FightResult:
    outcome: str
    guid: str
    xp_gain: int
    before: dict
    after: dict
    casts: list = field(default_factory=list)
    facing_turns: list = field(default_factory=list)
    defense_result: str = None
    skill_stats: dict = field(default_factory=dict)
    rotation_skills: list = field(default_factory=list)
    last_error_reason: int = 0
    cast_spell_failed_retries: int = 0


_HIGH_THREAT_NAME_HASHES = (
    HASH_DUST_DEVIL,
    HASH_STITCHES,
    HASH_MORLADIM,
    HASH_LUPOS,
    HASH_MORBENT_FEL,
)


def _can_multi_attacker_harvest(state, guid, ctx, bar, *, max_level_delta=1):
    """True when player is healthy (>=65% HP) and primary target is non-elite, <=Lv+delta, and in execute/harvest range."""
    if ctx.multi_harvest_used:
        return False
    if state.get('dead') or state.get('chat_open') or state.get('game_menu') or state.get('speed'):
        return False
    if below_retreat_health(state):
        return False
    max_hp = int(state.get('max_health') or 0)
    hp = int(state.get('health') or 0)
    if max_hp <= 0 or hp * 100 < max_hp * 65:
        return False
    if state.get('power', 0) < 25:
        return False
    if (state.get('target_guid') != guid
            or state.get('target_dead')
            or not state.get('target_attackable')
            or state.get('spell_range') != 1):
        return False
    if int(state.get('target_class') or 0) not in (1, 5):
        return False
    if state.get('target_name_hash') in _HIGH_THREAT_NAME_HASHES:
        return False
    p_lvl = int(state.get('level') or 0)
    t_lvl = int(state.get('target_level') or 0)
    eff_delta = max(0, int(max_level_delta))
    if p_lvl > 0 and (t_lvl <= 0 or t_lvl > p_lvl + eff_delta):
        return False
    t_hp = int(state.get('target_health') or 0)
    t_max = int(state.get('target_max_health') or 0)
    if t_hp <= 0:
        return False
    dist = state.get('target_distance', 0) or 0
    fb_in_range = not (0 < dist < 1000.0 and dist > 20.0)
    low_pct = t_max > 0 and t_hp * 10 <= t_max * 3
    low_abs = bar.fire_blast_execute_hp_abs > 0 and t_hp <= int(bar.fire_blast_execute_hp_abs)
    low_one_hit = ctx.observed_hit > 0 and t_hp <= int(ctx.observed_hit)
    deep_fb_harvest = (
        ctx.primary_casts_started() >= 4
        and bar.fire_blast_key is not None
        and fb_in_range
        and t_hp <= max(155, int(bar.fire_blast_execute_hp_abs))
        and (t_max <= 0 or t_hp * 100 <= t_max * 40)
    )
    return bool(low_pct or low_abs or low_one_hit or deep_fb_harvest)


def _normalize_killed_guids(recently_killed_guids):
    if recently_killed_guids is None:
        return frozenset()
    raw = recently_killed_guids() if callable(recently_killed_guids) else recently_killed_guids
    return frozenset(g for g in (raw or ()) if g and g != ZERO)


def _mask_killed_attacker_state(state, killed):
    if not killed or not isinstance(state, dict):
        return state
    att_g = state.get('attacker_guid', ZERO)
    if att_g and att_g != ZERO and att_g in killed:
        return dict(state, attacker_guid=ZERO, attacker_serial=0, attacker_at=0)
    return state


def _resolve_attacker_count(state, guid, multiple, attacker_count, *, recently_killed_guids=None):
    """Return total active engaged mobs (primary + ADDs), excluding dead/recently-killed GUIDs.

    Returns None if only boolean `multiple` is available.
    """
    killed = _normalize_killed_guids(recently_killed_guids)
    eff_state = _mask_killed_attacker_state(state, killed)
    if killed:
        cnt_owner = getattr(attacker_count, '__self__', None) if attacker_count is not None else None
        mul_owner = getattr(multiple, '__self__', None) if multiple is not None else None
        owner = cnt_owner if attacker_count is not None else mul_owner
        if owner is not None and (attacker_count is None or cnt_owner is owner):
            active_fn = getattr(owner, 'active_attackers', None)
            if callable(active_fn):
                live = set(active_fn(eff_state, guid)) - killed
                if isinstance(eff_state, dict) and eff_state.get('target_dead'):
                    t_g = eff_state.get('target_guid', ZERO)
                    if t_g and t_g != ZERO:
                        live.discard(t_g)
                return len(live)
    if attacker_count is not None:
        return int(attacker_count(eff_state, guid))
    owner = getattr(multiple, '__self__', None)
    cnt_fn = getattr(owner, 'attacker_count', None) if owner is not None else None
    if cnt_fn is not None:
        return int(cnt_fn(eff_state, guid))
    return None


def _has_multiple_live_attackers(state, guid, multiple, attacker_count=None, *, recently_killed_guids=None):
    """True iff at least one live (non-dead, non-recently-killed) attacker exists besides `guid`."""
    killed = _normalize_killed_guids(recently_killed_guids)
    eff_state = _mask_killed_attacker_state(state, killed)
    if killed:
        cnt_owner = getattr(attacker_count, '__self__', None) if attacker_count is not None else None
        mul_owner = getattr(multiple, '__self__', None) if multiple is not None else None
        owner = mul_owner if (attacker_count is None or cnt_owner is mul_owner) else None
        if owner is not None:
            active_fn = getattr(owner, 'active_attackers', None)
            if callable(active_fn):
                live = set(active_fn(eff_state, guid)) - killed
                if isinstance(eff_state, dict) and eff_state.get('target_dead'):
                    t_g = eff_state.get('target_guid', ZERO)
                    if t_g and t_g != ZERO:
                        live.discard(t_g)
                live.discard(guid)
                return bool(live)
    if not multiple(eff_state, guid):
        return False
    cnt = _resolve_attacker_count(
        eff_state,
        guid,
        multiple,
        attacker_count,
        recently_killed_guids=killed if killed else None,
    )
    if cnt is not None and cnt <= 1:
        return False
    return True


def _two_mob_kite_back_heading(state, combat_facing, *, cleared_trail=None, in_bounds=None,
                               prefer_heading_fn=None, transit_forward_escape=False):
    """Select the safe retreat/cleared-trail heading for 2/3-mob Nova + turn + Blink kiting.

    Default (`transit_forward_escape=False`, wilderness grinding):
      Enforces Winterfall ~180° back-off discipline: when `prefer_heading_fn` (`escape_paths`)
      points within `< 1.57 rad` (90°) of `combat_facing` (charging through or flanking the frozen
      mobs), prefer truly opposite `cleared_trail` or `(combat_facing + pi)` first, falling back
      to `pref_h` ONLY if all backward rays hit hard danger.

    HR-037 (`transit_forward_escape=True`, overland route transit):
      When running a route (`walk_route_guarded`) and encountering danger, prefer escaping
      FORWARD toward the destination (`prefer_heading_fn`) whenever the ray is clear of hard
      danger (never forcing a 180° U-turn back toward origin/cliff walls), trying small-angle
      fan offsets (`±0.35 / ±0.70 rad`) if straight-ahead hits hard danger before falling back
      to backward retreat.
    """
    xy_ratio = zone_xy_ratio(state.get('zone_hash'))
    combat_f = float(combat_facing) % math.tau
    pref_h = None
    pref_safe = False
    if prefer_heading_fn is not None:
        raw_pref = prefer_heading_fn(state)
        if raw_pref is not None:
            pref_h = float(raw_pref) % math.tau
            pref_safe = not _ray_hits_hard_danger(state, pref_h, in_bounds, xy_ratio=xy_ratio)
            if transit_forward_escape:
                # Strict overland escape rule: ONLY forward along the original route
                # (`pref_h`) or reverse along the original route (`pref_h + pi`).
                # Never blink sideways/arbitrarily into walls or cliffs!
                if pref_safe:
                    return pref_h, 'transit_forward_escape', None
                rev_h = (pref_h + math.pi) % math.tau
                if not _ray_hits_hard_danger(state, rev_h, in_bounds, xy_ratio=xy_ratio):
                    return rev_h, 'transit_reverse_escape', None
                return pref_h, 'transit_forward_escape_fallback', None
            elif pref_safe and abs(angle_error(pref_h, combat_f)) >= 1.57:
                return pref_h, 'prefer_retreat_anchor', None
    if cleared_trail is not None and hasattr(cleared_trail, 'backtrack_candidate'):
        cand = cleared_trail.backtrack_candidate(
            state,
            in_bounds=in_bounds,
            min_dist=0.0060,
            max_dist=0.0900,
            avoid_facing=combat_f,
            min_away_rad=1.57 if pref_safe else 1.05,
        )
        if cand is not None:
            return cand['heading'], 'cleared_trail', cand['anchor']
    opp = (combat_f + math.pi) % math.tau
    if in_bounds is not None:
        px, py = xy(state)
        for delta in (0.0, 0.35, -0.35, 0.70, -0.70, 1.05, -1.05):
            cand_h = (opp + delta) % math.tau
            vx, vy = forward_vector(cand_h, xy_ratio)
            safe = True
            for d in (0.005, 0.011, 0.018):
                probe = dict(state, pos_x=px + vx * d, pos_y=py + vy * d)
                if _is_hard_danger(probe, in_bounds):
                    safe = False
                    break
            if safe:
                return cand_h, 'opposite_clear', None
        if pref_h is not None and pref_safe:
            return pref_h, 'prefer_retreat_anchor', None
    return opp, 'opposite_default', None


def is_second_mob_in_execute(state, combat_config=None, *, action_bar=None,
                             observed_hit=0, fire_blast_ready=True):
    """True when the currently selected 2nd mob has entered execute range.

    Triggers when the living attackable target is either:
      - <= `combat_config.second_mob_execute_target_hp_pct`% HP (default 35%), OR
      - <= `observed_hit + Fire Blast R3 coverage` (when a recent effective hit was observed).
    """
    c_cfg = combat_config or CombatKiteConfig()
    bar = action_bar or ActionBarConfig()
    if (not state.get('target_exists')
            or not state.get('target_attackable')
            or state.get('target_dead')):
        return False
    t_hp = int(state.get('target_health') or 0)
    t_max = int(state.get('target_max_health') or 0)
    if t_hp <= 0:
        return False
    if t_max > 0 and t_hp * 100 <= c_cfg.second_mob_execute_target_hp_pct * t_max:
        return True
    if observed_hit and observed_hit > 0:
        fb_cov = (
            max(135, int(bar.fire_blast_execute_hp_abs or 0))
            if (fire_blast_ready
                and bar.fire_blast_key is not None
                and int(state.get('power') or 0) >= bar.fire_blast_min_mana)
            else 0
        )
        if t_hp <= int(observed_hit) + fb_cov:
            return True
    return False


def decide_second_mob_action(state, *, remaining_attackers=1, combat_config=None,
                             nova_tracker=None, blink_tracker=None,
                             action_bar=None, now=None, observed_hit=0,
                             max_power=None):
    """Decide whether to kite-kill the remaining 2nd mob or safely retreat after killing Mob #1.

    Never abandons a killable 2nd mob when `remaining_attackers <= max(1, max_adds_to_fight - 1)`
    and ANY of the three conditions holds:
      1. Player HP% >= `second_mob_engage_min_hp_pct` (default 60%, configurable e.g. 40%),
         mana >= `second_mob_engage_min_mana` (default 100), and (when `max_power` is known)
         mana% >= `second_mob_engage_min_mana_pct` (default 25%).
      2. A kiting skill (Frost Nova or Blink, respecting enable flags) is ready, player HP% >=
         `second_mob_kite_skill_min_hp_pct` (default 40%), mana >= kite + cast floor, and
         (when `max_power` is known) mana% >= `second_mob_engage_min_mana_pct`.
      3. Mob #2 is already in execute range (`is_second_mob_in_execute`) AND player HP% >=
         `second_mob_execute_player_min_hp_pct` (default 30%) AND mana >= `second_mob_execute_min_mana`.
    """
    c_cfg = combat_config or CombatKiteConfig()
    bar = action_bar or ActionBarConfig()
    t_now = time.monotonic() if now is None else float(now)
    max_hp = int(state.get('max_health') or 0)
    hp = int(state.get('health') or 0)
    power = int(state.get('power') or 0)
    eff_max_mp = int(max_power or state.get('max_power') or 0)
    hp_pct = round(hp * 100.0 / max_hp, 1) if max_hp > 0 else 0.0
    mana_pct = round(power * 100.0 / eff_max_mp, 1) if eff_max_mp > 0 else None
    mana_pct_ok = bool(
        c_cfg.second_mob_engage_min_mana_pct <= 0
        or eff_max_mp <= 0
        or power * 100 >= c_cfg.second_mob_engage_min_mana_pct * eff_max_mp
    )

    nova_ready = bool(
        c_cfg.kite_nova_enabled
        and nova_tracker is not None
        and nova_tracker.ready(state, t_now, min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell)
    )
    blink_ready = bool(
        c_cfg.kite_blink_enabled
        and bar.blink_key is not None
        and blink_tracker is not None
        and blink_tracker.ready(
            state,
            t_now,
            min_mana=bar.blink_min_mana,
            spell_id=bar.blink_spell,
            require_known=False,
            min_level=bar.blink_min_level,
        )
    )
    target_in_execute = is_second_mob_in_execute(
        state,
        c_cfg,
        action_bar=bar,
        observed_hit=observed_hit,
    )

    base = dict(
        hp=hp,
        max_health=max_hp,
        hp_pct=hp_pct,
        power=power,
        max_power=eff_max_mp,
        mana_pct=mana_pct,
        remaining_attackers=int(remaining_attackers),
        nova_ready=nova_ready,
        blink_ready=blink_ready,
        target_in_execute=target_in_execute,
    )
    max_remaining = max(1, int(c_cfg.max_adds_to_fight) - 1)
    if int(remaining_attackers) > max_remaining:
        return dict(decision='safe_retreat', reason='too_many_remaining_adds', **base)
    if state.get('dead') or max_hp <= 0:
        return dict(decision='safe_retreat', reason='invalid_or_dead', **base)
    hp_direct_ok = bool(
        hp * 100 >= c_cfg.second_mob_engage_min_hp_pct * max_hp
        and power >= c_cfg.second_mob_engage_min_mana
    )
    if hp_direct_ok and mana_pct_ok:
        return dict(decision='kite_kill_second', reason='hp_and_mana_ready', **base)
    kite_mp_costs = []
    if nova_ready:
        kite_mp_costs.append(bar.nova_min_mana + c_cfg.min_cast_mana)
    if blink_ready:
        kite_mp_costs.append(bar.blink_min_mana + c_cfg.min_cast_mana)
    kite_direct_ok = bool(
        (not c_cfg.dense_mob_mode or int(remaining_attackers) <= 1) and kite_mp_costs
        and hp * 100 >= c_cfg.second_mob_kite_skill_min_hp_pct * max_hp
        and power >= max(c_cfg.second_mob_engage_min_mana, min(kite_mp_costs))
    )
    if kite_direct_ok and mana_pct_ok:
        return dict(decision='kite_kill_second', reason='kite_tool_ready', **base)
    if (target_in_execute
            and hp * 100 >= c_cfg.second_mob_execute_player_min_hp_pct * max_hp
            and power >= c_cfg.second_mob_execute_min_mana):
        return dict(decision='kite_kill_second', reason='target_in_execute_range', **base)
    if (int(remaining_attackers) == 0
            and hp_pct >= 70.0
            and (mana_pct >= 30.0 or power >= 1200)):
        return dict(decision='kite_kill_second', reason='no_remaining_attackers_healthy', **base)
    if not mana_pct_ok and (hp_direct_ok or kite_direct_ok):
        if hp_pct >= 70.0 and (mana_pct >= 30.0 or power >= 1200):
            return dict(decision='kite_kill_second', reason='hp_healthy_mana_sufficient', **base)
        return dict(decision='safe_retreat', reason='low_mana_pct', **base)
    return dict(decision='safe_retreat', reason='insufficient_hp_or_mana_no_kite', **base)


def _execute_kite_step(state, combat_facing, *, read, send, running,
                       nova_tracker, blink_tracker=None,
                       cleared_trail=None, in_bounds=None,
                       prefer_heading_fn=None,
                       transit_forward_escape=False,
                       action_bar=None, kite_run_s=0.55,
                       fallback_run_s=1.35, use_blink=True,
                       require_nova=True, primary_guid=None,
                       randomize_kite_run=False,
                       post_blink_run_range_s=None,
                       abort_fn=None, clock=time.monotonic,
                       sleep=time.sleep, lease_type=TimedKey):
    """Execute strict (Frost Nova ->) turn to cleared trail -> run (+ Blink) -> turn back kite step.

    NEVER runs or Blinks before turning away from `combat_facing` toward the cleared trail.
    When `require_nova=False`, performs a Blink-only kite along the cleared trail (used against
    Mob #2 when Frost Nova is on CD but Blink is ready).
    Returns `(ok, reason, latest_state, rec)`.
    """
    bar = action_bar or ActionBarConfig()
    xy_ratio = zone_xy_ratio(state.get('zone_hash'))
    combat_pos = xy(state)
    rec = dict(
        steps=[],
        nova=None,
        kite_heading=None,
        kite_source=None,
        kite_anchor=None,
        blink=None,
        face_back_heading=None,
        primary_guid=primary_guid,
        target_switched=False,
    )

    if not running() or state.get('dead') or not state.get('combat'):
        return False, 'ineligible', state, rec
    if abort_fn is not None and abort_fn(state):
        return False, 'aborted', state, rec

    # Step 1: Cancel any active cast and (if require_nova) cast Frost Nova to root pursuers.
    if state.get('casting'):
        with lease_type(lambda down: send(VK_ESCAPE, down), 0.065):
            sleep(0.065)
        state = read()
        if not running() or state.get('dead') or not state.get('combat'):
            return False, 'ended_after_cancel', state, rec

    if require_nova:
        if nova_tracker is None or not nova_tracker.ready(state, clock(), min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell):
            return False, 'nova_not_ready', state, rec

        # Retry Frost Nova across a brief 1.6s GCD window if an instant cast (e.g. Fire Blast)
        # just triggered GCD (`last_error_reason == 3`) so healthy 2-mob fights don't falsely retreat.
        nova_res = None
        gcd_deadline = clock() + 1.65
        for _gcd_try in range(4):
            nova_res = try_hotkey_nova(
                state,
                read=read,
                send=send,
                allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                tracker=nova_tracker,
                action_bar=bar,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            state = nova_res.get('after', state)
            if nova_res.get('succeeded') or not running() or state.get('dead') or not state.get('combat'):
                break
            if abort_fn is not None and abort_fn(state):
                break
            if clock() >= gcd_deadline:
                break
            # Clear temporary failed_backoff_s only while riding out a 1.5s GCD collision
            nova_tracker.retry_after_mono = -1e9
            sleep(0.35)
            state = read()
        state = nova_res['after']
        rec['nova'] = nova_res
        if not nova_res.get('succeeded'):
            return False, 'nova_failed', state, rec
        rec['steps'].append('frost_nova')

        if not running() or state.get('dead') or not state.get('combat'):
            return False, 'ended_after_nova', state, rec
        if abort_fn is not None and abort_fn(state):
            return False, 'aborted_after_nova', state, rec
    else:
        if (not use_blink
                or bar.blink_key is None
                or blink_tracker is None
                or not blink_tracker.ready(
                    state,
                    clock(),
                    min_mana=bar.blink_min_mana,
                    spell_id=bar.blink_spell,
                    require_known=False,
                    min_level=bar.blink_min_level,
                )):
            return False, 'blink_not_ready', state, rec

    # Step 2a: Explicitly turn toward the cleared safe trail (opposite direction) BEFORE running/Blinking.
    kite_h, kite_src, kite_anchor = _two_mob_kite_back_heading(
        state,
        combat_facing,
        cleared_trail=cleared_trail,
        in_bounds=in_bounds,
        prefer_heading_fn=prefer_heading_fn,
        transit_forward_escape=transit_forward_escape,
    )
    rec['kite_heading'] = kite_h
    rec['kite_source'] = kite_src
    rec['kite_anchor'] = kite_anchor

    confirmed, _pulses = turn_and_confirm(
        kite_h,
        state,
        read=read,
        send=send,
        allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
        deadline=clock() + 2.5,
        clock=clock,
        lease_type=lease_type,
        tolerance=0.16,
    )
    if confirmed is None:
        return False, 'turn_back_unconfirmed', read(), rec
    state = confirmed
    rec['steps'].append('turn_to_cleared_trail')

    if not running() or state.get('dead') or not state.get('combat'):
        return False, 'ended_after_turn', state, rec
    if abort_fn is not None and abort_fn(state):
        return False, 'aborted_after_turn', state, rec

    def _kite_path_safe(cur_s, heading, dists=(0.005, 0.011)):
        if in_bounds is None:
            return True
        vx, vy = forward_vector(heading % math.tau, xy_ratio)
        px, py = xy(cur_s)
        for d in dists:
            if _is_hard_danger(dict(cur_s, pos_x=px + vx * d, pos_y=py + vy * d), in_bounds):
                return False
        return True

    # Step 2b: Run a few steps along the cleared safe trail to open initial melee separation.
    eff_kite_run_s = (
        random.uniform(0.50, 0.80)
        if randomize_kite_run and kite_run_s > 0.05
        else kite_run_s
    )
    if eff_kite_run_s > 0.05 and _kite_path_safe(state, kite_h, dists=(0.005,)):
        with lease_type(lambda down: send(VK_W, down), eff_kite_run_s) as lease:
            while not lease.expired.wait(0.04):
                state = read()
                if not running() or state['dead'] or not state['combat']:
                    break
                if abort_fn is not None and abort_fn(state):
                    break
                if not _kite_path_safe(state, kite_h, dists=(0.005,)):
                    break
        rec['steps'].append('run_cleared_trail')
        state = read()

    if not running() or state.get('dead') or not state.get('combat'):
        return False, 'ended_after_run', state, rec
    if abort_fn is not None and abort_fn(state):
        return False, 'aborted_after_run', state, rec

    # Step 2c: Immediately Blink along the cleared trail (ONLY while aligned and clear of hard danger).
    blinked = False
    if (use_blink
            and bar.blink_key is not None
            and blink_tracker is not None
            and abs(angle_error(kite_h, state.get('facing', 0.0) % math.tau)) <= 0.26
            and _kite_path_safe(state, kite_h, dists=(0.005, 0.011))
            and blink_tracker.ready(
                state,
                clock(),
                min_mana=bar.blink_min_mana,
                spell_id=bar.blink_spell,
                require_known=False,
                min_level=bar.blink_min_level,
            )):
        # Maximize Frost Nova's 1.5s GCD window: if GCD is still active (>80ms) before Blink
        # or if Blink returns REASON_NOT_READY, keep holding W along the safe kite heading
        # (bounded up to +0.90s extra) instead of releasing W and standing still in sleep(0.25).
        gcd_run_used_s = 0.0
        gcd_run_cap_s = 0.90

        def _run_w_during_gcd(cur_s, slice_s):
            t_start = clock()
            if slice_s <= 0.02 or not _kite_path_safe(cur_s, kite_h, dists=(0.005,)):
                return cur_s, 0.0
            with lease_type(lambda down: send(VK_W, down), slice_s) as gcd_lease:
                while not gcd_lease.expired.wait(0.03):
                    cur_s = read()
                    if not running() or cur_s['dead'] or not cur_s['combat']:
                        break
                    if abort_fn is not None and abort_fn(cur_s):
                        break
                    if abs(angle_error(kite_h, cur_s.get('facing', 0.0) % math.tau)) > 0.26:
                        break
                    if not _kite_path_safe(cur_s, kite_h, dists=(0.005,)):
                        break
                    if 0 < int(cur_s.get('gcd_remaining_ms') or 0) <= 60:
                        break
            cur_s = read()
            return cur_s, max(0.0, clock() - t_start)

        pre_gcd_ms = int(state.get('gcd_remaining_ms') or 0)
        if pre_gcd_ms > 80 and gcd_run_used_s < gcd_run_cap_s and _kite_path_safe(state, kite_h, dists=(0.005,)):
            pre_slice = min(gcd_run_cap_s - gcd_run_used_s, max(0.08, (pre_gcd_ms - 50) / 1000.0))
            state, dt_pre = _run_w_during_gcd(state, pre_slice)
            gcd_run_used_s += dt_pre
            if dt_pre > 0.01 and 'run_cleared_trail' not in rec['steps']:
                rec['steps'].append('run_cleared_trail')

        # Retry Blink across a brief GCD window (e.g. Frost Nova 1.5s GCD collision)
        # so healthy 2-mob fights actually Blink to safety instead of face-tanking.
        b_res = None
        blink_gcd_deadline = clock() + 1.35
        can_try_blink = (
            running()
            and not state.get('dead')
            and bool(state.get('combat'))
            and (abort_fn is None or not abort_fn(state))
            and abs(angle_error(kite_h, state.get('facing', 0.0) % math.tau)) <= 0.26
            and _kite_path_safe(state, kite_h, dists=(0.005, 0.011))
        )
        for _blink_try in range(3 if can_try_blink else 0):
            b_res = try_hotkey_blink(
                state,
                read=read,
                send=send,
                allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                tracker=blink_tracker,
                action_bar=bar,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            state = b_res['after']
            if b_res.get('succeeded') or not running() or state.get('dead') or not state.get('combat'):
                break
            if abort_fn is not None and abort_fn(state):
                break
            b_reason = str(b_res.get('reason') or '')
            b_err = int(state.get('last_error_reason') or 0)
            if (b_err == REASON_NOT_READY or 'not_ready' in b_reason or 'failed' in b_reason or 'cooldown' in b_reason) and clock() < blink_gcd_deadline:
                if hasattr(blink_tracker, 'retry_after_mono'):
                    blink_tracker.retry_after_mono = -1e9
                if _kite_path_safe(state, kite_h, dists=(0.005,)) and gcd_run_used_s < gcd_run_cap_s:
                    rem_gcd_ms = int(state.get('gcd_remaining_ms') or 0)
                    wait_slice = min(
                        gcd_run_cap_s - gcd_run_used_s,
                        max(0.12, min(0.35, (rem_gcd_ms - 40) / 1000.0)) if rem_gcd_ms > 60 else 0.25,
                    )
                    state, dt_retry = _run_w_during_gcd(state, wait_slice)
                    gcd_run_used_s += dt_retry
                else:
                    sleep(0.25)
                    state = read()
                if not running() or state.get('dead') or not state.get('combat'):
                    break
                if abort_fn is not None and abort_fn(state):
                    break
                if abs(angle_error(kite_h, state.get('facing', 0.0) % math.tau)) > 0.26:
                    break
                if not _kite_path_safe(state, kite_h, dists=(0.005, 0.011)):
                    break
                continue
            break
        if gcd_run_used_s > 0.0:
            rec['gcd_run_s'] = round(gcd_run_used_s, 3)
        rec['blink'] = b_res
        if b_res and b_res.get('succeeded'):
            blinked = True
            rec['steps'].append('blink_cleared_trail')
            # Optional bounded post-Blink step (e.g. 0.40-0.60s random) before turning 180 back,
            # keeping distance inside Frostbolt's 36yd range.
            if (post_blink_run_range_s is not None
                    and running() and not state.get('dead') and state.get('combat')
                    and (abort_fn is None or not abort_fn(state))
                    and _kite_path_safe(state, kite_h, dists=(0.005,))):
                pb_lo, pb_hi = post_blink_run_range_s
                pb_s = random.uniform(float(pb_lo), float(pb_hi))
                with lease_type(lambda down: send(VK_W, down), pb_s) as pb_lease:
                    while not pb_lease.expired.wait(0.04):
                        state = read()
                        if not running() or state['dead'] or not state['combat']:
                            break
                        if abort_fn is not None and abort_fn(state):
                            break
                        if not _kite_path_safe(state, kite_h, dists=(0.005,)):
                            break
                rec['steps'].append('post_blink_run')
                state = read()

    # If Blink was on CD or unavailable, extend the safe run slightly while Frost Nova holds the mobs.
    if (not blinked
            and fallback_run_s > kite_run_s + 0.05
            and running() and not state.get('dead') and state.get('combat')
            and (abort_fn is None or not abort_fn(state))
            and _kite_path_safe(state, kite_h, dists=(0.006,))):
        extra_s = max(0.20, fallback_run_s - kite_run_s)
        with lease_type(lambda down: send(VK_W, down), extra_s) as lease:
            while not lease.expired.wait(0.04):
                state = read()
                if not running() or state['dead'] or not state['combat']:
                    break
                if abort_fn is not None and abort_fn(state):
                    break
                if not _kite_path_safe(state, kite_h, dists=(0.006,)):
                    break
        rec['steps'].append('run_extend_no_blink')
        state = read()

    # Brief settle to stationary before turning back and casting.
    settle_end = clock() + 0.30
    while running() and not state.get('dead') and state.get('combat') and state.get('speed', 0) > 0 and clock() < settle_end:
        sleep(0.03)
        state = read()

    if not running() or state.get('dead') or not state.get('combat'):
        return False, 'ended_before_turn_back', state, rec
    if abort_fn is not None and abort_fn(state):
        return False, 'aborted_before_turn_back', state, rec

    # Step 3: Turn back to face the frozen mobs at `combat_pos` so we can nuke from 20+ yd range.
    after_pos = xy(state)
    if world_dist(after_pos, combat_pos, xy_ratio) >= 0.0020:
        face_back = heading_to(after_pos, combat_pos, xy_ratio=xy_ratio) % math.tau
    else:
        face_back = (kite_h + math.pi) % math.tau
    rec['face_back_heading'] = face_back

    confirmed_back, _pulses2 = turn_and_confirm(
        face_back,
        state,
        read=read,
        send=send,
        allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
        deadline=clock() + 2.5,
        clock=clock,
        lease_type=lease_type,
        tolerance=0.14,
    )
    if confirmed_back is None:
        return False, 'turn_to_target_unconfirmed', read(), rec
    state = confirmed_back
    rec['steps'].append('turn_to_target')
    if primary_guid and state.get('target_guid') != primary_guid and not state.get('target_dead'):
        rec['target_switched'] = True
        rec['post_kite_target_guid'] = state.get('target_guid')
    if not require_nova and not blinked:
        return False, 'blink_failed', state, rec
    return True, ('blink_kited' if not require_nova else 'kited'), state, rec


OOR_CLOSE_STEP_SCHEDULE_S = (0.75, 1.45)  # 1st ~5.2 yd, 2nd ~10.1 yd at 7 yd/s
OOR_MAX_CLOSE_STEPS = 2
OOR_IN_RANGE_MARGIN_S = 0.35              # ~2.5 yd extra margin once spell_range == 1
OOR_OBSTACLE_GRACE_S = 0.35               # ignore speed==0 during initial acceleration
OOR_OBSTACLE_STALL_S = 0.25               # consecutive speed==0 after grace -> obstacle abort


def engage_single_target(state, guid, *, read, send, running, multiple,
                         action_bar=None, require_attacker=False,
                         allow_range_combat_opening=False,
                         compact_defense=False,
                         facing_offsets=OPPOSITE_THEN_TRIAD,
                         budget_s=34.0, error_grace_s=0.22,
                         rotation=None, nova_tracker=None,
                         blink_tracker=None,
                         attacker_count=None,
                         cleared_trail=None,
                         in_bounds=None,
                         kite_heading_fn=None,
                         enable_two_mob_kite=False,
                         transit_forward_escape=False,
                         kite_mode=False,
                         combat_config=None,
                         retreat_config=None,
                         wand_finisher_config=None,
                         counterspell_config=None,
                         nav3d=None,
                         session_cooldowns=None,
                         recently_killed_guids=None,
                         clock=time.monotonic, sleep=time.sleep,
                         lease_type=TimedKey):
    """Single-GUID combat loop driven by pluggable `CombatRotation` skill modules.

    Driven by `CombatKiteConfig` (`combat_config`) and `RetreatPolicyConfig` (`retreat_config`)
    with backward-compatible defaults. Supports:
      - 2-mob ADD Frost Nova -> turn to cleared trail -> run + Blink -> turn back & finish primary
        (`enable_two_mob_kite=True`, total attackers <= `max_adds_to_fight`).
      - Immediate retreat on `> max_adds_to_fight` (3+) mob ADD (`multiple_attackers_3plus`).
      - Second-mob kite discipline (`kite_mode=True`): uses Frost Nova (+ Blink) OR Blink-only
        kiting along `cleared_trail` when Mob #2 closes into melee, and commits to finishing Mob #2
        in execute range (`<= second_mob_execute_target_hp_pct`% or `observed_hit + Fire Blast`)
        as long as player HP >= `second_mob_execute_player_min_hp_pct`% and mana suffices.
    """
    bar = action_bar or ActionBarConfig()
    c_cfg = combat_config or CombatKiteConfig()
    r_cfg = retreat_config or RetreatPolicyConfig()
    max_adds = int(c_cfg.max_adds_to_fight)
    retreat_low_hp_pct = int(r_cfg.retreat_low_hp_pct)
    min_cast_mp = int(c_cfg.min_cast_mana)
    rot = rotation or build_combat_rotation(bar)
    if rotation is None and combat_config is not None:
        _fb_rot_mod = rot.get('fire_blast') if hasattr(rot, 'get') else None
        if _fb_rot_mod is not None and hasattr(_fb_rot_mod, 'spec'):
            if bool(c_cfg.fire_blast_weave_enabled):
                _fb_rot_mod.spec.weave_enabled = True
            if not bool(getattr(c_cfg, 'fire_blast_shatter_combo_enabled', True)):
                _fb_rot_mod.spec.shatter_combo_enabled = False
    raw_multiple = multiple
    raw_attacker_count = attacker_count

    def _live_attacker_count(cur_s, g=guid):
        return _resolve_attacker_count(
            cur_s,
            g,
            raw_multiple,
            raw_attacker_count,
            recently_killed_guids=recently_killed_guids,
        )

    def multiple(cur_s, g=guid):
        return _has_multiple_live_attackers(
            cur_s,
            g,
            raw_multiple,
            raw_attacker_count,
            recently_killed_guids=recently_killed_guids,
        )

    before = state
    if (state['target_guid'] != guid or state['dead'] or state['speed']
            or state['spell_range'] not in (0, 1) or state['target_dead']
            or not state['target_attackable']):
        return FightResult('precondition_rejected', guid, 0, before, state, rotation_skills=rot.names())
    if require_attacker and (attacker_binding(state) != guid or multiple(state, guid)):
        return FightResult('attacker_gate_rejected', guid, 0, before, state, rotation_skills=rot.names())

    cooldowns = session_cooldowns if session_cooldowns is not None else {}
    if not state.get('combat') or state.get('dead'):
        cooldowns.pop('dense_mob_combat_kite_used', None)
    for tr in cooldowns.values():
        if hasattr(tr, 'range_retry_after_mono'):
            tr.range_retry_after_mono = -1e9

    cast_timer = cooldowns.get('cast_timer')
    if cast_timer is None:
        cast_timer = CastTimer(getattr(bar, 'spell_timing_profile', 'mage_frost_lv40'), clock=clock)
        cooldowns['cast_timer'] = cast_timer

    ctx = CombatContext(
        guid=guid,
        start_hp=state.get('health', 0),
        deadline=clock() + budget_s,
        last_target_hp=state['target_health'],
        ema_frostbolt_dmg=float(cooldowns.get('ema_frostbolt_dmg') or 0.0),
        cast_timer=cast_timer,
        cooldowns=cooldowns,
    )
    read = _wrap_combat_read(
        read,
        running=running,
        clock=clock,
        sleep=sleep,
        stats=ctx.skill_counts,
    )
    combat_nova_tracker = nova_tracker or NovaTracker(bar.nova_cooldown_s)
    combat_blink_tracker = blink_tracker or BlinkTracker(bar.blink_cooldown_s)
    kite_hp_mark = state.get('health', 0)
    initial_attacker_serial = int(state.get('attacker_serial', 0) or 0)
    initial_player_hp = int(state.get('health', 0) or 0)
    initial_ice_barrier = bool(state.get('ice_barrier'))
    seen_ice_barrier = initial_ice_barrier
    melee_hit_guids = set()

    def _record_fresh_attacker_guid(cur_s):
        ag = cur_s.get('attacker_guid')
        aser = int(cur_s.get('attacker_serial', 0) or 0)
        if (aser > 0
                and ag not in (None, '', ZERO)
                and (cur_s.get('game_ms', 0) - cur_s.get('attacker_at', 0)) % (1 << 32) <= 2200):
            melee_hit_guids.add(ag)

    _record_fresh_attacker_guid(state)
    coc_used_on_melee = False
    mana_shield_used = False
    mana_gem_used = False
    ice_barrier_pre_checked = False
    melee_pushback_sidestep_used = False
    two_mob_burst_active = False
    two_mob_precast_handoffs = 0
    three_add_mode_enabled = bool(
        enable_two_mob_kite
        and c_cfg.enable_two_mob_kite
        and c_cfg.three_add_nova_kill_one_then_retreat
    )
    effective_burst_max_adds = (
        max(max_adds, int(c_cfg.three_add_max_attackers))
        if three_add_mode_enabled
        else max_adds
    )
    three_add_kill_one_active = False
    three_add_kite_attempted = False
    if c_cfg.dense_mob_mode and cooldowns.get('dense_mob_combat_kite_used'):
        ctx.two_mob_kite_used = True
        three_add_kite_attempted = True
    two_mob_close_steps = 0
    oor_total_close_steps = 0
    second_mob_execute_committed = False
    healthy_budget_extended = False
    execute_kite_used = False
    wand_shots_used = 0
    outcome = 'completed'
    defense_result = None

    from .constants import load_live_wand_finisher_config, parse_key_spec
    from .counterspell import (
        CounterspellConfig,
        CounterspellTracker,
        try_counterspell_target,
    )
    from .execute_kite import estimate_level_shield_absorb, resolve_execute_kite_config
    from .wand_finisher import (
        should_use_wand_finisher,
        should_wait_for_projectile_before_wand,
        try_wand_finish,
        wait_for_projectile_landing,
    )

    _wand_cfg = load_live_wand_finisher_config() if wand_finisher_config is None else wand_finisher_config
    _WAND_NO_DAMAGE_SESSION_BACKOFF_S = 600.0
    _WAND_MIN_CHARACTER_LEVEL = 5

    def _is_wand_session_blocked(cur_s):
        raw_lvl = cur_s.get('level') if isinstance(cur_s, dict) else None
        if raw_lvl is not None and not isinstance(raw_lvl, bool):
            try:
                lvl_i = int(raw_lvl)
                if 0 < lvl_i < _WAND_MIN_CHARACTER_LEVEL:
                    return True
            except (TypeError, ValueError):
                pass
        if isinstance(cooldowns, dict):
            until = cooldowns.get('wand_no_damage_until')
            if until is not None:
                try:
                    if clock() < float(until):
                        return True
                except (TypeError, ValueError):
                    pass
        return False
    _cs_cfg = CounterspellConfig() if counterspell_config is None else counterspell_config
    _cs_tracker = cooldowns.get('counterspell')
    if _cs_tracker is None:
        _cs_tracker = CounterspellTracker(cooldown_s=float(getattr(_cs_cfg, 'cooldown_s', 24.0)))
        cooldowns['counterspell'] = _cs_tracker

    def _active_shield_absorb(t):
        lvl = int(t.get('level') or 0)
        if t.get('ice_barrier'):
            return estimate_level_shield_absorb(lvl, kind='ice_barrier')
        if t.get('mana_shield'):
            return estimate_level_shield_absorb(lvl, kind='mana_shield')
        return 0

    def _below_retreat(t):
        return is_below_retreat_health(t, retreat_low_hp_pct)

    def _three_add_hp_safe_to_start(t):
        if _below_retreat(t):
            return False
        mhp = int(t.get('max_health') or 0)
        hp_ok = mhp > 0 and int(t.get('health') or 0) * 100 >= int(c_cfg.three_add_min_hp_pct) * mhp
        mp_floor = max(int(c_cfg.three_add_min_mana), bar.nova_min_mana + 40)
        return bool(hp_ok and int(t.get('power') or 0) >= mp_floor)

    def _three_add_below_abort_hp(t):
        if _below_retreat(t):
            return True
        mhp = int(t.get('max_health') or 0)
        if mhp <= 0:
            return True
        burst_floor_pct = max(retreat_low_hp_pct, min(int(c_cfg.three_add_min_hp_pct), 35))
        if int(t.get('health') or 0) * 100 < burst_floor_pct * mhp:
            t_hp = int(t.get('target_health') or 0)
            t_max = int(t.get('target_max_health') or 0)
            if t_max <= 0 or t_hp * 100 > 20 * t_max:
                return True
        return False

    def _mark_primary_killed_outcome(t):
        if three_add_kill_one_active:
            ctx.skill_counts['three_add_primary_kills'] = ctx.skill_counts.get('three_add_primary_kills', 0) + 1
            return 'three_add_primary_killed' if t.get('combat') else 'target_dead_or_gone'
        ctx.skill_counts['two_mob_primary_kills'] += 1
        return 'two_mob_primary_killed' if t.get('combat') else 'target_dead_or_gone'

    def _second_mob_execute_commit(t):
        if not kite_mode or two_mob_burst_active:
            return False
        if t.get('dead') or t.get('target_guid') != guid or t.get('target_dead'):
            return False
        if multiple(t, guid):
            return False
        max_hp = int(t.get('max_health') or 0)
        eff_hp = int(t.get('health') or 0) + _active_shield_absorb(t)
        if max_hp <= 0 or eff_hp * 100 < c_cfg.second_mob_execute_player_min_hp_pct * max_hp:
            return False
        if int(t.get('power') or 0) < c_cfg.second_mob_execute_min_mana:
            return False
        return is_second_mob_in_execute(
            t,
            c_cfg,
            action_bar=bar,
            observed_hit=ctx.observed_hit,
        )

    def _single_mob_two_bolt_execute(t):
        """Bounded single-mob execute: effective HP (incl. active shield) > target HP and target HP <= 2 Frostbolts."""
        if (t.get('dead') or not t.get('combat')
                or t.get('target_guid') != guid
                or t.get('target_dead')
                or not t.get('target_attackable', True)
                or multiple(t, guid)):
            return False
        if t.get('spell_range') != 1 or int(t.get('power') or 0) < min_cast_mp:
            return False
        t_hp = int(t.get('target_health') or 0)
        if t_hp <= 0:
            return False
        bolt_dmg = max(int(ctx.observed_hit or 0), int(round(ctx.ema_frostbolt_dmg or 0)))
        if bolt_dmg <= 0 or (clock() - ctx.hit_at) >= 6.0:
            return False
        eff_hp = int(t.get('health') or 0) + _active_shield_absorb(t)
        return bool(eff_hp > t_hp and t_hp <= 2 * bolt_dmg)

    def _in_bounded_execute_finish(t):
        if ctx.finish_deadline is None or clock() >= ctx.finish_deadline:
            return False
        if not (two_mob_burst_active or not multiple(t, guid)):
            return False
        return bool(
            may_finish(t, guid, ctx.observed_hit, (clock() - ctx.hit_at) < 6.0)
            or _second_mob_execute_commit(t)
            or _single_mob_two_bolt_execute(t)
        )

    def _effective_below_retreat(t):
        if three_add_kill_one_active:
            return _three_add_below_abort_hp(t)
        if _second_mob_execute_commit(t) or _in_bounded_execute_finish(t):
            return False
        return _below_retreat(t)

    def _xp_gained_now(t):
        return bool(
            t.get('level') != before.get('level')
            or t.get('xp', 0) > before.get('xp', 0)
        )

    def _primary_down(t):
        return bool(
            t.get('target_dead')
            or _xp_gained_now(t)
            or (not t.get('combat') and t.get('target_guid') != guid)
        )

    need_loop_read = True
    while True:
        if need_loop_read:
            state = read()
        need_loop_read = True
        if not running():
            outcome = 'interrupted'
            break
        if state['dead']:
            outcome = 'player_dead'
            break
        if not state['combat'] and (state['target_guid'] != guid or state['target_dead']):
            outcome = 'out_of_combat'
            break
        if two_mob_burst_active and _primary_down(state):
            outcome = _mark_primary_killed_outcome(state)
            break
        if state.get('ice_barrier'):
            seen_ice_barrier = True
        two_mob_defer_kite = False
        defer_kite_max_adds = max_adds
        if multiple(state, guid):
            total_mobs = _live_attacker_count(state, guid)
            _tm_dist = float(state.get('target_distance', 0.0) or 0.0)
            _tm_hp = int(state.get('health', 0) or 0)
            _tm_max_hp = int(state.get('max_health', 0) or 0)
            _tm_hp_drop = max(0, initial_player_hp - _tm_hp)
            _tm_heavy_drop_thresh = max(120, int(_tm_max_hp * 0.08))
            _tm_no_heavy_hp_drop = _tm_hp_drop < _tm_heavy_drop_thresh
            _tm_barrier_intact = (not seen_ice_barrier) or bool(state.get('ice_barrier'))
            _tm_att_ser = int(state.get('attacker_serial', 0) or 0)
            _tm_att_fresh = (
                _tm_att_ser != initial_attacker_serial
                and _tm_att_ser > 0
                and (state.get('game_ms', 0) - state.get('attacker_at', 0)) % (1 << 32) <= 2200
            )
            _record_fresh_attacker_guid(state)
            _tm_shielded = bool(state.get('ice_barrier'))
            _tm_fb_rng = state.get('fire_blast_in_range')
            _tm_primary_far = (
                isinstance(_tm_fb_rng, int)
                and not isinstance(_tm_fb_rng, bool)
                and _tm_fb_rng == 0
            )
            _tm_primary_hit = bool(guid in melee_hit_guids)
            _tm_both_in_melee = bool(len(melee_hit_guids) >= 2)
            # On 2-mob ADD: while Ice Barrier is intact and HP has not dropped heavily,
            # tank any single melee mob and keep nuking primary `guid` without switching
            # until BOTH mobs are actually in melee (`len(melee_hit_guids) >= 2`):
            #   1) Never Frost Nova + Blink while primary is still >20yd (`fire_blast_in_range == 0`),
            #      even if Mob #2 already reached melee and tapped our Ice Barrier (otherwise Blink
            #      opens 45-50yd gap and leaves primary out of 36yd Frostbolt range).
            #   2) When target distance > 10yd (incl. 3.3.5a unknown sentinel 6552.6), hold Nova
            #      until both distinct attackers have swung in melee (or Ice Barrier breaks / heavy
            #      HP drop, which triggers Nova immediately for safety).
            _tm_wait_for_primary = bool(
                _tm_primary_far
                and _tm_no_heavy_hp_drop
                and _tm_barrier_intact
                and not _tm_primary_hit
                and (_tm_shielded or not _tm_att_fresh)
            )
            _tm_still_ranged = (
                (
                    (_tm_dist > 10.0)
                    and _tm_no_heavy_hp_drop
                    and _tm_barrier_intact
                    and (not _tm_both_in_melee if _tm_shielded else not _tm_att_fresh)
                )
                or _tm_wait_for_primary
            )
            # > max_adds_to_fight (default 3+ mobs):
            # - Default (three_add_nova_kill_one_then_retreat=False): NEVER hard-fight -> immediate safe retreat!
            # - When three_add_nova_kill_one_then_retreat=True and total_mobs <= three_add_max_attackers (default 3):
            #   Frost Nova + kite + burst-kill 1 primary under strict HP/mana safety floor, then immediately retreat!
            if total_mobs is not None and total_mobs > max_adds:
                if not three_add_mode_enabled or total_mobs > effective_burst_max_adds:
                    outcome = defense_result = 'multiple_attackers_3plus'
                    break
                three_add_kite_blocked = bool(
                    three_add_kite_attempted
                    or (c_cfg.dense_mob_mode and ctx.two_mob_kite_used)
                )
                if three_add_kill_one_active:
                    if _three_add_below_abort_hp(state):
                        ctx.skill_counts['three_add_abort_low_hp'] = ctx.skill_counts.get('three_add_abort_low_hp', 0) + 1
                        outcome = defense_result = 'three_add_abort_low_hp'
                        break
                    if state.get('power', 0) < min_cast_mp:
                        outcome = defense_result = 'low_mana'
                        break
                elif (two_mob_burst_active
                      and (three_add_kite_blocked
                           or not c_cfg.kite_nova_enabled
                           or not combat_nova_tracker.ready(
                               state, clock(), min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell))):
                    t_hp = int(state.get('target_health') or 0)
                    t_max = int(state.get('target_max_health') or 0)
                    p_hp = int(state.get('health') or 0)
                    p_max = int(state.get('max_health') or 0)
                    hp_50_ok = bool(p_max > 0 and p_hp * 100 >= 50 * p_max)
                    if (total_mobs == 3
                            and hp_50_ok
                            and _three_add_hp_safe_to_start(state)
                            and t_max > 0 and t_hp * 100 <= 65 * t_max):
                        three_add_kill_one_active = True
                    else:
                        outcome = defense_result = 'multiple_attackers_3plus'
                        break
                elif (not three_add_kite_blocked
                      and c_cfg.kite_nova_enabled
                      and _tm_still_ranged
                      and _three_add_hp_safe_to_start(state)):
                    two_mob_defer_kite = True
                    defer_kite_max_adds = effective_burst_max_adds
                elif (not three_add_kite_blocked
                      and c_cfg.kite_nova_enabled
                      and _three_add_hp_safe_to_start(state)
                      and int(state.get('target_class') or 0) in (1, 5)
                      and state.get('target_name_hash') not in _HIGH_THREAT_NAME_HASHES
                      and (int(state.get('level') or 0) <= 0
                           or 0 < int(state.get('target_level') or 0) <= int(state.get('level') or 0) + c_cfg.effective_ambush_level_delta())):
                    three_add_kite_attempted = True
                    ctx.two_mob_kite_used = True
                    if c_cfg.dense_mob_mode:
                        cooldowns['dense_mob_combat_kite_used'] = True
                    ctx.skill_counts['three_add_kite_attempts'] = ctx.skill_counts.get('three_add_kite_attempts', 0) + 1
                    ctx.skill_counts['frost_nova_attempts'] += 1

                    def _abort_three_add(cur_s):
                        if _below_retreat(cur_s):
                            return True
                        cnt_now = _live_attacker_count(cur_s, guid)
                        return cnt_now is not None and cnt_now > effective_burst_max_adds

                    kite_ok, kite_reason, state, kite_rec = _execute_kite_step(
                        state,
                        state.get('facing', 0.0),
                        read=read,
                        send=send,
                        running=running,
                        nova_tracker=combat_nova_tracker,
                        blink_tracker=combat_blink_tracker,
                        cleared_trail=cleared_trail,
                        in_bounds=in_bounds,
                        prefer_heading_fn=kite_heading_fn,
                        transit_forward_escape=transit_forward_escape,
                        action_bar=bar,
                        kite_run_s=c_cfg.kite_run_s,
                        fallback_run_s=c_cfg.kite_fallback_run_s,
                        use_blink=c_cfg.kite_blink_enabled,
                        require_nova=True,
                        primary_guid=guid,
                        randomize_kite_run=True,
                        post_blink_run_range_s=(0.40, 0.60),
                        abort_fn=_abort_three_add,
                        clock=clock,
                        sleep=sleep,
                        lease_type=lease_type,
                    )
                    if (kite_rec.get('nova') or {}).get('succeeded'):
                        ctx.skill_counts['frost_nova_succeeded'] += 1
                    if (kite_rec.get('blink') or {}).get('submitted'):
                        ctx.skill_counts['kite_blink_attempts'] += 1
                    if (kite_rec.get('blink') or {}).get('succeeded'):
                        ctx.skill_counts['kite_blink_succeeded'] += 1
                    ctx.casts.append(dict(
                        spell='three_add_kite',
                        result='succeeded' if kite_ok else kite_reason,
                        steps=list(kite_rec.get('steps') or ()),
                        kite_source=kite_rec.get('kite_source'),
                        kite_heading=kite_rec.get('kite_heading'),
                        face_back_heading=kite_rec.get('face_back_heading'),
                        blink_succeeded=bool((kite_rec.get('blink') or {}).get('succeeded')),
                    ))
                    if state.get('dead'):
                        outcome = 'player_dead'
                        break
                    if _primary_down(state):
                        three_add_kill_one_active = True
                        outcome = _mark_primary_killed_outcome(state)
                        break
                    cnt_post = _live_attacker_count(state, guid)
                    if cnt_post is not None and cnt_post > effective_burst_max_adds:
                        outcome = defense_result = 'multiple_attackers_3plus'
                        break
                    if kite_ok and not _three_add_below_abort_hp(state):
                        ctx.skill_counts['three_add_kite_succeeded'] = ctx.skill_counts.get('three_add_kite_succeeded', 0) + 1
                        two_mob_burst_active = True
                        three_add_kill_one_active = True
                        ctx.deadline = max(ctx.deadline, clock() + c_cfg.two_mob_burst_extend_s)
                        continue
                    if _three_add_below_abort_hp(state):
                        ctx.skill_counts['three_add_abort_low_hp'] = ctx.skill_counts.get('three_add_abort_low_hp', 0) + 1
                        outcome = defense_result = 'three_add_abort_low_hp'
                        break
                    outcome = defense_result = 'multiple_attackers_3plus'
                    break
                else:
                    outcome = defense_result = 'multiple_attackers_3plus'
                    break
            # Already in Step 3 (post-Nova/Blink burst on frozen primary while total <= max_adds):
            # keep nuking primary to death unless another mob arrives, HP < retreat_low_hp_pct, or OOM!
            elif two_mob_burst_active and total_mobs is not None and total_mobs <= max_adds:
                pass
            elif (enable_two_mob_kite
                  and c_cfg.enable_two_mob_kite
                  and c_cfg.three_add_continue_if_healthy
                  and ctx.two_mob_kite_used
                  and total_mobs is not None
                  and 2 <= total_mobs <= max_adds
                  and not _below_retreat(state)
                  and state.get('power', 0) >= min_cast_mp
                  and int(state.get('target_class') or 0) in (1, 5)
                  and state.get('target_name_hash') not in _HIGH_THREAT_NAME_HASHES
                  and (int(state.get('level') or 0) <= 0
                       or 0 < int(state.get('target_level') or 0) <= int(state.get('level') or 0) + c_cfg.effective_ambush_level_delta())):
                # Option B post-kill continuation: kite/blink cap already spent (`dense_mob_combat_kite_used`),
                # stand-burst the remaining <=2 adds in place without casting a duplicate kite Blink.
                two_mob_burst_active = True
            elif (enable_two_mob_kite
                  and c_cfg.enable_two_mob_kite
                  and c_cfg.kite_nova_enabled
                  and total_mobs is not None
                  and 2 <= total_mobs <= max_adds
                  and not ctx.two_mob_kite_used
                  and _tm_still_ranged):
                # Do NOT waste Frost Nova at 25-30yd before any mob closes into melee or lands a hit.
                two_mob_defer_kite = True
                defer_kite_max_adds = max_adds
            elif (enable_two_mob_kite
                  and c_cfg.enable_two_mob_kite
                  and c_cfg.kite_nova_enabled
                  and total_mobs is not None
                  and 2 <= total_mobs <= max_adds
                  and not ctx.two_mob_kite_used
                  and not _below_retreat(state)
                  and state.get('power', 0) >= bar.nova_min_mana + 40
                  and int(state.get('target_class') or 0) in (1, 5)
                  and state.get('target_name_hash') not in _HIGH_THREAT_NAME_HASHES
                  and (int(state.get('level') or 0) <= 0
                       or 0 < int(state.get('target_level') or 0) <= int(state.get('level') or 0) + c_cfg.effective_ambush_level_delta())):
                ctx.two_mob_kite_used = True
                if c_cfg.dense_mob_mode:
                    three_add_kite_attempted = True
                    cooldowns['dense_mob_combat_kite_used'] = True
                ctx.skill_counts['two_mob_kite_attempts'] += 1
                ctx.skill_counts['frost_nova_attempts'] += 1

                def _abort_two_mob(cur_s):
                    if _below_retreat(cur_s):
                        return True
                    cnt_now = _live_attacker_count(cur_s, guid)
                    if cnt_now is None or cnt_now <= max_adds:
                        return False
                    if (three_add_mode_enabled
                            and cnt_now <= effective_burst_max_adds
                            and not _three_add_below_abort_hp(cur_s)
                            and _three_add_hp_safe_to_start(cur_s)):
                        return False
                    return True

                kite_ok, kite_reason, state, kite_rec = _execute_kite_step(
                    state,
                    state.get('facing', 0.0),
                    read=read,
                    send=send,
                    running=running,
                    nova_tracker=combat_nova_tracker,
                    blink_tracker=combat_blink_tracker,
                    cleared_trail=cleared_trail,
                    in_bounds=in_bounds,
                    prefer_heading_fn=kite_heading_fn,
                        transit_forward_escape=transit_forward_escape,
                    action_bar=bar,
                    kite_run_s=c_cfg.kite_run_s,
                    fallback_run_s=c_cfg.kite_fallback_run_s,
                    use_blink=c_cfg.kite_blink_enabled,
                    require_nova=True,
                    primary_guid=guid,
                    randomize_kite_run=True,
                    post_blink_run_range_s=(0.40, 0.60),
                    abort_fn=_abort_two_mob,
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                if (kite_rec.get('nova') or {}).get('succeeded'):
                    ctx.skill_counts['frost_nova_succeeded'] += 1
                if (kite_rec.get('blink') or {}).get('submitted'):
                    ctx.skill_counts['kite_blink_attempts'] += 1
                if (kite_rec.get('blink') or {}).get('succeeded'):
                    ctx.skill_counts['kite_blink_succeeded'] += 1
                ctx.casts.append(dict(
                    spell='two_mob_kite',
                    result='succeeded' if kite_ok else kite_reason,
                    steps=list(kite_rec.get('steps') or ()),
                    kite_source=kite_rec.get('kite_source'),
                    kite_heading=kite_rec.get('kite_heading'),
                    face_back_heading=kite_rec.get('face_back_heading'),
                    blink_succeeded=bool((kite_rec.get('blink') or {}).get('succeeded')),
                ))
                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                if _primary_down(state):
                    outcome = _mark_primary_killed_outcome(state)
                    break
                cnt_post = _live_attacker_count(state, guid)
                if cnt_post is not None and cnt_post > max_adds:
                    if three_add_mode_enabled and cnt_post <= effective_burst_max_adds and kite_ok and _three_add_hp_safe_to_start(state):
                        ctx.skill_counts['three_add_kite_succeeded'] = ctx.skill_counts.get('three_add_kite_succeeded', 0) + 1
                        two_mob_burst_active = True
                        three_add_kill_one_active = True
                        three_add_kite_attempted = True
                        ctx.deadline = max(ctx.deadline, clock() + c_cfg.two_mob_burst_extend_s)
                        continue
                    outcome = defense_result = 'multiple_attackers_3plus'
                    break
                if kite_ok:
                    ctx.skill_counts['two_mob_kite_succeeded'] += 1
                    two_mob_burst_active = True
                    # Extend deadline slightly so we have time to finish the frozen primary cleanly.
                    ctx.deadline = max(ctx.deadline, clock() + c_cfg.two_mob_burst_extend_s)
                    continue
                # If Nova was on CD / failed while player is still very healthy against <=max_adds
                # ordinary ambush-eligible mobs, stand-burst primary in place (Ice Barrier / Frostbolt /
                # Fire Blast) instead of fleeing at high HP; 30% HP floor & 3+ add abort remain strict.
                _sb_total_post = cnt_post if cnt_post is not None else total_mobs
                _sb_max_hp = int(state.get('max_health') or 0)
                _sb_hp = int(state.get('health') or 0)
                _sb_min_hp_pct = max(60, int(c_cfg.second_mob_engage_min_hp_pct))
                _sb_mp = int(state.get('power') or 0)
                _sb_min_mp = max(min_cast_mp, int(c_cfg.second_mob_engage_min_mana))
                _sb_eff_max_mp = max(
                    int(state.get('max_power') or 0),
                    int(cooldowns.get('observed_max_power') or 0),
                )
                _sb_mp_pct_ok = (
                    c_cfg.second_mob_engage_min_mana_pct <= 0
                    or _sb_eff_max_mp <= 0
                    or _sb_mp * 100 >= int(c_cfg.second_mob_engage_min_mana_pct) * _sb_eff_max_mp
                )
                if (kite_reason in ('nova_not_ready', 'nova_failed')
                        and state.get('combat')
                        and not state.get('dead')
                        and not _below_retreat(state)
                        and _sb_total_post is not None
                        and 2 <= _sb_total_post <= max_adds
                        and int(state.get('target_class') or 0) in (1, 5)
                        and state.get('target_name_hash') not in _HIGH_THREAT_NAME_HASHES
                        and (int(state.get('level') or 0) <= 0
                             or 0 < int(state.get('target_level') or 0) <= int(state.get('level') or 0) + c_cfg.effective_ambush_level_delta())
                        and _sb_max_hp > 0
                        and _sb_hp * 100 >= _sb_min_hp_pct * _sb_max_hp
                        and _sb_mp >= _sb_min_mp
                        and _sb_mp_pct_ok):
                    two_mob_burst_active = True
                    ctx.skill_counts['two_mob_stand_burst_fallbacks'] = (
                        ctx.skill_counts.get('two_mob_stand_burst_fallbacks', 0) + 1
                    )
                    ctx.deadline = max(ctx.deadline, clock() + c_cfg.two_mob_burst_extend_s)
                    continue
                # If Nova was on CD / failed, still check 1-shot harvest before retreating.
                harvest_delta = c_cfg.effective_ambush_level_delta() if combat_config is not None else 1
                if _can_multi_attacker_harvest(state, guid, ctx, bar, max_level_delta=harvest_delta):
                    pass
                else:
                    outcome = defense_result = 'multiple_attackers'
                    break
            elif _can_multi_attacker_harvest(
                state,
                guid,
                ctx,
                bar,
                max_level_delta=(c_cfg.effective_ambush_level_delta() if combat_config is not None else 1),
            ):
                pass
            else:
                outcome = defense_result = 'multiple_attackers'
                break

        if not two_mob_burst_active and not two_mob_defer_kite and multiple(state, guid):
            harvest_delta = c_cfg.effective_ambush_level_delta() if combat_config is not None else 1
            if _can_multi_attacker_harvest(state, guid, ctx, bar, max_level_delta=harvest_delta):
                ctx.multi_harvest_used = True
                ctx.skill_counts['multi_harvest_attempts'] += 1

                def _harvest_xp_gained(t):
                    return bool(
                        t.get('level') != before.get('level')
                        or t.get('xp', 0) > before.get('xp', 0)
                    )

                def _harvest_target_down(t):
                    return bool(
                        t.get('target_dead')
                        or t.get('target_guid') != guid
                        or _harvest_xp_gained(t)
                    )

                def _harvest_safe_hp(t):
                    mhp = int(t.get('max_health') or 0)
                    return (
                        running()
                        and not t['dead']
                        and not below_retreat_health(t)
                        and mhp > 0
                        and int(t.get('health') or 0) * 100 >= mhp * 65
                    )

                def _can_harvest_cast(t):
                    return (
                        _harvest_safe_hp(t)
                        and not t['speed']
                        and not t['casting']
                        and not t['chat_open']
                        and not t['game_menu']
                        and t['target_guid'] == guid
                        and not t['target_dead']
                        and t['target_attackable']
                        and t['spell_range'] == 1
                        and t['power'] >= 25
                    )

                # If a finishing cast is already in flight, wait briefly for it to land while HP >= 70%.
                if state.get('casting'):
                    cast_wait_end = min(ctx.deadline, clock() + 2.0)
                    while clock() < cast_wait_end and _harvest_safe_hp(state) and state.get('casting') and not _harvest_target_down(state):
                        sleep(0.04)
                        state = read()

                harvested = False
                if not state.get('dead') and not _harvest_target_down(state):
                    fb_spec = next(
                        (m.spec for m in getattr(rot, 'modules', ()) if getattr(m, 'spec', None) and m.spec.name == 'fire_blast'),
                        None,
                    )
                    fb_tr = ctx.tracker_for('fire_blast', bar.fire_blast_cooldown_s)
                    fb_dist = state.get('target_distance', 0) or 0
                    fb_in_range = not (0 < fb_dist < 1000.0 and fb_dist > 20.0)
                    if (bar.fire_blast_key is not None
                            and fb_in_range
                            and _can_harvest_cast(state)
                            and state.get('power', 0) >= bar.fire_blast_min_mana
                            and fb_tr.ready(state, clock(), min_mana=bar.fire_blast_min_mana, spell_id=bar.fire_blast_spell, require_known=False)):
                        fb_res, fb_state = try_hotkey_fire_blast(
                            state,
                            guid,
                            read=read,
                            send=send,
                            can_cast=_can_harvest_cast,
                            action_bar=bar,
                            clock=clock,
                            sleep=sleep,
                            lease_type=lease_type,
                        )
                        state = fb_state
                        ctx.skill_counts['fire_blast_attempts'] += 1
                        ctx.casts.append(dict(
                            spell='fire_blast',
                            mode='multi_harvest',
                            result=fb_res,
                            event_spell=fb_state.get('event_spell', 0),
                            event_kind=fb_state.get('event_kind', 0),
                        ))
                        if fb_res == 'succeeded':
                            fb_tr.record_success(clock())
                            ctx.skill_counts['fire_blast_succeeded'] += 1
                            ctx.skill_counts['fire_blast_executes'] += 1
                            harvested = True
                            wait_end = clock() + 0.35
                            while clock() < wait_end and _harvest_safe_hp(state) and not _harvest_target_down(state):
                                sleep(0.04)
                                state = read()
                        elif fb_res == 'out_of_range':
                            ctx.skill_counts['fire_blast_out_of_range'] += 1
                            fb_tr.record_range_backoff(clock(), fb_spec.range_retry_s if fb_spec else 4.5)
                        elif fb_res == 'target_gone':
                            ctx.skill_counts['fire_blast_target_gone'] += 1
                            harvested = True

                    # Priority 2: Single bounded finishing bolt if Fire Blast did not land.
                    if not harvested and not state.get('dead') and not _harvest_target_down(state) and _can_harvest_cast(state):
                        p_key = bar.frostbolt_key if bar.prefer_frostbolt else bar.fireball_key
                        p_spell = bar.frostbolt_spell if bar.prefer_frostbolt else bar.fireball_spell
                        p_name = 'frostbolt' if bar.prefer_frostbolt else 'fireball'
                        cast_res, cast_st = cast_spell_guarded(
                            p_key,
                            p_spell,
                            guid,
                            read=read,
                            send=send,
                            can_cast=_can_harvest_cast,
                            deadline=min(ctx.deadline, clock() + 3.0),
                            error_grace_s=error_grace_s,
                            clock=clock,
                            sleep=sleep,
                            lease_type=lease_type,
                        )
                        state = cast_st
                        ctx.casts.append(dict(spell=p_name, mode='multi_harvest', result=cast_res, state=cast_st))
                        if cast_res == 'started':
                            ctx.skill_counts[f'{p_name}_started'] = ctx.skill_counts.get(f'{p_name}_started', 0) + 1
                            cast_end = min(ctx.deadline, clock() + 2.8)
                            while clock() < cast_end and _harvest_safe_hp(state) and state.get('casting') and not _harvest_target_down(state):
                                sleep(0.04)
                                state = read()
                            impact_end = min(ctx.deadline, clock() + 0.65)
                            while clock() < impact_end and _harvest_safe_hp(state) and not _harvest_target_down(state):
                                sleep(0.04)
                                state = read()

                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                if _harvest_target_down(state):
                    if not _harvest_xp_gained(state) and _harvest_safe_hp(state):
                        xp_end = clock() + 0.20
                        while clock() < xp_end and _harvest_safe_hp(state) and not _harvest_xp_gained(state):
                            sleep(0.04)
                            state = read()
                    ctx.skill_counts['multi_harvest_kills'] += 1
                    outcome = 'multi_harvest_kill'
                    break
            outcome = defense_result = 'multiple_attackers'
            break
        if require_attacker and not (two_mob_burst_active or two_mob_defer_kite) and (not state['combat'] or attacker_binding(state) != guid):
            outcome = 'attacker_cleared_or_changed'
            break
        def _step_forward_close_in(cur_s, *, step_s=0.75, margin_s=OOR_IN_RANGE_MARGIN_S, force_full_step=False, require_combat=False):
            """Walk forward up to `step_s` (tier 1: 0.75s ~5.2 yd; tier 2: 1.45s ~10.1 yd).

            If `spell_range == 1` is reached mid-step (when `force_full_step=False`), keeps
            advancing an extra `margin_s` (0.35s ~2.5 yd buffer) so we do not stop on the
            35.9 yd edge and immediately re-trigger `Out of range`. Always aborts immediately
            on danger/death/multi-add/target loss/`td <= 22`, `in_bounds` exit, or obstacle
            stall (`speed == 0` continuously for 0.25s after 0.35s startup grace), then waits
            briefly for `speed == 0` settle. Returns `(cur_s, abort_reason)`.
            """
            if in_bounds is not None and not in_bounds(cur_s):
                return cur_s, 'out_of_bounds'
            step_start = clock()
            in_range_since = None
            zero_speed_since = None
            abort_reason = None
            with lease_type(lambda down: send(VK_W, down), step_s) as step_lease:
                while not step_lease.expired.wait(0.04):
                    cur_s = read()
                    now_t = clock()
                    if (cur_s['dead'] or not running()
                            or (require_combat and not cur_s['combat'])
                            or _primary_down(cur_s)
                            or not cur_s['target_attackable']
                            or _effective_below_retreat(cur_s)
                            or (not two_mob_burst_active and multiple(cur_s, guid))
                            or (not two_mob_burst_active and cur_s['combat'] and attacker_binding(cur_s) not in (guid, None))):
                        abort_reason = 'safety'
                        break
                    if in_bounds is not None and not in_bounds(cur_s):
                        abort_reason = 'out_of_bounds'
                        break
                    td = float(cur_s.get('target_distance') or 0.0)
                    if td > 0.0 and td <= 22.0:
                        abort_reason = 'close_distance'
                        break
                    if (now_t - step_start) >= OOR_OBSTACLE_GRACE_S - 1e-9:
                        spd = float(cur_s.get('speed') or 0.0)
                        if spd <= 0.0:
                            if zero_speed_since is None:
                                zero_speed_since = now_t
                            elif (now_t - zero_speed_since) >= OOR_OBSTACLE_STALL_S - 1e-9:
                                abort_reason = 'obstacle_stall'
                                break
                        else:
                            zero_speed_since = None
                    else:
                        zero_speed_since = None
                    if not force_full_step and cur_s['spell_range'] == 1:
                        if in_range_since is None:
                            in_range_since = now_t
                        elif (now_t - in_range_since) >= margin_s - 1e-9:
                            abort_reason = 'in_range_margin'
                            break
                    else:
                        in_range_since = None
            cur_s = read()
            settle_end = min(ctx.deadline, clock() + 0.35)
            while running() and clock() < settle_end and cur_s.get('speed') and not cur_s['dead']:
                sleep(0.03)
                cur_s = read()
            return cur_s, abort_reason

        if state['spell_range'] != 1:
            _kite_single_rem = bool(
                kite_mode
                and not two_mob_burst_active
                and not multiple(state, guid)
                and (in_bounds is None or in_bounds(state))
            )
            _max_kite_close = 4 if _kite_single_rem else 2
            if (two_mob_burst_active or kite_mode) and two_mob_close_steps < _max_kite_close and not _effective_below_retreat(state):
                # Blink or low-HP mob flee may open >36yd; take bounded ~4.5yd steps toward the
                # target (up to 4 when only 1 mob remains & inside bounds, 2 during 2-mob burst),
                # stopping the instant spell_range==1, out_of_bounds, add, or low HP.
                two_mob_close_steps += 1
                ctx.skill_counts['out_of_range_close_steps'] += 1
                state, _step_ab = _step_forward_close_in(
                    state, step_s=0.65, margin_s=OOR_IN_RANGE_MARGIN_S, force_full_step=False, require_combat=True,
                )
                if _step_ab in ('out_of_bounds', 'obstacle_stall'):
                    two_mob_close_steps = _max_kite_close
                if state['spell_range'] == 1 or _primary_down(state) or (state['combat'] and two_mob_close_steps < _max_kite_close and _kite_single_rem):
                    continue
            can_close_single = (
                not two_mob_burst_active
                and not kite_mode
                and state['target_guid'] == guid
                and not state['target_dead']
                and state['target_attackable']
                and not _effective_below_retreat(state)
                and not multiple(state, guid)
                and (in_bounds is None or in_bounds(state))
                and oor_total_close_steps < OOR_MAX_CLOSE_STEPS
            )
            if can_close_single:
                wait_start = clock()
                close_deadline = min(ctx.deadline, wait_start + 5.5)
                saw_combat = bool(state['combat'])
                close_steps = 0
                # If already in combat (mob charging in), give 0.30s for it to enter range;
                # otherwise step forward immediately (tier 1: 5.2 yd, tier 2: 10.1 yd).
                next_close_step = wait_start + (0.30 if saw_combat else 0.0)
                while running() and clock() < close_deadline:
                    if (close_steps < OOR_MAX_CLOSE_STEPS
                            and oor_total_close_steps < OOR_MAX_CLOSE_STEPS
                            and not two_mob_burst_active and not kite_mode
                            and clock() + 0.50 <= close_deadline
                            and clock() >= next_close_step
                            and not state['speed']
                            and not state['casting']
                            and state['spell_range'] != 1
                            and state['target_guid'] == guid
                            and not state['target_dead']
                            and state['target_attackable']
                            and not _effective_below_retreat(state)
                            and (in_bounds is None or in_bounds(state))
                            and (two_mob_burst_active or not multiple(state, guid))):
                        step_dur = OOR_CLOSE_STEP_SCHEDULE_S[
                            min(oor_total_close_steps, len(OOR_CLOSE_STEP_SCHEDULE_S) - 1)
                        ]
                        close_steps += 1
                        oor_total_close_steps += 1
                        ctx.skill_counts['out_of_range_close_steps'] += 1
                        state, step_abort = _step_forward_close_in(
                            state, step_s=step_dur, margin_s=OOR_IN_RANGE_MARGIN_S, force_full_step=False,
                        )
                        next_close_step = clock() + 0.25
                        if state['combat']:
                            saw_combat = True
                        if step_abort in ('out_of_bounds', 'obstacle_stall'):
                            oor_total_close_steps = OOR_MAX_CLOSE_STEPS
                            break
                        if (state['dead'] or not running()
                                or (saw_combat and not state['combat'])
                                or (not two_mob_burst_active and multiple(state, guid))
                                or _primary_down(state)
                                or not state['target_attackable']
                                or _effective_below_retreat(state)
                                or (not two_mob_burst_active and state['combat'] and attacker_binding(state) not in (guid, None))
                                or state['spell_range'] == 1):
                            break
                        continue
                    if close_steps >= OOR_MAX_CLOSE_STEPS or oor_total_close_steps >= OOR_MAX_CLOSE_STEPS:
                        break
                    sleep(0.06)
                    state = read()
                    if state['combat']:
                        saw_combat = True
                    if (state['dead'] or not running()
                            or (saw_combat and not state['combat'])
                            or (not two_mob_burst_active and multiple(state, guid))
                            or _primary_down(state)
                            or not state['target_attackable']
                            or _effective_below_retreat(state)
                            or (not two_mob_burst_active and state['combat'] and attacker_binding(state) not in (guid, None))
                            or state['spell_range'] == 1):
                        break
                if state['spell_range'] == 1:
                    ctx.skill_counts['out_of_range_recoveries'] += 1
                    continue
                if _effective_below_retreat(state):
                    outcome = defense_result = 'low_health_or_budget'
                    break
                if (state['dead'] or not running()
                        or _primary_down(state)
                        or (saw_combat and not state['combat'])
                        or (not two_mob_burst_active and multiple(state, guid))):
                    continue
            # Healthy single-mob in-combat OOR wait: whether frozen after Frost Nova + Blink
            # (`dense_mob_mode`/`kite_mode`, up to 12s) or a melee mob closing in from 31-38 yd
            # (`disable_chase=True`, up to 4.5s), wait in place (breaking instantly on spell_range==1,
            # out_of_combat, add, or low HP) instead of aborting `out_of_range` and Blink-retreating
            # at 70-95% HP!
            if (state['combat']
                    and not state['dead']
                    and running()
                    and not _effective_below_retreat(state)
                    and (two_mob_burst_active or not multiple(state, guid))
                    and state['target_guid'] == guid
                    and not state['target_dead']
                    and state.get('target_attackable', True)):
                oor_wait_s = 12.0 if (c_cfg.dense_mob_mode or kite_mode) else 4.5
                oor_wait_until = min(ctx.finish_deadline or ctx.deadline, clock() + oor_wait_s)
                oor_last_thp = int(state.get('target_health') or 0)
                while running() and clock() < oor_wait_until:
                    sleep(0.10)
                    state = read()
                    if state['combat']:
                        saw_combat = True
                    cur_thp = int(state.get('target_health') or 0)
                    # If our pet (Water Elemental) is actively damaging/finishing the OOR mob,
                    # allow up to +4s extension (capped by ctx.deadline) instead of fleeing!
                    if 0 < cur_thp < oor_last_thp:
                        oor_last_thp = cur_thp
                        oor_wait_until = min(ctx.finish_deadline or ctx.deadline, max(oor_wait_until, clock() + 4.0))
                    if (state['dead'] or not running()
                            or not state['combat']
                            or _primary_down(state)
                            or _effective_below_retreat(state)
                            or (not two_mob_burst_active and multiple(state, guid))
                            or state['spell_range'] == 1):
                        break
                if state['spell_range'] == 1:
                    ctx.skill_counts['out_of_range_recoveries'] += 1
                    continue
                if not state['combat'] and not state['dead']:
                    outcome = 'out_of_combat'
                    break
                if _effective_below_retreat(state):
                    outcome = defense_result = 'low_health_or_budget'
                    break
                if (state['dead'] or not running()
                        or _primary_down(state)
                        or (not two_mob_burst_active and multiple(state, guid))):
                    continue
            outcome = defense_result = 'out_of_range'
            break
        _healthy_two_mob_fight = bool(
            enable_two_mob_kite
            and not _effective_below_retreat(state)
            and (_live_attacker_count(state, guid) or 0) <= max_adds
        )
        if (not two_mob_burst_active
                and not _healthy_two_mob_fight
                and state['combat']
                and attacker_binding(state) not in (guid, None)):
            outcome = defense_result = 'attacker_changed'
            break
        if state['target_guid'] != guid or state['target_dead']:
            if (two_mob_burst_active or two_mob_defer_kite) and _primary_down(state):
                outcome = _mark_primary_killed_outcome(state)
                break
            if (state['combat']
                    and not state['target_dead']
                    and state.get('target_guid', ZERO) != ZERO
                    and state.get('target_attackable')
                    and (two_mob_burst_active or _healthy_two_mob_fight)):
                # Target switched to another living attackable mob (e.g. Mob B while Mob A is still alive):
                # re-bind `guid` instead of falsely declaring Mob A dead or retreating!
                guid = state['target_guid']
                ctx.guid = guid
                ctx.last_target_hp = int(state.get('target_health') or 0)
                continue
            if state['combat']:
                sleep(0.20)
                state = read()
                if state['combat']:
                    outcome = defense_result = 'target_lost_in_combat'
            else:
                outcome = 'target_dead_or_gone'
            break

        if 0 < state['target_health'] < ctx.last_target_hp:
            ctx.record_damage_sample(ctx.last_target_hp - state['target_health'])
            cooldowns['ema_frostbolt_dmg'] = ctx.ema_frostbolt_dmg
            ctx.last_target_hp = state['target_health']
            ctx.hit_at = clock()

        # On-demand Ice Barrier (HR-009):
        #   - Pre-pull (OOC): only on high-mana opener (>= 80% MP) or low HP (< 80% HP),
        #     avoiding wasteful 30s re-buffs at mid-mana between pulls.
        #   - In-combat: trigger immediately on 2+ mob ADD, low HP (< 80%), or melee hit /
        #     pushback (while target > 25% HP) for zero-death safety & pushback immunity.
        _eff_max_mp = max(
            int(state.get('max_power') or 0),
            int(cooldowns.get('observed_max_power') or 0),
        )
        _ib_mode = None
        if not state.get('combat') and not ice_barrier_pre_checked:
            ice_barrier_pre_checked = True
            if should_cast_ice_barrier(
                state,
                max_power=_eff_max_mp,
                in_combat=False,
                action_bar=bar,
                min_cast_mana=min_cast_mp,
            ):
                _ib_mode = 'pre_pull'
        elif state.get('combat') and not state.get('ice_barrier') and not state.get('casting'):
            _ib_multi_add = bool(two_mob_burst_active or multiple(state, guid))
            _ib_t_hp = int(state.get('target_health') or 0)
            _ib_t_max = int(state.get('target_max_health') or 0)
            _ib_target_not_dying = (_ib_t_max <= 0) or (_ib_t_hp * 100 > 25 * _ib_t_max)
            _ib_melee_hit = bool(
                _ib_target_not_dying
                and (
                    (int(state.get('health', 0) or 0) < initial_player_hp
                     and state.get('attacker_guid') == guid
                     and int(state.get('attacker_serial', 0) or 0) != initial_attacker_serial)
                    or (ctx.cast_timer is not None and ctx.cast_timer.pushback_ms_this_cast > 0)
                )
            )
            if should_cast_ice_barrier(
                state,
                max_power=_eff_max_mp,
                in_combat=True,
                melee_hit=_ib_melee_hit,
                multi_add=_ib_multi_add,
                action_bar=bar,
                min_cast_mana=min_cast_mp,
            ):
                _ib_mode = 'in_combat'
        if _ib_mode is not None:
            ib_tr = ctx.tracker_for('ice_barrier', bar.ice_barrier_cooldown_s)
            ib_res = ensure_ice_barrier(
                state,
                read=read,
                send=send,
                allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                action_bar=bar,
                tracker=ib_tr,
                allow_in_combat=(_ib_mode == 'in_combat'),
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            state = ib_res.get('after', state)
            if ib_res.get('submitted'):
                ctx.skill_counts['ice_barrier_attempts'] = ctx.skill_counts.get('ice_barrier_attempts', 0) + 1
                ctx.casts.append(dict(spell='ice_barrier', mode=_ib_mode, result='succeeded' if ib_res.get('succeeded') else ib_res.get('reason'), state=state))
                if ib_res.get('succeeded'):
                    ctx.skill_counts['ice_barrier_succeeded'] = ctx.skill_counts.get('ice_barrier_succeeded', 0) + 1
                    ib_gcd_until = clock() + 1.50
                    saw_ib_gcd = int(state.get('gcd_remaining_ms') or 0) > 0
                    while clock() < ib_gcd_until:
                        t_ib = read()
                        state = t_ib
                        if t_ib['dead'] or not running() or t_ib['target_guid'] != guid or t_ib['target_dead']:
                            break
                        grem = int(t_ib.get('gcd_remaining_ms') or 0)
                        if grem > 0:
                            saw_ib_gcd = True
                        if saw_ib_gcd and grem <= (ctx.cast_timer.lead_ms if ctx.cast_timer else 25.0):
                            break
                        sleep(0.02 if (ib_gcd_until - clock()) <= 0.20 else 0.03)
                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                need_loop_read = False
                continue

        # Emergency Mana Shield when HP drops strictly below `mana_shield_hp_pct` (default 20%)
        # and mana is sufficient to absorb lethal damage before retreating or finishing.
        if (bar.mana_shield_key is not None
                and not mana_shield_used
                and not state.get('casting')
                and state.get('max_health', 0) > 0
                and state['health'] * 100 < bar.mana_shield_hp_pct * state['max_health']
                and state.get('power', 0) >= bar.mana_shield_min_mana):
            mana_shield_used = True
            ctx.skill_counts['mana_shield_attempts'] = ctx.skill_counts.get('mana_shield_attempts', 0) + 1
            with lease_type(lambda down: send(bar.mana_shield_key, down), 0.06):
                pass
            sleep(0.08)
            state = read()
            ctx.casts.append(dict(spell='mana_shield', result='tapped', state=state))
            if state.get('dead'):
                outcome = 'player_dead'
                break

        # 0-GCD Mana Gem (HR-009 emergency-only default: keep 1 backup gem, ONLY pop on
        # 2+ mob ADD low mana `<28%` / `<650 MP` or true combat OOM `<18%` / cant-cast;
        # NEVER consume during routine healthy single-mob pulls).
        if not mana_gem_used:
            _is_multi_add_gem = bool(kite_mode or two_mob_burst_active or multiple(state, guid))
            gem_res = try_emergency_mana_gem(
                state,
                max_power=_eff_max_mp,
                is_multi_add=_is_multi_add_gem,
                min_cast_mana=min_cast_mp,
                action_bar=bar,
                cooldowns=cooldowns,
                read=read,
                send=send,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            if gem_res.get('submitted'):
                mana_gem_used = True
                state = gem_res.get('after', state)
                ctx.skill_counts['mana_gem_attempts'] = ctx.skill_counts.get('mana_gem_attempts', 0) + 1
                if gem_res.get('succeeded'):
                    ctx.skill_counts['mana_gem_succeeded'] = ctx.skill_counts.get('mana_gem_succeeded', 0) + 1
                ctx.casts.append(dict(
                    spell='mana_gem',
                    mode=gem_res.get('reason'),
                    result='succeeded' if gem_res.get('succeeded') else 'unconfirmed',
                    mp_delta=gem_res.get('mp_delta', 0),
                    state=state,
                ))
                if state.get('dead'):
                    outcome = 'player_dead'
                    break

        # Extreme-emergency Ice Block (45438, Shift+4): opt-in OFF by default (`ice_block_enabled=False`).
        # Only triggers if enabled, HP < 15%, neither Ice Barrier nor Mana Shield is active/available,
        # and immediate disengage (Nova/Blink) is not ready; includes bounded anti-statue early cancel.
        if getattr(bar, 'ice_block_enabled', False) and getattr(bar, 'ice_block_key', None) is not None:
            _ib_ready_for_blk = bool(
                bar.ice_barrier_key is not None
                and not state.get('ice_barrier')
                and state.get('power', 0) >= int(getattr(bar, 'ice_barrier_min_mana', 305) or 305)
                and (
                    cooldowns.get('ice_barrier') is None
                    or cooldowns['ice_barrier'].ready(
                        state, clock(), min_mana=int(getattr(bar, 'ice_barrier_min_mana', 305) or 305),
                        spell_id=bar.ice_barrier_spell, require_known=True,
                    )
                )
            )
            _ms_ready_for_blk = bool(
                bar.mana_shield_key is not None
                and not state.get('mana_shield')
                and state.get('power', 0) >= int(getattr(bar, 'mana_shield_min_mana', 80) or 80)
            )
            _can_disengage_blk = bool(
                combat_blink_tracker.ready(
                    state, clock(), min_mana=bar.blink_min_mana,
                    spell_id=bar.blink_spell, require_known=False, min_level=bar.blink_min_level,
                )
                or combat_nova_tracker.ready(
                    state, clock(), min_mana=bar.nova_min_mana,
                    spell_id=bar.frost_nova_spell, require_known=True,
                )
            )
            _iblk_res = try_emergency_ice_block(
                state,
                ice_barrier_available=_ib_ready_for_blk,
                mana_shield_available=_ms_ready_for_blk,
                can_immediate_disengage=_can_disengage_blk,
                action_bar=bar,
                cooldowns=cooldowns,
                read=read,
                send=send,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            if _iblk_res.get('submitted'):
                state = _iblk_res.get('after', state)
                ctx.skill_counts['ice_block_attempts'] = ctx.skill_counts.get('ice_block_attempts', 0) + 1
                if _iblk_res.get('succeeded'):
                    ctx.skill_counts['ice_block_succeeded'] = ctx.skill_counts.get('ice_block_succeeded', 0) + 1
                ctx.casts.append(dict(
                    spell='ice_block',
                    mode=_iblk_res.get('reason'),
                    result='succeeded' if _iblk_res.get('succeeded') else 'unconfirmed',
                    canceled_early=bool(_iblk_res.get('canceled_early')),
                    state=state,
                ))
                if state.get('dead'):
                    outcome = 'player_dead'
                    break

        # Summon Water Elemental (31687, Shift+3): strictly gated on `water_elemental_enabled`
        # AND `31687 in known_spells`, non-low mana, and 180s CD. Summons once on combat opener
        # or multi-ADD so the elemental assists with default Waterbolt (no pet Freeze control).
        if (
            getattr(bar, 'water_elemental_enabled', False)
            and getattr(bar, 'water_elemental_key', None) is not None
            and not _effective_below_retreat(state)
        ):
            _is_multi_add_we = bool(kite_mode or two_mob_burst_active or multiple(state, guid))
            _we_res = try_summon_water_elemental(
                state,
                is_multi_add=_is_multi_add_we,
                max_power=_eff_max_mp,
                action_bar=bar,
                cooldowns=cooldowns,
                read=read,
                send=send,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            if _we_res.get('submitted'):
                state = _we_res.get('after', state)
                ctx.skill_counts['water_elemental_attempts'] = ctx.skill_counts.get('water_elemental_attempts', 0) + 1
                if _we_res.get('succeeded'):
                    ctx.skill_counts['water_elemental_succeeded'] = ctx.skill_counts.get('water_elemental_succeeded', 0) + 1
                ctx.casts.append(dict(
                    spell='water_elemental',
                    mode=_we_res.get('reason'),
                    result='succeeded' if _we_res.get('succeeded') else 'unconfirmed',
                    state=state,
                ))
                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                if _we_res.get('succeeded'):
                    we_gcd_until = clock() + 1.55
                    saw_we_gcd = int(state.get('gcd_remaining_ms') or 0) > 0
                    while running() and clock() < we_gcd_until:
                        state = read()
                        if (state.get('dead') or not state.get('combat')
                                or _effective_below_retreat(state)
                                or state.get('target_dead')):
                            break
                        grem = int(state.get('gcd_remaining_ms') or 0)
                        if grem > 0:
                            saw_we_gcd = True
                        if saw_we_gcd and grem <= (ctx.cast_timer.lead_ms if ctx.cast_timer else 25.0):
                            break
                        sleep(0.02 if (we_gcd_until - clock()) <= 0.20 else 0.03)
                    if state.get('dead'):
                        outcome = 'player_dead'
                        break
                    need_loop_read = False
                    continue

        # Configurable retreat_low_hp_pct OR normal budget triggers boundary; bounded execute finish
        # allowed — and in `kite_mode` against Mob #2, NEVER abandon a target in execute range
        # (`<= second_mob_execute_target_hp_pct`% or `observed_hit + Fire Blast`) while player HP
        # >= `second_mob_execute_player_min_hp_pct`% and mana suffices!
        exec_commit_now = _second_mob_execute_commit(state)
        if kite_mode and exec_commit_now and (_below_retreat(state) or clock() > ctx.deadline) and not second_mob_execute_committed:
            second_mob_execute_committed = True
            ctx.skill_counts['second_mob_execute_commits'] += 1
        low_hp_boundary = _effective_below_retreat(state)
        if (not low_hp_boundary
                and clock() > ctx.deadline
                and not healthy_budget_extended
                and not three_add_kill_one_active
                and state.get('combat')
                and not state.get('dead')
                and (two_mob_burst_active or not multiple(state, guid))):
            # Strictly bounded single healthy-combat budget extension (<= 12s, at most once):
            # prevents aborting a healthy winning fight (e.g. after killing Mob #1 or brief
            # cast_spell_failed_retries) when HP >= 60%, mana is ready, and real progress occurred.
            # HR-002 (30% HP floor) and HR-025 (3+ adds / OOM / bounded deadline) remain strict.
            _hb_ext_s = min(12.0, max(0.0, float(c_cfg.two_mob_burst_extend_s)))
            _hb_max_hp = int(state.get('max_health') or 0)
            _hb_hp = int(state.get('health') or 0)
            _hb_min_hp_pct = max(60, int(c_cfg.second_mob_engage_min_hp_pct))
            _hb_mp = int(state.get('power') or 0)
            _hb_min_mp = max(min_cast_mp, int(c_cfg.second_mob_engage_min_mana))
            _hb_t_hp = int(state.get('target_health') or 0)
            _hb_t_max = int(state.get('target_max_health') or 0)
            _hb_xp_gained = _xp_gained_now(state)
            _hb_recent_hit = bool(ctx.observed_hit > 0 and (clock() - ctx.hit_at) < 8.0)
            _hb_retries = int(ctx.skill_counts.get('cast_spell_failed_retries', 0) or 0)
            _hb_target_half = bool(_hb_t_max > 0 and 0 < _hb_t_hp * 100 <= 55 * _hb_t_max)
            if (_hb_ext_s > 0.0
                    and _hb_max_hp > 0
                    and _hb_hp * 100 >= _hb_min_hp_pct * _hb_max_hp
                    and _hb_mp >= _hb_min_mp
                    and (_hb_xp_gained or _hb_recent_hit)
                    and (_hb_xp_gained or _hb_retries > 0 or _hb_target_half)):
                healthy_budget_extended = True
                ctx.deadline = clock() + _hb_ext_s
                ctx.skill_counts['healthy_budget_extensions'] = (
                    ctx.skill_counts.get('healthy_budget_extensions', 0) + 1
                )
        boundary = low_hp_boundary or clock() > ctx.deadline
        if boundary:
            if three_add_kill_one_active and low_hp_boundary:
                ctx.skill_counts['three_add_abort_low_hp'] = ctx.skill_counts.get('three_add_abort_low_hp', 0) + 1
                outcome = defense_result = 'three_add_abort_low_hp'
                break
            if ctx.finish_deadline is None:
                ctx.finish_deadline = clock() + (6.5 if (exec_commit_now or _single_mob_two_bolt_execute(state)) else 5.0)
            can_finish_execute = bool(
                (two_mob_burst_active or two_mob_defer_kite or not multiple(state, guid))
                and (
                    may_finish(
                        state,
                        guid,
                        ctx.observed_hit,
                        clock() < ctx.finish_deadline and (clock() - ctx.hit_at) < 6.0,
                    )
                    or (exec_commit_now and clock() < ctx.finish_deadline)
                    or (_single_mob_two_bolt_execute(state) and clock() < ctx.finish_deadline)
                )
            )
            if not can_finish_execute:
                if (low_hp_boundary
                        and not execute_kite_used
                        and not two_mob_burst_active
                        and not multiple(state, guid)):
                    from .execute_kite import run_execute_kite, should_trigger_execute_kite
                    _ib_avail = bool(
                        bar.ice_barrier_key is not None
                        and not state.get('ice_barrier')
                        and state.get('power', 0) >= int(getattr(bar, 'ice_barrier_min_mana', 305))
                    )
                    _ms_min_mp = int(getattr(bar, 'mana_shield_min_mana', 80) or 80)
                    _ms_avail = bool(
                        getattr(bar, 'mana_shield_key', None) is not None
                        and not state.get('mana_shield')
                        and state.get('power', 0) >= _ms_min_mp
                    )
                    _fb_tr_ek = ctx.tracker_for('fire_blast', bar.fire_blast_cooldown_s)
                    _fb_ready_ek = bool(
                        bar.fire_blast_key is not None
                        and _fb_tr_ek.ready(
                            state, clock(), min_mana=bar.fire_blast_min_mana,
                            spell_id=bar.fire_blast_spell, require_known=False,
                        )
                    )
                    _ek_cfg = resolve_execute_kite_config(
                        state,
                        observed_hit=ctx.observed_hit,
                        ema_frostbolt_dmg=ctx.ema_frostbolt_dmg,
                        fire_blast_ready=_fb_ready_ek,
                    )
                    _ek_dec = should_trigger_execute_kite(
                        state,
                        guid,
                        multiple=multiple(state, guid),
                        observed_hit=ctx.observed_hit,
                        already_used=execute_kite_used,
                        ice_barrier_available=_ib_avail,
                        mana_shield_available=_ms_avail,
                        config=_ek_cfg,
                    )
                    if _ek_dec.should_kite:
                        execute_kite_used = True
                        def _ek_nova(s):
                            if not combat_nova_tracker.ready(s, clock(), min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell):
                                return False, s
                            nr = try_hotkey_nova(
                                s, read=read, send=send,
                                allowed=lambda t: running() and not t['dead'] and not t['chat_open'] and not t['game_menu'],
                                tracker=combat_nova_tracker, action_bar=bar,
                                clock=clock, sleep=sleep, lease_type=lease_type,
                            )
                            return bool(nr.get('succeeded')), nr.get('after', s)
                        def _ek_blink(s):
                            ok_b, _r_b, s_b, _rec_b = _execute_kite_step(
                                s, s.get('facing', 0.0),
                                read=read, send=send, running=running,
                                nova_tracker=combat_nova_tracker, blink_tracker=combat_blink_tracker,
                                cleared_trail=cleared_trail, in_bounds=in_bounds,
                                prefer_heading_fn=kite_heading_fn,
                        transit_forward_escape=transit_forward_escape, action_bar=bar,
                                kite_run_s=0.45, fallback_run_s=0.85,
                                use_blink=c_cfg.kite_blink_enabled, require_nova=False,
                                primary_guid=guid, post_blink_run_range_s=(0.25, 0.45),
                                abort_fn=lambda t: multiple(t, guid),
                                clock=clock, sleep=sleep, lease_type=lease_type,
                            )
                            return bool(ok_b), s_b
                        def _ek_ib(s):
                            if not _ib_avail:
                                return False, s
                            r_ib = ensure_ice_barrier(
                                s, read=read, send=send,
                                allowed=lambda t: running() and not t['dead'] and not t['chat_open'] and not t['game_menu'],
                                action_bar=bar, allow_in_combat=True,
                                clock=clock, sleep=sleep, lease_type=lease_type,
                            )
                            return bool(r_ib.get('succeeded')), r_ib.get('after', s)
                        def _ek_ms(s):
                            if not _ms_avail or bar.mana_shield_key is None or s.get('mana_shield'):
                                return bool(s.get('mana_shield')), s
                            if s.get('dead') or s.get('chat_open') or s.get('game_menu') or s.get('power', 0) < _ms_min_mp:
                                return False, s
                            with lease_type(lambda down: send(bar.mana_shield_key, down), 0.06):
                                pass
                            sleep(0.08)
                            s_ms = read()
                            ctx.skill_counts['mana_shield_attempts'] = ctx.skill_counts.get('mana_shield_attempts', 0) + 1
                            return bool(s_ms.get('mana_shield') or not s_ms.get('dead')), s_ms
                        def _ek_fb(s):
                            if s.get('spell_range') != 1:
                                return False, s
                            res_f, s_f = cast_spell_guarded(
                                bar.frostbolt_key, bar.frostbolt_spell, guid,
                                read=read, send=send,
                                can_cast=lambda t: running() and not t['dead'] and not multiple(t, guid) and t.get('target_guid') == guid,
                                retreat_health_fn=lambda _t: False,
                                initial_state=s,
                                clock=clock, sleep=sleep, lease_type=lease_type,
                            )
                            if res_f == 'started':
                                cast_wait_end = clock() + 2.9
                                while running() and clock() < cast_wait_end:
                                    sleep(0.05)
                                    s_f = read()
                                    if (s_f.get('dead')
                                            or not s_f.get('combat')
                                            or s_f.get('target_dead')
                                            or s_f.get('target_guid') != guid
                                            or multiple(s_f, guid)
                                            or not s_f.get('casting')):
                                        break
                            return res_f in ('started', 'succeeded'), s_f
                        def _ek_fblast(s):
                            if bar.fire_blast_key is None or s.get('fire_blast_in_range') == 0:
                                return False, s
                            r_fb, s_fb = try_hotkey_fire_blast(
                                s, guid, read=read, send=send,
                                can_cast=lambda t: running() and not t['dead'] and t.get('target_guid') == guid,
                                action_bar=bar, clock=clock, sleep=sleep, lease_type=lease_type,
                            )
                            return r_fb == 'succeeded', s_fb
                        ek_out, state, ek_rec = run_execute_kite(
                            state, guid, read=read, running=running, multiple=multiple,
                            cast_nova=_ek_nova, kite_blink=_ek_blink,
                            cast_ice_barrier=_ek_ib, cast_mana_shield=_ek_ms,
                            cast_frostbolt=_ek_fb, cast_fire_blast=_ek_fblast,
                            config=_ek_cfg,
                            clock=clock,
                        )
                        ctx.casts.append(dict(spell='execute_kite', result=ek_out, **ek_rec))
                        if ek_out == 'killed':
                            outcome = 'target_dead_or_gone'
                            break
                outcome = defense_result = 'low_health_or_budget'
                break

        def _in_early_lead_window(t):
            if not t.get('casting') or ctx.cast_timer is None:
                return False
            rem = int(t.get('cast_remaining_ms') or 0)
            if rem <= 0:
                rem = ctx.cast_timer.remaining_ms(now=clock())
            return 0 < rem <= ctx.cast_timer.lead_ms

        if state['power'] < min_cast_mp:
            outcome = defense_result = 'low_mana'
            break
        if state['casting'] and not _in_early_lead_window(state):
            sleep(0.04)
            continue

        # Cone of Cold (HR-002 updated 2026-12-17 by user authorization):
        # Single-target CoC costs ~25% base mana (~2.27x Frostbolt) for lower damage (~3.9x worse DPM),
        # so it is disabled by default on single targets (`cone_of_cold_single_target_enabled=False`)
        # while keeping the configurable switch AND proper 1.5s GCD wait for multi-mob / opt-in use.
        _coc_target_hit = (
            int(state.get('attacker_serial', 0) or 0) != initial_attacker_serial
            and state.get('attacker_guid') == guid
            and int(state.get('health', 0) or 0) < initial_player_hp
        )
        if (getattr(bar, 'cone_of_cold_single_target_enabled', False)
                and bar.cone_of_cold_key is not None
                and not coc_used_on_melee
                and state.get('combat')
                and not state.get('speed')
                and not state.get('target_casting')
                and state.get('spell_range') == 1
                and state.get('power', 0) >= bar.cone_of_cold_min_mana
                and _coc_target_hit):
            coc_ready_at = cooldowns.get('cone_of_cold_ready_at', -1e9)
            if clock() >= coc_ready_at:
                coc_used_on_melee = True
                coc_started = clock()
                ctx.skill_counts['cone_of_cold_attempts'] = ctx.skill_counts.get('cone_of_cold_attempts', 0) + 1
                with lease_type(lambda down: send(bar.cone_of_cold_key, down), 0.06):
                    pass
                sleep(0.10)
                state = read()
                cooldowns['cone_of_cold_ready_at'] = clock() + float(bar.cone_of_cold_cooldown_s)
                ctx.casts.append(dict(spell='cone_of_cold', mode='first_melee_hit', result='tapped', state=state))
                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                # Proper 1.5s GCD tracking (haste-adjusted / v20 gcd_remaining_ms) so Frostbolt
                # never collides with Cone of Cold's GCD for `error_3` (`REASON_NOT_READY`).
                iv_now = ctx.icy_veins_active(state, coc_started)
                coc_gcd_s = round(1.55 / 1.2, 2) if iv_now else 1.55
                coc_gcd_until = coc_started + coc_gcd_s
                saw_coc_gcd = int(state.get('gcd_remaining_ms') or 0) > 0
                while clock() < coc_gcd_until:
                    t_coc = read()
                    state = t_coc
                    if (t_coc['dead'] or not running() or multiple(t_coc, guid)
                            or _effective_below_retreat(t_coc)
                            or t_coc['target_guid'] != guid or t_coc['target_dead']
                            or not t_coc['combat']):
                        break
                    grem = int(t_coc.get('gcd_remaining_ms') or 0)
                    if grem > 0:
                        saw_coc_gcd = True
                    lead_ms = ctx.cast_timer.lead_ms if ctx.cast_timer is not None else 25.0
                    if saw_coc_gcd and grem <= lead_ms:
                        break
                    sleep(0.02 if (coc_gcd_until - clock()) <= 0.20 else 0.035)
                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                need_loop_read = False
                continue

        # Anti-pushback micro-kite: when unshielded (no Ice Barrier) & no Icy Veins,
        # a melee mob is actively hitting/pushing back our cast while target HP is still high
        # (> melee_pushback_min_target_hp_pct, default 35%), freeze (if not already frozen by
        # Shattered Barrier/Frostbite) and strafe ~5-6yd sideways for pushback-free Shatter nuking.
        _pb_t_hp = int(state.get('target_health') or 0)
        _pb_t_max = int(state.get('target_max_health') or 0)
        _pb_dist = float(state.get('target_distance', 0) or 0)
        _pb_dist_known = 0.0 < _pb_dist < 500.0
        _pb_in_nova_radius = (not _pb_dist_known) or (_pb_dist <= 10.0)
        _pb_direct_hit = (
            int(state.get('health', 0) or 0) < initial_player_hp
            and state.get('attacker_guid') == guid
            and int(state.get('attacker_serial', 0) or 0) != initial_attacker_serial
        )
        _pb_real_pushback = (
            _pb_dist_known and _pb_dist <= 10.0
            and ctx.cast_timer is not None
            and ctx.cast_timer.pushback_ms_this_cast >= 250.0
        )
        _pb_melee_hit = _pb_in_nova_radius and (_pb_direct_hit or _pb_real_pushback)
        if (c_cfg.melee_pushback_nova_sidestep_enabled
                and not melee_pushback_sidestep_used
                and not (c_cfg.dense_mob_mode and ctx.two_mob_kite_used)
                and not kite_mode
                and not two_mob_burst_active
                and state.get('combat')
                and not state.get('speed')
                and not state.get('casting')
                and not state.get('ice_barrier')
                and not ctx.icy_veins_active(state, clock())
                and not _effective_below_retreat(state)
                and not multiple(state, guid)
                and _pb_melee_hit
                and _pb_t_max > 0
                and _pb_t_hp * 100 > int(c_cfg.melee_pushback_min_target_hp_pct) * _pb_t_max):
            already_frozen = bool(state.get('target_frozen'))
            nova_ready_pb = bool(
                not already_frozen
                and bar.frost_nova_key is not None
                and state.get('power', 0) >= bar.nova_min_mana + min_cast_mp
                and combat_nova_tracker.ready(
                    state, clock(), min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell
                )
            )
            if already_frozen or nova_ready_pb:
                melee_pushback_sidestep_used = True
                pb_can_strafe = already_frozen
                if not already_frozen:
                    ctx.skill_counts['pushback_nova_attempts'] = ctx.skill_counts.get('pushback_nova_attempts', 0) + 1
                    ctx.skill_counts['frost_nova_attempts'] += 1
                    pb_nres = try_hotkey_nova(
                        state,
                        read=read,
                        send=send,
                        allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                        tracker=combat_nova_tracker,
                        action_bar=bar,
                        clock=clock,
                        sleep=sleep,
                        lease_type=lease_type,
                    )
                    state = pb_nres.get('after', state)
                    if pb_nres.get('succeeded') or state.get('target_frozen'):
                        ctx.skill_counts['pushback_nova_succeeded'] = ctx.skill_counts.get('pushback_nova_succeeded', 0) + 1
                        ctx.skill_counts['frost_nova_succeeded'] += 1
                        pb_can_strafe = True
                    ctx.casts.append(dict(
                        spell='frost_nova',
                        mode='pushback_sidestep',
                        result='succeeded' if pb_can_strafe else str(pb_nres.get('reason', 'failed')),
                    ))
                if (pb_can_strafe and running() and not state.get('dead')
                        and not _effective_below_retreat(state)
                        and not multiple(state, guid)
                        and state.get('target_guid') == guid
                        and not state.get('target_dead')):
                    ctx.skill_counts['pushback_sidestep_attempts'] = ctx.skill_counts.get('pushback_sidestep_attempts', 0) + 1
                    start_pos = (float(state.get('pos_x', 0.0)), float(state.get('pos_y', 0.0)))
                    strafe_s = float(c_cfg.melee_pushback_sidestep_s)
                    # HR-031 cliff/bridge drop-off guard: when nav3d is available, probe left (A)
                    # and right (D) strafe endpoints so pushback_sidestep NEVER steps off a cliff
                    # or narrow bridge ledge (e.g. STV Rebel Camp -> river ridge).
                    strafe_vks = [VK_A, VK_D]
                    _pb_zh = state.get('zone_hash')
                    if (nav3d is not None and _pb_zh is not None
                            and getattr(nav3d, 'available', lambda: False)()
                            and hasattr(nav3d, 'probe_lateral_safety_norm')):
                        from .constants import yards_to_norm_radius, zone_xy_ratio
                        _pb_ratio = zone_xy_ratio(_pb_zh)
                        _pb_dist = yards_to_norm_radius(max(6.0, strafe_s * 7.5), _pb_zh)
                        _pb_facing = float(state.get('facing') or 0.0)
                        _safe_vks = []
                        for _cand_vk, _sign in ((VK_A, 1.0), (VK_D, -1.0)):
                            _sh = (_pb_facing + _sign * (math.pi * 0.5)) % math.tau
                            _fx, _fy = forward_vector(_sh, _pb_ratio)
                            _probe_pt = (start_pos[0] + _fx * _pb_dist, start_pos[1] + _fy * _pb_dist)
                            try:
                                _p3d = nav3d.probe_lateral_safety_norm(
                                    start_pos, _probe_pt, _pb_zh, max_drop_yd=2.5,
                                )
                            except Exception:
                                _p3d = dict(safe=True)
                            if not isinstance(_p3d, dict) or _p3d.get('safe', True):
                                _safe_vks.append(_cand_vk)
                        for _ri in range(12):
                            try:
                                state = read()
                                break
                            except RuntimeError:
                                sleep(0.06)
                        strafe_vks = _safe_vks
                    # Try safe strafe directions (left A first, then right D); skip if both sides drop off a cliff.
                    for strafe_idx, strafe_vk in enumerate(strafe_vks):
                        st_began = clock()
                        blocked = False
                        with lease_type(lambda down, k=strafe_vk: send(k, down), strafe_s) as st_lease:
                            while not st_lease.expired.wait(0.03):
                                t_st = read()
                                state = t_st
                                if (t_st['dead'] or not running() or multiple(t_st, guid)
                                        or _effective_below_retreat(t_st)
                                        or t_st['target_guid'] != guid or t_st['target_dead']
                                        or not t_st['combat']):
                                    break
                                if in_bounds is not None and not in_bounds(t_st):
                                    blocked = True
                                    break
                                if (clock() - st_began) >= 0.22 and not t_st.get('speed'):
                                    blocked = True
                                    break
                        if not blocked or strafe_idx == 1 or state.get('dead') or not running():
                            break
                    # Wait briefly for speed==0 settle so Frostbolt never fails with "moving".
                    settle_end = clock() + 0.18
                    while clock() < settle_end and state.get('speed') and running() and not state.get('dead'):
                        sleep(0.025)
                        state = read()
                    end_pos = (float(state.get('pos_x', 0.0)), float(state.get('pos_y', 0.0)))
                    moved = (abs(end_pos[0] - start_pos[0]) + abs(end_pos[1] - start_pos[1])) > 1e-5
                    if moved or not state.get('dead'):
                        ctx.skill_counts['pushback_sidestep_succeeded'] = ctx.skill_counts.get('pushback_sidestep_succeeded', 0) + 1
                    if ctx.cast_timer is not None:
                        ctx.cast_timer.pushback_ms_this_cast = 0.0
                    ctx.casts.append(dict(
                        spell='pushback_sidestep',
                        mode='shattered_barrier' if already_frozen else 'frost_nova',
                        result='succeeded' if moved else 'attempted',
                    ))
                    if state.get('dead'):
                        outcome = 'player_dead'
                        break
                    need_loop_read = False
                    continue

        # Kite discipline (e.g. fighting Mob #2 after killing primary): whenever Mob #2 closes into
        # melee / lands a hit, root + back off along `cleared_trail` (+ Blink if ready), OR if Frost
        # Nova is on CD and Blink is ready, turn along `cleared_trail` + Blink 20yd away + turn back
        # to resume Frostbolt slow + Fire Blast R3 execute instead of face-tanking.
        if (kite_mode
                and not c_cfg.dense_mob_mode
                and not two_mob_burst_active
                and state.get('combat')
                and not state.get('speed')
                and _melee_threat_for_nova(state, kite_hp_mark, target_guid=guid)):
            nova_can_kite = bool(
                c_cfg.kite_nova_enabled
                and state.get('power', 0) >= bar.nova_min_mana + min_cast_mp
                and combat_nova_tracker.ready(state, clock(), min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell)
            )
            blink_can_kite = bool(
                not nova_can_kite
                and c_cfg.kite_blink_enabled
                and bar.blink_key is not None
                and state.get('power', 0) >= bar.blink_min_mana + min_cast_mp
                and combat_blink_tracker.ready(
                    state,
                    clock(),
                    min_mana=bar.blink_min_mana,
                    spell_id=bar.blink_spell,
                    require_known=False,
                    min_level=bar.blink_min_level,
                )
            )
            if nova_can_kite or blink_can_kite:
                if nova_can_kite:
                    ctx.skill_counts['frost_nova_attempts'] += 1
                k2_ok, k2_reason, state, k2_rec = _execute_kite_step(
                    state,
                    state.get('facing', 0.0),
                    read=read,
                    send=send,
                    running=running,
                    nova_tracker=combat_nova_tracker,
                    blink_tracker=combat_blink_tracker,
                    cleared_trail=cleared_trail,
                    in_bounds=in_bounds,
                    prefer_heading_fn=kite_heading_fn,
                        transit_forward_escape=transit_forward_escape,
                    action_bar=bar,
                    kite_run_s=(c_cfg.kite_run_s if nova_can_kite else 0.0),
                    fallback_run_s=(c_cfg.kite_fallback_run_s if nova_can_kite else 0.0),
                    use_blink=c_cfg.kite_blink_enabled,
                    require_nova=nova_can_kite,
                    primary_guid=guid,
                    abort_fn=lambda s: _effective_below_retreat(s) or multiple(s, guid),
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                if (k2_rec.get('nova') or {}).get('succeeded'):
                    ctx.skill_counts['frost_nova_succeeded'] += 1
                if (k2_rec.get('blink') or {}).get('submitted'):
                    ctx.skill_counts['kite_blink_attempts'] += 1
                if (k2_rec.get('blink') or {}).get('succeeded'):
                    ctx.skill_counts['kite_blink_succeeded'] += 1
                kite_hp_mark = state.get('health', kite_hp_mark)
                if k2_ok:
                    ctx.skill_counts['second_mob_kites'] += 1
                    if not nova_can_kite:
                        ctx.skill_counts['second_mob_blink_kites'] += 1
                    ctx.casts.append(dict(
                        spell='second_mob_kite' if nova_can_kite else 'second_mob_blink_kite',
                        result='succeeded',
                        steps=list(k2_rec.get('steps') or ()),
                        kite_source=k2_rec.get('kite_source'),
                    ))
                    continue
                ctx.casts.append(dict(
                    spell='second_mob_kite' if nova_can_kite else 'second_mob_blink_kite',
                    result=k2_reason,
                ))
                if state.get('dead'):
                    outcome = 'player_dead'
                    break

        opening = not any(c.get('result') == 'started' for c in ctx.casts)

        def _multi_abort_for_cast(t, g):
            if two_mob_burst_active:
                limit = effective_burst_max_adds if three_add_kill_one_active else max_adds
                cnt_now = _live_attacker_count(t, g)
                return bool(cnt_now is not None and cnt_now > limit)
            if two_mob_defer_kite:
                cnt_now = _live_attacker_count(t, g)
                return bool(cnt_now is not None and cnt_now > defer_kite_max_adds)
            return bool(multiple(t, g))

        def can_act(t):
            binding = attacker_binding(t)
            _threat_val = t.get('threat')
            _opening_threat_ok = isinstance(_threat_val, int) and (
                2 <= _threat_val <= 3
                or (allow_range_combat_opening and _threat_val == 255)
            )
            return (
                running()
                and not t['dead']
                and not t['speed']
                and (not t['casting'] or _in_early_lead_window(t))
                and not t['chat_open']
                and not t['game_menu']
                and t['target_guid'] == guid
                and not t['target_dead']
                and t['target_attackable']
                and t['spell_range'] == 1
                and t['power'] >= min_cast_mp
                and not _effective_below_retreat(t)
                and not _multi_abort_for_cast(t, guid)
                and (
                    True if (two_mob_burst_active or two_mob_defer_kite)
                    else (
                        binding == guid
                        if (require_attacker or (opening and t['combat'] and not _opening_threat_ok))
                        else binding in (None, guid)
                    )
                )
            )

        def exec_icy_veins(cur_s, spec):
            return try_hotkey_icy_veins(
                cur_s,
                read=read,
                send=send,
                can_cast=can_act,
                action_bar=bar,
                key=spec.key,
                spell_id=spec.spell_id,
                min_mana=spec.min_mana,
                min_level=spec.min_level,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )

        def exec_brain_freeze_fireball(cur_s, spec):
            bf_bar = ActionBarConfig(
                **{
                    **vars(bar),
                    'fireball_key': spec.key,
                    'fireball_spell': spec.spell_id,
                }
            )
            return try_hotkey_brain_freeze_fireball(
                cur_s,
                guid,
                read=read,
                send=send,
                can_cast=can_act,
                action_bar=bf_bar,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )

        def exec_fire_blast(cur_s, spec):
            fb_bar = ActionBarConfig(
                **{
                    **vars(bar),
                    'fire_blast_key': spec.key,
                    'fire_blast_spell': spec.spell_id,
                    'fire_blast_min_mana': spec.min_mana,
                    'fire_blast_cooldown_s': spec.cooldown_s,
                }
            )
            return try_hotkey_fire_blast(
                cur_s,
                guid,
                read=read,
                send=send,
                can_cast=can_act,
                action_bar=fb_bar,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )

        def exec_frost_nova(cur_s, spec):
            nova_bar = ActionBarConfig(
                **{
                    **vars(bar),
                    'frost_nova_key': spec.key,
                    'frost_nova_spell': spec.spell_id,
                    'nova_min_mana': spec.min_mana,
                    'nova_cooldown_s': spec.cooldown_s,
                }
            )
            return try_hotkey_nova(
                cur_s,
                read=read,
                send=send,
                allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                tracker=combat_nova_tracker,
                action_bar=nova_bar,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )

        def exec_primary_cast(cur_s, spec, c_ctx):
            observed_holder = [cur_s]
            first_try = [True]

            def do_cast(key, spell, target_guid, *, deadline=None):
                init_s = cur_s if first_try[0] else None
                first_try[0] = False
                res, st = cast_spell_guarded(
                    key,
                    spell,
                    target_guid,
                    read=read,
                    send=send,
                    can_cast=can_act,
                    deadline=deadline,
                    error_grace_s=error_grace_s,
                    retreat_health_fn=_effective_below_retreat,
                    initial_state=init_s,
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
                observed_holder[0] = st
                return res

            remaining_offsets = (
                facing_offsets[c_ctx.turns_used:]
                if c_ctx.turns_used < len(facing_offsets)
                else ()
            )
            result, attempts, corrections = cast_with_facing(
                cur_s,
                spec.key,
                spec.spell_id,
                cast=do_cast,
                read=read,
                observed=lambda: observed_holder[0],
                send=send,
                can_turn=can_act,
                offsets=remaining_offsets,
                budget=min(3.5, max(0.0, (c_ctx.finish_deadline or c_ctx.deadline) - clock())),
                clock=clock,
                turn=lambda goal, s, **kw: turn_and_confirm(goal, s, lease_type=lease_type, **kw),
            )
            return result, attempts, corrections, observed_holder[0]

        def exec_adjust_facing(cur_s, degrees, c_ctx):
            if not can_act(cur_s):
                return None, None
            goal = (cur_s.get('facing', 0.0) - math.radians(degrees)) % math.tau
            confirmed, pulses = turn_and_confirm(
                goal,
                cur_s,
                read=read,
                send=send,
                allowed=lambda s: s['target_guid'] == guid and can_act(s),
                deadline=min((c_ctx.finish_deadline or c_ctx.deadline), clock() + 1.2),
                clock=clock,
                lease_type=lease_type,
            )
            rec = dict(
                degrees=degrees,
                reason='spell_failed_retry',
                before=cur_s,
                goal=goal,
                pulses=pulses,
                after=confirmed,
                confirmed=confirmed is not None,
            )
            return confirmed, rec

        def exec_step_forward_oor(cur_s, _c_ctx):
            nonlocal oor_total_close_steps
            if oor_total_close_steps >= OOR_MAX_CLOSE_STEPS:
                return None
            if in_bounds is not None and not in_bounds(cur_s):
                oor_total_close_steps = OOR_MAX_CLOSE_STEPS
                return None
            step_dur = OOR_CLOSE_STEP_SCHEDULE_S[
                min(oor_total_close_steps, len(OOR_CLOSE_STEP_SCHEDULE_S) - 1)
            ]
            oor_total_close_steps += 1
            ctx.skill_counts['out_of_range_close_steps'] += 1
            after_step, step_abort = _step_forward_close_in(
                cur_s,
                step_s=step_dur,
                margin_s=OOR_IN_RANGE_MARGIN_S,
                force_full_step=False,
            )
            if step_abort in ('out_of_bounds', 'obstacle_stall'):
                oor_total_close_steps = OOR_MAX_CLOSE_STEPS
                return None
            return after_step

        def exec_step_back_separate(cur_s, c_ctx):
            if cur_s.get('dead') or not running() or _effective_below_retreat(cur_s):
                return None, None
            if in_bounds is not None and not in_bounds(cur_s):
                return None, None
            strafe_vk = VK_A if (c_ctx.backstep_separations % 2 == 0) else VK_D
            after_sep, sep_reason = step_back_separate_from_target(
                cur_s,
                read=read,
                send=send,
                running=running,
                in_bounds=in_bounds,
                abort_fn=lambda s: (
                    _effective_below_retreat(s)
                    or _multi_abort_for_cast(s, guid)
                    or _primary_down(s)
                ),
                prefer_strafe_key=strafe_vk,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            rec = dict(
                degrees=0,
                reason=f'backstep_separate:{sep_reason}',
                before=cur_s,
                after=after_sep,
                confirmed=sep_reason in ('backstep', 'strafe_fallback'),
            )
            if sep_reason not in ('backstep', 'strafe_fallback'):
                return None, rec
            return after_sep, rec

        executors = dict(
            clock=clock,
            sleep=sleep,
            read=read,
            running=running,
            multiple=_multi_abort_for_cast,
            below_retreat_health=_effective_below_retreat,
            can_act=can_act,
            icy_veins=exec_icy_veins,
            brain_freeze_fireball=exec_brain_freeze_fireball,
            fire_blast=exec_fire_blast,
            frost_nova=exec_frost_nova,
            primary_cast=exec_primary_cast,
            adjust_facing=exec_adjust_facing,
            step_forward_out_of_range=exec_step_forward_oor,
            step_back_separate=exec_step_back_separate,
        )
        def _is_fire_blast_ready_for_wand(cur_s):
            fb_mod = rot.get('fire_blast') if hasattr(rot, 'get') else None
            if fb_mod is not None:
                if not fb_mod.enabled or fb_mod.spec.key is None:
                    return False
                return bool(fb_mod.can_trigger(cur_s, ctx, clock()))
            if bar.fire_blast_key is None:
                return False
            if cur_s.get('fire_blast_in_range') == 0:
                return False
            dist_fb = cur_s.get('target_distance', 0) or 0
            if 0 < dist_fb < 1000.0 and dist_fb > 20.0:
                return False
            fb_tr = ctx.tracker_for('fire_blast', bar.fire_blast_cooldown_s)
            return bool(fb_tr.ready(
                cur_s,
                clock(),
                min_mana=bar.fire_blast_min_mana,
                spell_id=bar.fire_blast_spell,
                require_known=False,
            ))

        def _observed_primary_bolt_dmg():
            if ctx.ema_frostbolt_dmg > 0.0:
                return float(ctx.ema_frostbolt_dmg)
            if ctx.observed_hit > 0:
                return float(ctx.observed_hit)
            return None

        _obs_wand_dmg = (
            session_cooldowns.get('observed_wand_dmg')
            if isinstance(session_cooldowns, dict)
            else None
        )
        # Reactive Counterspell (spell 2139, F9): strictly gated on `target_casting_telemetry`
        # and `target_casting`, learned spell 2139, bound F9 key, 24s CD, healthy HP/mana,
        # and safe range (<=30yd instant, or bounded <=0.95s close-in from 30..36yd while casting).
        if (
            _cs_cfg is not None
            and _cs_cfg.enabled
            and bar.counterspell_key is not None
            and state.get('target_casting_telemetry')
            and state.get('target_casting')
            and running()
            and not state.get('dead')
            and state.get('combat')
            and not _effective_below_retreat(state)
        ):
            _cs_allow_close = bool(
                not two_mob_burst_active
                and not kite_mode
                and not multiple(state, guid)
            )
            _cs_res = try_counterspell_target(
                state,
                guid,
                _cs_cfg,
                read=read,
                send=send,
                running=running,
                key=bar.counterspell_key,
                tracker=_cs_tracker,
                in_bounds=in_bounds,
                abort_fn=lambda s: _effective_below_retreat(s) or (not two_mob_burst_active and multiple(s, guid)),
                allow_close_in=_cs_allow_close,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            state = _cs_res['state']
            if _cs_res.get('closed_in'):
                ctx.skill_counts['counterspell_close_steps'] = ctx.skill_counts.get('counterspell_close_steps', 0) + 1
            if _cs_res.get('attempted'):
                ctx.skill_counts['counterspell_attempts'] = ctx.skill_counts.get('counterspell_attempts', 0) + 1
                if _cs_res.get('succeeded'):
                    ctx.skill_counts['counterspell_succeeded'] = ctx.skill_counts.get('counterspell_succeeded', 0) + 1
                ctx.casts.append(dict(
                    spell='counterspell',
                    result=_cs_res.get('reason'),
                    closed_in=bool(_cs_res.get('closed_in')),
                    close_step_s=float(_cs_res.get('close_step_s') or 0.0),
                ))
            if state.get('dead'):
                outcome = 'player_dead'
                break
            if not state.get('combat') and (state.get('target_guid') != guid or state.get('target_dead')):
                outcome = 'out_of_combat'
                break
            if _cs_res.get('attempted') or _cs_res.get('closed_in'):
                need_loop_read = False
                continue

        _wand_single_mob_eligible = bool(
            _wand_cfg is not None
            and _wand_cfg.enabled
            and _wand_cfg.wand_key
            and not _is_wand_session_blocked(state)
            and not two_mob_burst_active
            and not multiple(state, guid)
            and can_act(state)
        )
        # Keep wand context synced BEFORE projectile-settle / wand evaluation so
        # `_is_fire_blast_ready_for_wand(state)` -> `FireBlastCombatSkill.can_trigger()`
        # sees exact 2-shot wand deferral state even on iteration 1 of a fight.
        ctx.wand_finisher_config = _wand_cfg
        ctx.wand_shots_used = wand_shots_used
        ctx.observed_wand_dmg = _obs_wand_dmg
        ctx.wand_single_mob_eligible = bool(
            _wand_single_mob_eligible
            and _wand_cfg is not None
            and wand_shots_used < int(_wand_cfg.max_shots)
        )
        # Bounded projectile-landing wait: when a Frostbolt/Fireball has just been released
        # (still in mid-air) and target_health <= est_bolt + wand_budget_hp (likely to die
        # outright or land in 2-wand-shot execute range), wait up to projectile_wait_s (0.75s,
        # 0.05s poll) breaking immediately on HP drop / death / OOC / ADD / low HP.
        if ctx.projectile_settle_pending:
            ctx.projectile_settle_pending = False
            if _wand_single_mob_eligible:
                _fb_ready_pw = _is_fire_blast_ready_for_wand(state)
                _pw_ok, _pw_thresh = should_wait_for_projectile_before_wand(
                    state,
                    _wand_cfg,
                    observed_bolt_dmg=_observed_primary_bolt_dmg(),
                    fire_blast_ready=_fb_ready_pw,
                    attacker_count=1,
                    shots_used=wand_shots_used,
                    observed_wand_dmg=_obs_wand_dmg,
                )
                if _pw_ok:
                    _already_flown = (
                        max(0.0, clock() - float(ctx.last_primary_cast_finished_mono))
                        if ctx.last_primary_cast_finished_mono > 0.0
                        else 0.0
                    )
                    _rem_pw_s = max(0.0, float(_wand_cfg.projectile_wait_s) - _already_flown)
                    if _rem_pw_s > 1e-6:
                        ctx.skill_counts['wand_projectile_waits'] = (
                            ctx.skill_counts.get('wand_projectile_waits', 0) + 1
                        )

                        def _pw_abort(cur_s):
                            if cur_s.get('chat_open') or cur_s.get('game_menu'):
                                return True
                            if multiple(cur_s, guid) or _effective_below_retreat(cur_s):
                                return True
                            max_hp_p = int(cur_s.get('max_health') or 0)
                            if max_hp_p > 0 and (int(cur_s.get('health') or 0) * 100.0 / max_hp_p) + 1e-9 < float(_wand_cfg.min_player_hp_pct):
                                return True
                            return False

                        _pw_res = wait_for_projectile_landing(
                            state,
                            target_guid=guid,
                            read_fn=read,
                            sleep_fn=sleep,
                            clock_fn=clock,
                            running_fn=running,
                            abort_fn=_pw_abort,
                            max_wait_s=_rem_pw_s,
                            poll_interval_s=0.05,
                        )
                        state = _pw_res['state']
                        if _pw_res['killed'] or (not state.get('dead') and not state.get('combat')):
                            ctx.skill_counts['wand_projectile_kills_saved'] = (
                                ctx.skill_counts.get('wand_projectile_kills_saved', 0) + 1
                            )
                            outcome = 'target_dead_or_gone'
                            break
                        if state.get('dead'):
                            outcome = 'player_dead'
                            break
                        if _pw_res['outcome'] == 'damage_landed' and _pw_res.get('damage_delta', 0) > 0:
                            ctx.record_damage_sample(_pw_res['damage_delta'])
                            cooldowns['ema_frostbolt_dmg'] = ctx.ema_frostbolt_dmg
                            if state.get('target_health') is not None and int(state.get('target_health') or 0) > 0:
                                ctx.last_target_hp = int(state['target_health'])
                            ctx.hit_at = clock()
                        elif _pw_res['outcome'] in ('aborted', 'stopped', 'target_changed'):
                            need_loop_read = False
                            continue
                _wand_single_mob_eligible = bool(
                    _wand_cfg is not None
                    and _wand_cfg.enabled
                    and _wand_cfg.wand_key
                    and not _is_wand_session_blocked(state)
                    and not two_mob_burst_active
                    and not multiple(state, guid)
                    and can_act(state)
                )

        # Optional config-driven Wand Finisher: when single mob is in execute band,
        # player HP is healthy, and instant Fire Blast is on cooldown (or out of 20yd range),
        # shoot with wand instead of committing a full Frostbolt cast.
        if _wand_single_mob_eligible:
            _fb_ready_w = _is_fire_blast_ready_for_wand(state)
            _wf_ok, _wf_why = should_use_wand_finisher(
                state,
                _wand_cfg,
                fire_blast_ready=_fb_ready_w,
                attacker_count=1,
                shots_used=wand_shots_used,
                observed_wand_dmg=_obs_wand_dmg,
            )
            if _wf_ok:
                _wf_parsed_key = parse_key_spec(_wand_cfg.wand_key)

                def _tap_wand(_k):
                    with lease_type(lambda down: send(_wf_parsed_key, down), 0.065):
                        sleep(0.065)

                _wf_start_xp = int(state.get('xp') or 0)
                _wf_start_lvl = int(state.get('level') or 0)
                _wf_res = try_wand_finish(
                    state,
                    _wand_cfg,
                    tap_key_fn=_tap_wand,
                    read_fn=read,
                    sleep_fn=sleep,
                    clock_fn=clock,
                    fire_blast_ready=_fb_ready_w,
                    attacker_count=1,
                    shots_used=wand_shots_used,
                    observed_wand_dmg=_obs_wand_dmg,
                )
                state = _wf_res['state']
                # Sync last_target_hp after wand damage so the top-of-loop primary-damage tracker
                # never mistakes a ~65 HP wand hit for a Frostbolt hit and snaps ema_frostbolt_dmg down!
                if isinstance(state, dict) and state.get('target_health') is not None and int(state.get('target_health') or 0) > 0:
                    ctx.last_target_hp = min(ctx.last_target_hp, int(state['target_health']))
                if isinstance(session_cooldowns, dict) and _wf_res.get('observed_shot_dmg'):
                    _new_wdmg = float(_wf_res['observed_shot_dmg'])
                    session_cooldowns['observed_wand_dmg'] = (
                        _new_wdmg if not _obs_wand_dmg else round(0.6 * _new_wdmg + 0.4 * float(_obs_wand_dmg), 1)
                    )
                    session_cooldowns.pop('wand_no_damage_until', None)
                _wf_shots = int(_wf_res.get('shots') or 0)
                _wf_ext_shots = int(_wf_res.get('extension_shots') or 0)
                _wf_killed = bool(_wf_res.get('killed'))
                _wf_reason = _wf_res.get('reason')
                if not _wf_killed and _wf_shots > 0 and not state.get('dead') and not state.get('combat'):
                    # Confirm target_dead / XP gain across 1-2 frames after exiting combat.
                    _wf_confirm_end = clock() + 0.25
                    while clock() < _wf_confirm_end and not state.get('dead'):
                        if (
                            state.get('target_dead')
                            or (state.get('target_health') is not None and int(state.get('target_health') or 0) <= 0 and state.get('target_guid') in (guid, 0))
                            or (_wf_start_xp > 0 and int(state.get('xp') or 0) > _wf_start_xp)
                            or (_wf_start_lvl > 0 and int(state.get('level') or 0) > _wf_start_lvl)
                        ):
                            _wf_killed = True
                            _wf_reason = 'target_killed_after_ooc'
                            break
                        sleep(0.05)
                        state = read()
                wand_shots_used += _wf_shots
                if _wf_reason == 'wand_no_damage':
                    # Confirmed 0-damage wand fail-safe (unbound/no wand/blocked): exhaust fight budget
                    # and set session-level backoff so subsequent mobs don't waste 1.6s each retrying.
                    wand_shots_used = max(wand_shots_used, int(_wand_cfg.max_shots))
                    if isinstance(cooldowns, dict):
                        cooldowns['wand_no_damage_until'] = float(clock()) + _WAND_NO_DAMAGE_SESSION_BACKOFF_S
                        cooldowns['wand_no_damage_count'] = int(cooldowns.get('wand_no_damage_count') or 0) + 1
                elif _wf_killed and isinstance(cooldowns, dict):
                    cooldowns.pop('wand_no_damage_until', None)
                ctx.skill_counts['wand_finisher_attempts'] = ctx.skill_counts.get('wand_finisher_attempts', 0) + 1
                ctx.skill_counts['wand_finisher_shots'] = ctx.skill_counts.get('wand_finisher_shots', 0) + _wf_shots
                if _wf_ext_shots > 0:
                    ctx.skill_counts['wand_finisher_extension_shots'] = (
                        ctx.skill_counts.get('wand_finisher_extension_shots', 0) + _wf_ext_shots
                    )
                ctx.casts.append(dict(
                    spell='wand_shoot',
                    result=_wf_reason,
                    shots=_wf_shots,
                    extension_shots=_wf_ext_shots,
                    killed=_wf_killed,
                ))
                if _wf_killed:
                    if _wf_shots > 0:
                        ctx.skill_counts['wand_finisher_kills'] = ctx.skill_counts.get('wand_finisher_kills', 0) + 1
                    outcome = 'target_dead_or_gone'
                    break
                if state.get('dead'):
                    outcome = 'player_dead'
                    break
                if _wf_shots > 0 and not state.get('combat'):
                    ctx.skill_counts['wand_finisher_exited_ooc'] = ctx.skill_counts.get('wand_finisher_exited_ooc', 0) + 1
                    outcome = 'target_dead_or_gone'
                    break
                if _wf_reason in (
                    'too_many_attackers',
                    'player_hp_too_low',
                    'out_of_range',
                    'target_lost',
                    'target_changed',
                    'ui_blocked',
                ):
                    need_loop_read = False
                    continue

        # Inform PrimaryCastSkill of the active wand-settle HP threshold so early_lead_release
        # does not preempt a finishing cast with casting=True right before projectile impact,
        # and synchronize wand state onto CombatContext so FireBlastCombatSkill defers 2-shot
        # kills to 0-mana Wand when `prefer_wand_over_fire_blast_in_two_shot` is enabled.
        ctx.wand_finisher_config = _wand_cfg
        ctx.wand_shots_used = wand_shots_used
        ctx.observed_wand_dmg = (
            session_cooldowns.get('observed_wand_dmg')
            if isinstance(session_cooldowns, dict)
            else None
        )
        ctx.wand_single_mob_eligible = bool(
            _wand_cfg is not None
            and _wand_cfg.enabled
            and _wand_cfg.wand_key
            and not _is_wand_session_blocked(state)
            and not two_mob_burst_active
            and not multiple(state, guid)
            and can_act(state)
            and wand_shots_used < int(_wand_cfg.max_shots)
        )
        if ctx.wand_single_mob_eligible:
            _, _next_settle_thresh = should_wait_for_projectile_before_wand(
                state,
                _wand_cfg,
                observed_bolt_dmg=_observed_primary_bolt_dmg(),
                fire_blast_ready=_is_fire_blast_ready_for_wand(state),
                attacker_count=1,
                shots_used=wand_shots_used,
                observed_wand_dmg=ctx.observed_wand_dmg,
            )
            ctx.wand_projectile_settle_limit = int(_next_settle_thresh)
        else:
            ctx.wand_projectile_settle_limit = 0

        action, state = rot.step(state, ctx, executors)
        if (two_mob_burst_active or two_mob_defer_kite) and _primary_down(state):
            outcome = _mark_primary_killed_outcome(state)
            break
        if action == 'continue':
            need_loop_read = False
            continue
        if action.startswith('break:'):
            outcome = action.split(':', 1)[1]
            if not state.get('dead') and state.get('target_dead'):
                outcome = 'target_dead_or_gone'
                break
            # If a 2nd mob arrived right inside precast_gate / mid-cast while two_mob_burst_active
            # was still False, loop back to the top of engage_single_target so the 2-mob defer /
            # Frost Nova + Blink state machine handles it instead of aborting `cast_precast_gate`
            # and fleeing at full HP!
            if (outcome in ('cast_cast_interrupted', 'cast_precast_gate')
                    and running()
                    and not state.get('dead')
                    and state.get('combat')
                    and not two_mob_burst_active
                    and not two_mob_defer_kite
                    and enable_two_mob_kite
                    and c_cfg.enable_two_mob_kite
                    and multiple(state, guid)
                    and not _below_retreat(state)
                    and (_live_attacker_count(state, guid) or 0) <= max_adds
                    and two_mob_precast_handoffs < 2):
                two_mob_precast_handoffs += 1
                need_loop_read = False
                continue
            # If a single-mob cast was interrupted solely because HP just crossed below 30%
            # before the loop's bounded execute/execute_kite boundary had a chance to evaluate
            # (ctx.finish_deadline is None, bounded to at most once per fight), loop back once
            # so Emergency Mana Shield + shielded 2-bolt execute / execute_kite can run!
            if (outcome in ('cast_cast_interrupted', 'cast_precast_gate')
                    and ctx.finish_deadline is None
                    and running()
                    and not state.get('dead')
                    and state.get('combat')
                    and not two_mob_burst_active
                    and not multiple(state, guid)
                    and state.get('target_guid') == guid
                    and not state.get('target_dead')
                    and _below_retreat(state)):
                need_loop_read = False
                continue
            if outcome != 'player_dead':
                defense_result = outcome
            break
        if action == 'no_skill':
            outcome = defense_result = 'no_eligible_skill'
            break

    after = state
    if not after.get('combat') or after.get('dead'):
        cooldowns.pop('dense_mob_combat_kite_used', None)
    if after['level'] == before['level']:
        xp_gain = max(0, after['xp'] - before['xp'])
    else:
        xp_gain = max(0, before['xp_max'] - before['xp'] + after['xp'])
    return FightResult(
        outcome=outcome,
        guid=guid,
        xp_gain=xp_gain,
        before=before,
        after=after,
        casts=ctx.casts,
        facing_turns=ctx.facing_turns,
        defense_result=defense_result,
        skill_stats=dict(ctx.skill_counts),
        rotation_skills=rot.names(),
        last_error_reason=int(ctx.last_error_reason or after.get('last_error_reason', 0) or 0),
        cast_spell_failed_retries=int(ctx.skill_counts.get('cast_spell_failed_retries', 0)),
    )


def _distance_to_bounds(state, in_bounds):
    """Estimate aspect-corrected distance from `state` to the safe box `in_bounds`.

    Uses exact rectangle distance when `in_bounds` exposes `.bounds_box`
    `(xmin, xmax, ymin, ymax)`; otherwise probes 8 cardinal/diagonal rays with
    binary refinement so arbitrary custom `in_bounds` lambdas are also supported.
    Returns `0.0` if already inside bounds, or `None` if no in-bounds region is nearby.
    """
    if in_bounds is None or in_bounds(state):
        return 0.0
    x, y = state['pos_x'], state['pos_y']
    box = getattr(in_bounds, 'bounds_box', None)
    if box is not None and len(box) == 4:
        x0, x1, y0, y1 = box
        dx = max(x0 - x, 0.0, x - x1)
        dy = max(y0 - y, 0.0, y - y1)
        return math.hypot(dx / ELWYNN_XY_RATIO, dy)

    dirs = (
        (1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0),
        (0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, 0.7071), (-0.7071, -0.7071),
    )
    radii = (0.002, 0.005, 0.010, 0.020, 0.040, 0.080, 0.150)
    best = None
    for ux, uy in dirs:
        hit_r = None
        prev_r = 0.0
        for r in radii:
            if best is not None and prev_r >= best:
                break
            probe = dict(state, pos_x=x + ux * r * ELWYNN_XY_RATIO, pos_y=y + uy * r)
            if in_bounds(probe):
                hit_r = r
                break
            prev_r = r
        if hit_r is not None:
            lo, hi = prev_r, hit_r
            for _ in range(8):
                mid = 0.5 * (lo + hi)
                probe = dict(state, pos_x=x + ux * mid * ELWYNN_XY_RATIO, pos_y=y + uy * mid)
                if in_bounds(probe):
                    hi = mid
                else:
                    lo = mid
            if best is None or hi < best:
                best = hi
    return best


def _melee_threat_for_nova(cur_state, start_hp, *, melee_dist=10.0, target_guid=None):
    """True when the target is genuinely within 10yd Frost Nova radius.

    If valid `target_distance` (`0 < dist < 500`) is reported, NEVER fire Nova when
    `dist > melee_dist` (prevents empty Nova at 20-30 yd on ranged spit/poison/bleed ticks).
    When `target_distance` is unknown/sentinel (`<= 0` or `>= 500`, e.g. 6552.6 in 3.3.5a),
    require either a fresh direct combat-log attack (`attacker_guid != ZERO`,
    `attacker_serial > 0`, age `<= 2500ms`, respecting `target_guid`) or a heavy HP drop
    (`start_hp - health >= max(150, int(max_health * 0.10))`) so small poison/disease DoT
    ticks never trigger an empty Frost Nova.
    """
    dist = float(cur_state.get('target_distance', 0) or 0)
    if 0.0 < dist < 500.0:
        return dist <= melee_dist
    atk_guid = cur_state.get('attacker_guid')
    # Guard against leftover bleed/DoT ticks from a previous dead mob firing Nova at 30yd range.
    if target_guid and atk_guid and atk_guid != ZERO and atk_guid != target_guid:
        return False
    atk_ser = int(cur_state.get('attacker_serial', 0) or 0)
    if (atk_guid and atk_guid != ZERO
            and atk_ser > 0
            and (int(cur_state.get('game_ms', 0) or 0) - int(cur_state.get('attacker_at', 0) or 0)) % (1 << 32) <= 2500):
        return True
    cur_hp = int(cur_state.get('health', 0) or 0)
    base_hp = int(start_hp or 0)
    if cur_hp < base_hp:
        max_hp = int(cur_state.get('max_health', 0) or 0)
        heavy_drop_thresh = max(150, int(max_hp * 0.10))
        return (base_hp - cur_hp) >= heavy_drop_thresh
    return False


def _is_hard_danger(state, in_bounds):
    """Return True if `state` lies inside a fatal hard-danger zone (river/elite/exclusion)."""
    if in_bounds is None:
        return False
    hard_fn = getattr(in_bounds, 'hard_danger_fn', None)
    if hard_fn is not None and hard_fn(state):
        return True
    excl = getattr(in_bounds, 'exclusion_boxes', None)
    if excl:
        px, py = state['pos_x'], state['pos_y']
        for ex0, ex1, ey0, ey1 in excl:
            if ex0 <= px <= ex1 and ey0 <= py <= ey1:
                return True
    return False


def _is_corridor_escape_ok(state, heading, in_bounds):
    """True when `in_bounds` approves cross-zone/river emergency escape along `heading`."""
    if in_bounds is None:
        return False
    fn = getattr(in_bounds, 'corridor_escape_fn', None)
    return bool(fn is not None and fn(state, heading))


def _pick_boundary_slide_heading(state, current_heading, in_bounds, *,
                                 heading_fn=None, anchor_heading=None,
                                 max_turn=math.pi / 2,
                                 allow_soft_continue=False):
    """Choose an open escape heading within `+-max_turn` (<= 90 deg) of `current_heading`.

    When fleeing in combat and touching a soft `in_bounds` boundary, prefers a tangent
    heading (deflected <= 90 deg from the current flee direction AND `anchor_heading` so
    multi-slide chains never accumulate into a >90 deg U-turn) that re-enters `in_bounds`
    along an open runway while avoiding fatal hard dangers (rivers/elites/exclusions).
    If no in-bounds tangent exists and `allow_soft_continue=True`, prioritizes survival
    over the soft boundary by continuing along the straightest non-hard-danger heading <= 90 deg.
    Returns `(heading, mode)` where `mode` is `'in_bounds_tangent'`, `'soft_escape_continue'`,
    or `(None, None)` if every <= 90 deg path leads into hard danger / OOB divergence.
    """
    if in_bounds is None:
        return None, None
    x, y = state['pos_x'], state['pos_y']
    xy_ratio = zone_xy_ratio(state.get('zone_hash'))
    base = current_heading % math.tau
    anchor = (anchor_heading % math.tau) if anchor_heading is not None else None

    raw_candidates = []
    for delta in (0.0, 0.25, -0.25, 0.50, -0.50, 0.75, -0.75, 1.00, -1.00,
                  1.25, -1.25, 1.45, -1.45, max_turn, -max_turn):
        if abs(delta) <= max_turn + 1e-9:
            raw_candidates.append((base + delta) % math.tau)
    if heading_fn is not None:
        directed = heading_fn(state)
        if directed is not None:
            raw_candidates.append(clamp_escape_heading(directed, base, max_turn=max_turn))
    box = getattr(in_bounds, 'bounds_box', None)
    if box is not None and len(box) == 4:
        x0, x1, y0, y1 = box
        edge_tangents = []
        if x <= x0 + 0.006:
            edge_tangents.extend((math.pi, math.pi + 0.16, 0.0, math.tau - 0.16))
        if x >= x1 - 0.006:
            edge_tangents.extend((math.pi, math.pi - 0.16, 0.0, 0.16))
        if y <= y0 + 0.006:
            edge_tangents.extend((math.pi / 2, math.pi / 2 + 0.16, 1.5 * math.pi, 1.5 * math.pi - 0.16))
        if y >= y1 - 0.006:
            edge_tangents.extend((math.pi / 2, math.pi / 2 - 0.16, 1.5 * math.pi, 1.5 * math.pi + 0.16))
        for cand in edge_tangents:
            if abs(angle_error(cand % math.tau, base)) <= max_turn + 1e-9:
                raw_candidates.append(cand % math.tau)

    candidates = []
    for cand in raw_candidates:
        if all(abs(angle_error(cand, seen)) > 0.02 for seen in candidates):
            candidates.append(cand)

    probe_dists = (0.004, 0.008, 0.014, 0.022, 0.032)
    in_bounds_best = None
    soft_best = None
    for cand in candidates:
        turn_cost = abs(angle_error(cand, base))
        if turn_cost > max_turn + 1e-6:
            continue
        if anchor is not None and abs(angle_error(cand, anchor)) > max_turn + 1e-6:
            continue
        vx, vy = forward_vector(cand, xy_ratio)
        hits_hard = False
        in_count = 0
        first_in = False
        mid_probe = None
        for idx, d in enumerate(probe_dists):
            probe = dict(state, pos_x=x + vx * d, pos_y=y + vy * d)
            if _is_hard_danger(probe, in_bounds):
                hits_hard = True
                break
            if in_bounds(probe):
                in_count += 1
                if idx == 0:
                    first_in = True
            if idx == 2:
                mid_probe = probe
        if hits_hard:
            continue
        if in_count >= 2 or (in_count >= 1 and first_in):
            score = (in_count, -turn_cost)
            if in_bounds_best is None or score > in_bounds_best[0]:
                in_bounds_best = (score, cand)
        elif allow_soft_continue:
            # Escape-first past a soft boundary (strictly clear of hard dangers):
            # prefer minimal deflection from current flee direction over hugging the soft edge!
            dist_mid = _distance_to_bounds(mid_probe, in_bounds) if mid_probe is not None else 0.0
            if dist_mid is None:
                dist_mid = 1.0
            score = (-round(turn_cost, 4), -round(dist_mid, 5))
            if soft_best is None or score > soft_best[0]:
                soft_best = (score, cand)

    if in_bounds_best is not None:
        return in_bounds_best[1], 'in_bounds_tangent'
    if soft_best is not None:
        return soft_best[1], 'soft_escape_continue'
    return None, None


def _normalize_escape_paths_world(escape_paths):
    """Normalize optional `escape_paths` into `tuple[(name, tuple[(wx, wy, wz_or_None), ...])]`.

    Supports both local format `{'name': ..., 'waypoints_world': [[x, y, z], ...]}` and
    3D route library format `{'name': ..., 'waypoints': [{'xyz': [x, y, z]}, ...]}` as well
    as raw coordinate lists. Paths with fewer than 2 finite waypoints are skipped.
    """
    if not escape_paths or not isinstance(escape_paths, (list, tuple)):
        return ()
    out = []
    for idx, entry in enumerate(escape_paths):
        if isinstance(entry, dict):
            name = str(entry.get('name') or f'escape_path_{idx + 1}').strip() or f'escape_path_{idx + 1}'
            raw_wps = entry.get('waypoints_world')
            if not raw_wps:
                raw_wps = entry.get('waypoints')
        elif isinstance(entry, (list, tuple)):
            name = f'escape_path_{idx + 1}'
            raw_wps = entry
        else:
            continue
        if not isinstance(raw_wps, (list, tuple)):
            continue
        pts = []
        for item in raw_wps:
            raw = item.get('xyz') if isinstance(item, dict) else item
            if not isinstance(raw, (list, tuple)) or len(raw) < 2:
                continue
            wx, wy = float(raw[0]), float(raw[1])
            if not (math.isfinite(wx) and math.isfinite(wy)):
                continue
            if (len(raw) >= 3
                    and isinstance(raw[2], (int, float))
                    and not isinstance(raw[2], bool)
                    and math.isfinite(raw[2])):
                pts.append((wx, wy, float(raw[2])))
            else:
                pts.append((wx, wy, None))
        if len(pts) >= 2:
            out.append((name, tuple(pts)))
    return tuple(out)


def _max_uphill_slope_deg(world_pts):
    """Return max uphill slope in degrees across consecutive 3D points (or None if <2 Z points)."""
    best = None
    for a, b in zip(world_pts[:-1], world_pts[1:]):
        if len(a) < 3 or len(b) < 3 or a[2] is None or b[2] is None:
            continue
        dz = float(b[2]) - float(a[2])
        dxy = math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
        slope = 0.0 if dz <= 0.0 else (90.0 if dxy <= 1e-6 else math.degrees(math.atan2(dz, dxy)))
        if best is None or slope > best:
            best = slope
    return round(best, 2) if best is not None else None


def _build_retreat_waypoint_tracker(state, raw_wps, *, cur_zone, eff_reach_yd, base_heading_fn=None,
                                    in_bounds=None, skip_first_if_close=True):
    """Build monotonic waypoint tracker + heading_fn from a sequence of world waypoints."""
    xy_r = zone_xy_ratio(cur_zone)
    start_norm = xy(state)
    min_lead_norm = yards_to_norm_radius(2.0, cur_zone)
    wps_norm = []
    wps_world = []
    for wp in raw_wps:
        if not isinstance(wp, (list, tuple)) or len(wp) < 2:
            continue
        wx, wy = float(wp[0]), float(wp[1])
        if not (math.isfinite(wx) and math.isfinite(wy)):
            continue
        pt_norm = world_to_zone_norm(wx, wy, cur_zone)
        if (skip_first_if_close and not wps_norm
                and world_dist(start_norm, pt_norm, xy_r) <= min_lead_norm
                and len(raw_wps) > 1):
            continue
        if in_bounds is not None and _is_hard_danger(dict(state, pos_x=pt_norm[0], pos_y=pt_norm[1]), in_bounds):
            return None, None, None, 'waypoint_in_hard_danger'
        if wps_world and math.hypot(wx - wps_world[-1][0], wy - wps_world[-1][1]) <= 0.5:
            continue
        wps_norm.append(pt_norm)
        if len(wp) >= 3 and wp[2] is not None and math.isfinite(float(wp[2])):
            wps_world.append([round(wx, 2), round(wy, 2), round(float(wp[2]), 2)])
        else:
            wps_world.append([round(wx, 2), round(wy, 2)])

    if not wps_norm:
        return None, None, None, 'empty_waypoints'

    reach_norm = yards_to_norm_radius(eff_reach_yd, cur_zone)
    tracker = dict(
        idx=0,
        wps_norm=tuple(wps_norm),
        wps_world=tuple(wps_world),
        reach_norm=reach_norm,
        zone=cur_zone,
        xy_ratio=xy_r,
    )

    def _advance_tracker(cur_s):
        pos = xy(cur_s)
        wps = tracker['wps_norm']
        idx = tracker['idx']
        while idx < len(wps):
            if world_dist(pos, wps[idx], xy_r) <= reach_norm:
                idx += 1
                continue
            if idx + 1 < len(wps):
                vx = (wps[idx + 1][0] - wps[idx][0]) / xy_r
                vy = wps[idx + 1][1] - wps[idx][1]
                rx = (pos[0] - wps[idx][0]) / xy_r
                ry = pos[1] - wps[idx][1]
                seg_d = math.hypot(vx, vy)
                if seg_d > 1e-9 and (rx * vx + ry * vy) >= 0.0 and world_dist(pos, wps[idx + 1], xy_r) < seg_d:
                    idx += 1
                    continue
            break
        tracker['idx'] = idx
        return pos, idx

    def nav3d_heading_fn(cur_s):
        pos, idx = _advance_tracker(cur_s)
        wps = tracker['wps_norm']
        if idx < len(wps):
            return heading_to(pos, wps[idx], xy_r)
        if base_heading_fn is not None:
            return base_heading_fn(cur_s)
        return None

    def nav3d_active_heading(cur_s):
        pos, idx = _advance_tracker(cur_s)
        wps = tracker['wps_norm']
        if idx < len(wps):
            return heading_to(pos, wps[idx], xy_r)
        return None

    tracker['active_heading_fn'] = nav3d_active_heading
    tracker['advance_fn'] = _advance_tracker
    return nav3d_heading_fn, wps_world, tracker, 'ok'


def _plan_escape_paths_3d(state, *, nav3d, escape_paths, base_heading_fn=None,
                          in_bounds=None, timeout_s=0.30, max_slope_deg=44.0,
                          reach_yd=7.0,
                          max_entry_dist_yd=None,
                          fallback_2d_max_dist_yd=None,
                          fallback_2d_max_turn_deg=None,
                          near_rail_dist_yd=18.0,
                          retreat_config=None):
    """Generic nearest-rail 3D obstacle-avoiding entry + monotonic retreat along `escape_paths`.

    Runs all 3D lead-in queries inside a single daemon worker thread bounded by `timeout_s`
    so the main combat/retreat loop is never blocked. Enforces hard physical guardrails:
      1. Entry distance cap (`max_entry_dist_yd`, default 95 yd, overridable via `retreat_config`):
         refuses to backtrack into distant `escape_paths` (`reason='escape_path_entry_too_far'`).
      2. Safe 2D fallback cap: if 3D entry fails/times out, rejects long-range (`> 45 yd`) or
         steep reverse (`> 110 deg` when not near the rail) blind 2D cuts
         (`reason='escape_path_2d_fallback_unsafe'`).
    """
    t0 = time.perf_counter()
    cur_zone = state.get('zone_hash')
    paths = _normalize_escape_paths_world(escape_paths)
    if not paths or not cur_zone:
        return None, None, None

    eff_max_entry_dist_yd = float(
        max_entry_dist_yd
        if max_entry_dist_yd is not None
        else (
            getattr(retreat_config, 'escape_path_max_entry_dist_yd', 95.0)
            if retreat_config is not None
            else 95.0
        )
    )
    eff_2d_max_dist_yd = float(
        fallback_2d_max_dist_yd
        if fallback_2d_max_dist_yd is not None
        else (
            getattr(retreat_config, 'escape_path_2d_fallback_max_dist_yd', 45.0)
            if retreat_config is not None
            else 45.0
        )
    )
    eff_2d_max_turn_deg = float(
        fallback_2d_max_turn_deg
        if fallback_2d_max_turn_deg is not None
        else (
            getattr(retreat_config, 'escape_path_2d_fallback_max_turn_deg', 110.0)
            if retreat_config is not None
            else 110.0
        )
    )
    eff_near_rail_dist_yd = max(5.0, float(near_rail_dist_yd))

    start_wx, start_wy = zone_norm_to_world(state['pos_x'], state['pos_y'], cur_zone)
    eff_reach_yd = max(2.0, float(reach_yd))

    # If already within reach of the safe terminus of any escape path, avoid backtracking.
    nearest_end = min(
        ((math.hypot(pts[-1][0] - start_wx, pts[-1][1] - start_wy), p_name, pts[-1]) for p_name, pts in paths),
        key=lambda item: item[0],
    )
    if nearest_end[0] <= eff_reach_yd:
        end_pt = nearest_end[2]
        goal_out = (
            [round(end_pt[0], 2), round(end_pt[1], 2), round(end_pt[2], 2)]
            if end_pt[2] is not None
            else [round(end_pt[0], 2), round(end_pt[1], 2)]
        )
        return None, dict(
            attempted=False,
            used=False,
            reason='already_at_goal',
            escape_path_name=nearest_end[1],
            goal_world=goal_out,
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None

    # Gather safe candidate entry points (d_k, p_idx, k) across all escape paths.
    all_cands = []
    cand_map = {}
    per_path_best = {}
    for p_idx, (p_name, pts) in enumerate(paths):
        end_pt = pts[-1]
        d_end = math.hypot(end_pt[0] - start_wx, end_pt[1] - start_wy)
        # Skip rail if any waypoint after entry is hard danger; check per-waypoint safety below.
        for k, pt in enumerate(pts):
            d_k = math.hypot(pt[0] - start_wx, pt[1] - start_wy)
            # Avoid backtracking when already close to the safe terminus of this rail.
            if k < len(pts) - 1 and d_end <= 20.0 and math.hypot(pt[0] - end_pt[0], pt[1] - end_pt[1]) > d_end + 4.0:
                continue
            pt_norm = world_to_zone_norm(pt[0], pt[1], cur_zone)
            if in_bounds is not None and _is_hard_danger(dict(state, pos_x=pt_norm[0], pos_y=pt_norm[1]), in_bounds):
                continue
            item = (d_k, p_idx, k)
            all_cands.append(item)
            cand_map[(p_idx, k)] = item
            if p_idx not in per_path_best or d_k < per_path_best[p_idx][0]:
                per_path_best[p_idx] = item

    if not all_cands:
        return None, dict(
            attempted=False,
            used=False,
            reason='no_safe_escape_candidate',
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None

    all_cands.sort(key=lambda item: (item[0], item[1], -item[2]))
    nearest_d, nearest_p_idx, nearest_k = all_cands[0]
    xy_r = zone_xy_ratio(cur_zone)
    start_norm = xy(state)
    nearest_entry_pt = paths[nearest_p_idx][1][nearest_k]
    nearest_entry_norm = world_to_zone_norm(nearest_entry_pt[0], nearest_entry_pt[1], cur_zone)
    nearest_entry_heading = heading_to(start_norm, nearest_entry_norm, xy_r)

    # Hard physical guardrail #1: refuse to pull player back to distant escape_paths (> max_entry_dist_yd).
    if eff_max_entry_dist_yd > 0.0 and nearest_d > eff_max_entry_dist_yd:
        return None, dict(
            attempted=False,
            used=False,
            reason='escape_path_entry_too_far',
            escape_path_name=paths[nearest_p_idx][0],
            entry_index=int(nearest_k),
            nearest_entry_dist_yd=round(nearest_d, 2),
            max_entry_dist_yd=round(eff_max_entry_dist_yd, 2),
            nearest_entry_heading=round(nearest_entry_heading, 4),
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None

    if eff_max_entry_dist_yd > 0.0:
        all_cands = [item for item in all_cands if item[0] <= eff_max_entry_dist_yd]
        cand_map = {(item[1], item[2]): item for item in all_cands}
        per_path_best = {}
        for item in all_cands:
            if item[1] not in per_path_best or item[0] < per_path_best[item[1]][0]:
                per_path_best[item[1]] = item
    ordered_cands = []
    seen_pairs = set()

    def _push_cand(p_idx, k):
        pair = (p_idx, k)
        if pair in cand_map and pair not in seen_pairs:
            seen_pairs.add(pair)
            ordered_cands.append(cand_map[pair])

    _, p0, k0 = all_cands[0]
    _push_cand(p0, k0)
    _push_cand(p0, k0 + 1)
    for other_item in sorted(
        (item for pid, item in per_path_best.items() if pid != p0),
        key=lambda item: item[0],
    ):
        _push_cand(other_item[1], other_item[2])
        _push_cand(other_item[1], other_item[2] + 1)
    for item in all_cands:
        _push_cand(item[1], item[2])
        if len(ordered_cands) >= 6:
            break

    # Fast path: already within 5 yd of nearest rail waypoint E_k -> directly follow rail monotonically.
    d0 = all_cands[0][0]
    if d0 <= 5.0:
        p_name, pts = paths[p0]
        rail_wps = list(pts[k0 + 1:]) if (k0 + 1 < len(pts)) else [pts[k0]]
        fn, wps_world, tracker, tr_why = _build_retreat_waypoint_tracker(
            state,
            rail_wps,
            cur_zone=cur_zone,
            eff_reach_yd=eff_reach_yd,
            base_heading_fn=base_heading_fn,
            in_bounds=in_bounds,
            skip_first_if_close=True,
        )
        if fn is not None:
            end_pt = pts[-1]
            goal_out = (
                [round(end_pt[0], 2), round(end_pt[1], 2), round(end_pt[2], 2)]
                if end_pt[2] is not None
                else [round(end_pt[0], 2), round(end_pt[1], 2)]
            )
            info = dict(
                attempted=True,
                used=True,
                reason='escape_path',
                escape_path_name=p_name,
                entry_index=int(k0),
                entry_mode='on_rail',
                lead_in_3d=False,
                goal_world=goal_out,
                waypoints_world=wps_world,
                waypoint_count=len(wps_world),
                max_slope_deg=_max_uphill_slope_deg(list(pts[k0:])),
                exclusion_hits=0,
                plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                waypoints_reached=0,
            )
            return fn, info, tracker

    # Otherwise, attempt bounded 3D obstacle-avoiding rail entry inside a single worker thread.
    nav3d_avail = False
    if nav3d is not None:
        try:
            nav3d_avail = bool(nav3d.available()) if hasattr(nav3d, 'available') else True
        except Exception:
            nav3d_avail = False

    map_id = zone_map_id(cur_zone)
    raw_start_z = state.get('pos_z')
    start_z = (
        float(raw_start_z)
        if isinstance(raw_start_z, (int, float)) and not isinstance(raw_start_z, bool) and math.isfinite(raw_start_z) and raw_start_z != 0.0
        else None
    )
    eff_timeout_s = max(0.02, float(timeout_s))
    use_query_timeout = False
    if nav3d_avail:
        try:
            sig = inspect.signature(nav3d.plan_path_world)
            if 'query_timeout' in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                use_query_timeout = True
        except (TypeError, ValueError):
            pass

    chosen = None
    last_fail_reason = 'unavailable' if not nav3d_avail else 'plan_failed'
    if nav3d_avail:
        box = {'chosen': None, 'last_reason': 'plan_failed', 'attempts': 0}
        timed_out = threading.Event()

        def _run_escape_entry():
            for d_k, p_idx, k in ordered_cands:
                if timed_out.is_set():
                    return
                rem = eff_timeout_s - (time.perf_counter() - t0)
                if rem <= 0.015:
                    box['last_reason'] = 'timeout'
                    return
                p_name, pts = paths[p_idx]
                entry_pt = pts[k]
                if d_k <= 5.0:
                    rail_wps = list(pts[k + 1:]) if (k + 1 < len(pts)) else [entry_pt]
                    box['chosen'] = dict(
                        p_idx=p_idx,
                        p_name=p_name,
                        entry_idx=k,
                        entry_mode='on_rail',
                        lead_in_3d=False,
                        combined=rail_wps,
                        max_slope_deg=_max_uphill_slope_deg(list(pts[k:])),
                        exclusion_hits=0,
                    )
                    return
                eff_entry_z = entry_pt[2]
                if eff_entry_z is None and hasattr(nav3d, 'estimate_ground_z'):
                    base_hints = getattr(nav3d, 'DEFAULT_Z_HINTS', None)
                    if not isinstance(base_hints, (tuple, list)):
                        base_hints = (35.0, 20.0, 10.0, 45.0, 65.0)
                    z_hints = ((start_z,) + tuple(base_hints)) if start_z is not None else tuple(base_hints)
                    try:
                        est_gz = nav3d.estimate_ground_z(
                            entry_pt[0], entry_pt[1], map_id=map_id, z_hints=z_hints, thorough=True,
                        )
                    except Exception:
                        est_gz = None
                    if isinstance(est_gz, (int, float)) and not isinstance(est_gz, bool) and math.isfinite(est_gz):
                        eff_entry_z = float(est_gz)
                if eff_entry_z is None:
                    eff_entry_z = start_z if start_z is not None else 0.0
                eff_start_z = start_z if start_z is not None else eff_entry_z
                if timed_out.is_set():
                    return
                rem = eff_timeout_s - (time.perf_counter() - t0)
                if rem <= 0.015:
                    box['last_reason'] = 'timeout'
                    return
                run_kwargs = dict(
                    map_id=map_id,
                    max_slope_deg=float(max_slope_deg),
                    allow_lateral_bypass=False,
                )
                if use_query_timeout:
                    run_kwargs['query_timeout'] = max(0.02, rem)
                box['attempts'] += 1
                try:
                    plan = nav3d.plan_path_world(
                        (start_wx, start_wy, eff_start_z),
                        (entry_pt[0], entry_pt[1], eff_entry_z),
                        **run_kwargs,
                    )
                except Exception as exc:
                    box['last_reason'] = f'error:{exc}'
                    continue
                raw_lead = plan.get('waypoints_world') if isinstance(plan, dict) else None
                if (not isinstance(plan, dict)
                        or plan.get('ok') is not True
                        or plan.get('slope_ok', True) is not True
                        or not isinstance(raw_lead, (list, tuple))
                        or len(raw_lead) < 2):
                    box['last_reason'] = (
                        plan.get('reason') if isinstance(plan, dict) and plan.get('reason') else 'plan_failed'
                    )
                    continue
                lead_wps = list(raw_lead[1:])
                # Ensure lead-in waypoints avoid hard danger boxes before accepting.
                bad_lead = False
                if in_bounds is not None:
                    for wp in lead_wps:
                        if not isinstance(wp, (list, tuple)) or len(wp) < 2:
                            continue
                        w_norm = world_to_zone_norm(float(wp[0]), float(wp[1]), cur_zone)
                        if _is_hard_danger(dict(state, pos_x=w_norm[0], pos_y=w_norm[1]), in_bounds):
                            bad_lead = True
                            break
                if bad_lead:
                    box['last_reason'] = 'waypoint_in_hard_danger'
                    continue
                rail_tail = list(pts[k + 1:])
                combined = lead_wps + rail_tail
                lead_slope = plan.get('max_slope_deg')
                rail_slope = _max_uphill_slope_deg([lead_wps[-1]] + rail_tail) if rail_tail else None
                eff_slope = lead_slope
                if rail_slope is not None and (eff_slope is None or rail_slope > eff_slope):
                    eff_slope = rail_slope
                box['chosen'] = dict(
                    p_idx=p_idx,
                    p_name=p_name,
                    entry_idx=k,
                    entry_mode='nav3d_lead_in',
                    lead_in_3d=True,
                    lead_in_count=len(lead_wps),
                    combined=combined,
                    max_slope_deg=eff_slope,
                    exclusion_hits=plan.get('exclusion_hits', 0),
                )
                return

        worker = threading.Thread(target=_run_escape_entry, daemon=True)
        worker.start()
        worker.join(timeout=eff_timeout_s)
        if worker.is_alive():
            timed_out.set()
            last_fail_reason = 'timeout'
        else:
            chosen = box['chosen']
            last_fail_reason = box['last_reason']

    plan_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if chosen is not None:
        pts = paths[chosen['p_idx']][1]
        fn, wps_world, tracker, _tr_why = _build_retreat_waypoint_tracker(
            state,
            chosen['combined'],
            cur_zone=cur_zone,
            eff_reach_yd=eff_reach_yd,
            base_heading_fn=base_heading_fn,
            in_bounds=in_bounds,
            skip_first_if_close=True,
        )
        if fn is not None:
            end_pt = pts[-1]
            goal_out = (
                [round(end_pt[0], 2), round(end_pt[1], 2), round(end_pt[2], 2)]
                if end_pt[2] is not None
                else [round(end_pt[0], 2), round(end_pt[1], 2)]
            )
            info = dict(
                attempted=True,
                used=True,
                reason='escape_path',
                escape_path_name=chosen['p_name'],
                entry_index=int(chosen['entry_idx']),
                entry_mode=chosen['entry_mode'],
                lead_in_3d=bool(chosen['lead_in_3d']),
                lead_in_count=int(chosen.get('lead_in_count', 0)),
                goal_world=goal_out,
                waypoints_world=wps_world,
                waypoint_count=len(wps_world),
                max_slope_deg=chosen.get('max_slope_deg'),
                exclusion_hits=chosen.get('exclusion_hits', 0),
                plan_ms=plan_ms,
                waypoints_reached=0,
            )
            return fn, info, tracker

    # Hard physical guardrail #2: if 3D lead-in fails/times out, allow 2D rail fallback ONLY
    # for short, non-reversing entries; never blindly U-turn (> 110 deg when off-rail) or cut > 45 yd in 2D.
    raw_facing = state.get('facing')
    cur_facing = (
        float(raw_facing) % math.tau
        if isinstance(raw_facing, (int, float)) and not isinstance(raw_facing, bool) and math.isfinite(raw_facing)
        else None
    )
    max_2d_turn_rad = math.radians(eff_2d_max_turn_deg)
    rejected_2d = []
    for d_k, p_idx, k in ordered_cands:
        p_name, pts = paths[p_idx]
        start_k = (k + 1) if (d_k <= 5.0 and k + 1 < len(pts)) else k
        target_pt = pts[start_k]
        if d_k > eff_2d_max_dist_yd:
            rejected_2d.append(dict(
                escape_path_name=p_name,
                entry_index=int(k),
                dist_yd=round(d_k, 2),
                why='dist_exceeds_2d_limit',
            ))
            continue
        if cur_facing is not None and d_k > eff_near_rail_dist_yd:
            target_norm = world_to_zone_norm(target_pt[0], target_pt[1], cur_zone)
            entry_h = heading_to(start_norm, target_norm, xy_r)
            turn_rad = abs(angle_error(entry_h, cur_facing))
            if turn_rad > max_2d_turn_rad:
                rejected_2d.append(dict(
                    escape_path_name=p_name,
                    entry_index=int(k),
                    dist_yd=round(d_k, 2),
                    turn_deg=round(math.degrees(turn_rad), 1),
                    why='reverse_turn_exceeds_2d_limit',
                ))
                continue
        rail_wps = list(pts[start_k:])
        fn, wps_world, tracker, _tr_why = _build_retreat_waypoint_tracker(
            state,
            rail_wps,
            cur_zone=cur_zone,
            eff_reach_yd=eff_reach_yd,
            base_heading_fn=base_heading_fn,
            in_bounds=in_bounds,
            skip_first_if_close=True,
        )
        if fn is not None:
            end_pt = pts[-1]
            goal_out = (
                [round(end_pt[0], 2), round(end_pt[1], 2), round(end_pt[2], 2)]
                if end_pt[2] is not None
                else [round(end_pt[0], 2), round(end_pt[1], 2)]
            )
            info = dict(
                attempted=True,
                used=True,
                reason='escape_path_2d_fallback',
                escape_path_name=p_name,
                entry_index=int(k),
                entry_mode='2d_fallback',
                lead_in_3d=False,
                fallback_reason=last_fail_reason,
                goal_world=goal_out,
                waypoints_world=wps_world,
                waypoint_count=len(wps_world),
                max_slope_deg=_max_uphill_slope_deg(list(pts[k:])),
                exclusion_hits=0,
                plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                waypoints_reached=0,
            )
            return fn, info, tracker

    if rejected_2d:
        return None, dict(
            attempted=True,
            used=False,
            reason='escape_path_2d_fallback_unsafe',
            fallback_reason=last_fail_reason,
            fallback_2d_max_dist_yd=round(eff_2d_max_dist_yd, 2),
            fallback_2d_max_turn_deg=round(eff_2d_max_turn_deg, 1),
            rejected_candidates=rejected_2d,
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None

    return None, dict(
        attempted=True,
        used=False,
        reason=last_fail_reason,
        plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
    ), None


def _plan_retreat_3d_path(state, *, nav3d, retreat_goal_world, base_heading_fn=None,
                          in_bounds=None, timeout_s=0.30, max_slope_deg=44.0,
                          reach_yd=7.0, escape_paths=None, retreat_config=None):
    """Bounded single-call 3D Detour retreat planner with smooth 2D fallback.

    When `escape_paths` is supplied (optional; default None preserves 100% legacy behavior),
    plans a nearest-rail 3D obstacle-avoiding entry + monotonic rail-following retreat
    within `timeout_s`, enforcing entry-distance and safe-2D-fallback physical guardrails.
    Otherwise runs at most one fast `nav3d.plan_path_world(..., allow_lateral_bypass=False)`
    call bounded by `timeout_s` (target < 0.3s).
    """
    if escape_paths:
        fn, info, tracker = _plan_escape_paths_3d(
            state,
            nav3d=nav3d,
            escape_paths=escape_paths,
            base_heading_fn=base_heading_fn,
            in_bounds=in_bounds,
            timeout_s=timeout_s,
            max_slope_deg=max_slope_deg,
            reach_yd=reach_yd,
            retreat_config=retreat_config,
        )
        if fn is not None:
            return fn, info, tracker
        if info is not None:
            ep_reason = info.get('reason')
            if ep_reason != 'escape_path_entry_too_far':
                return fn, info, tracker
            # Escape paths were rejected as too far away (> max_entry_dist_yd).
            # Only allow falling through to 3D `retreat_goal_world` if that goal is itself
            # nearby and does not force a steep reverse U-turn back into the mob zone.
            cur_z = state.get('zone_hash')
            allow_goal_3d = False
            if nav3d is not None and retreat_goal_world is not None and cur_z:
                try:
                    g_raw = retreat_goal_world(state) if callable(retreat_goal_world) else retreat_goal_world
                except Exception:
                    g_raw = None
                if g_raw and len(g_raw) >= 2:
                    s_wx, s_wy = zone_norm_to_world(state['pos_x'], state['pos_y'], cur_z)
                    g_dist = math.hypot(float(g_raw[0]) - s_wx, float(g_raw[1]) - s_wy)
                    eff_cap = float(info.get('max_entry_dist_yd') or 95.0)
                    raw_f = state.get('facing')
                    if g_dist <= eff_cap:
                        if isinstance(raw_f, (int, float)) and not isinstance(raw_f, bool) and math.isfinite(raw_f):
                            g_norm = world_to_zone_norm(float(g_raw[0]), float(g_raw[1]), cur_z)
                            g_h = heading_to(xy(state), g_norm, zone_xy_ratio(cur_z))
                            max_turn = math.radians(
                                float(getattr(retreat_config, 'escape_path_2d_fallback_max_turn_deg', 110.0))
                                if retreat_config is not None else 110.0
                            )
                            allow_goal_3d = abs(angle_error(g_h, float(raw_f) % math.tau)) <= max_turn
                        else:
                            allow_goal_3d = True
            if not allow_goal_3d:
                return None, info, None
    t0 = time.perf_counter()
    cur_zone = state.get('zone_hash')
    if nav3d is None or retreat_goal_world is None or not cur_zone:
        return None, None, None
    try:
        goal_raw = retreat_goal_world(state) if callable(retreat_goal_world) else retreat_goal_world
    except Exception as exc:
        return None, dict(
            attempted=False, used=False, reason='goal_error',
            error=str(exc), plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None
    if not goal_raw or len(goal_raw) < 2:
        return None, dict(
            attempted=False, used=False, reason='no_goal',
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None
    try:
        avail = nav3d.available() if hasattr(nav3d, 'available') else True
    except Exception:
        avail = False
    if not avail:
        return None, dict(
            attempted=False, used=False, reason='unavailable',
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None

    start_wx, start_wy = zone_norm_to_world(state['pos_x'], state['pos_y'], cur_zone)
    goal_wx, goal_wy = float(goal_raw[0]), float(goal_raw[1])
    eff_reach_yd = max(2.0, float(reach_yd))
    if math.hypot(goal_wx - start_wx, goal_wy - start_wy) <= eff_reach_yd:
        return None, dict(
            attempted=False, used=False, reason='already_at_goal',
            goal_world=[round(goal_wx, 2), round(goal_wy, 2)],
            plan_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        ), None

    map_id = zone_map_id(cur_zone)
    raw_goal_z = goal_raw[2] if len(goal_raw) >= 3 else None
    goal_z = (
        float(raw_goal_z)
        if isinstance(raw_goal_z, (int, float)) and not isinstance(raw_goal_z, bool) and math.isfinite(raw_goal_z)
        else None
    )
    raw_start_z = state.get('pos_z')
    start_z = (
        float(raw_start_z)
        if isinstance(raw_start_z, (int, float)) and not isinstance(raw_start_z, bool) and math.isfinite(raw_start_z) and raw_start_z != 0.0
        else None
    )
    need_goal_ground_z = (
        goal_z is None
        or (goal_z == 0.0 and (start_z is None or abs(start_z - goal_z) > 12.0))
    )

    eff_timeout_s = max(0.02, float(timeout_s))
    call_kwargs = dict(
        map_id=map_id,
        max_slope_deg=float(max_slope_deg),
        allow_lateral_bypass=False,
    )
    use_query_timeout = False
    try:
        sig = inspect.signature(nav3d.plan_path_world)
        if 'query_timeout' in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            use_query_timeout = True
    except (TypeError, ValueError):
        pass

    box = {'plan': None, 'error': None, 'goal_z': goal_z}
    timed_out = threading.Event()

    def _run_plan():
        try:
            eff_start_z = start_z
            eff_goal_z = goal_z
            if need_goal_ground_z and hasattr(nav3d, 'estimate_ground_z'):
                base_hints = getattr(nav3d, 'DEFAULT_Z_HINTS', None)
                if not isinstance(base_hints, (tuple, list)):
                    base_hints = (35.0, 20.0, 10.0, 45.0, 65.0)
                z_hints = ((eff_start_z,) + tuple(base_hints)) if eff_start_z is not None else tuple(base_hints)
                try:
                    est_gz = nav3d.estimate_ground_z(
                        goal_wx,
                        goal_wy,
                        map_id=map_id,
                        z_hints=z_hints,
                        thorough=True,
                    )
                except Exception:
                    est_gz = None
                if isinstance(est_gz, (int, float)) and not isinstance(est_gz, bool) and math.isfinite(est_gz):
                    eff_goal_z = float(est_gz)
            if eff_goal_z is None or (eff_goal_z == 0.0 and eff_start_z is not None and abs(eff_start_z - eff_goal_z) > 12.0):
                eff_goal_z = eff_start_z if eff_start_z is not None else 0.0
            if eff_start_z is None:
                eff_start_z = eff_goal_z
            box['goal_z'] = eff_goal_z
            if timed_out.is_set():
                return
            run_kwargs = dict(call_kwargs)
            if use_query_timeout:
                run_kwargs['query_timeout'] = max(0.02, eff_timeout_s - (time.perf_counter() - t0))
            box['plan'] = nav3d.plan_path_world(
                (start_wx, start_wy, eff_start_z),
                (goal_wx, goal_wy, eff_goal_z),
                **run_kwargs,
            )
        except Exception as exc:
            box['error'] = exc

    worker = threading.Thread(target=_run_plan, daemon=True)
    worker.start()
    worker.join(timeout=eff_timeout_s)
    plan_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    resolved_goal_z = box.get('goal_z')
    goal_world_out = (
        [round(goal_wx, 2), round(goal_wy, 2), round(float(resolved_goal_z), 2)]
        if isinstance(resolved_goal_z, (int, float)) and not isinstance(resolved_goal_z, bool) and math.isfinite(resolved_goal_z)
        else [round(goal_wx, 2), round(goal_wy, 2)]
    )
    if worker.is_alive():
        timed_out.set()
        return None, dict(
            attempted=True, used=False, reason='timeout',
            goal_world=goal_world_out,
            plan_ms=plan_ms,
        ), None
    if box['error'] is not None:
        return None, dict(
            attempted=True, used=False, reason='error',
            error=str(box['error']),
            goal_world=goal_world_out,
            plan_ms=plan_ms,
        ), None

    plan = box['plan']
    raw_wps = plan.get('waypoints_world') if isinstance(plan, dict) else None
    if (not isinstance(plan, dict)
            or plan.get('ok') is not True
            or plan.get('slope_ok', True) is not True
            or not isinstance(raw_wps, (list, tuple))
            or len(raw_wps) < 2):
        return None, dict(
            attempted=True, used=False,
            reason=(plan.get('reason') if isinstance(plan, dict) and plan.get('reason') else 'plan_failed'),
            goal_world=goal_world_out,
            max_slope_deg=(plan.get('max_slope_deg') if isinstance(plan, dict) else None),
            exclusion_hits=(plan.get('exclusion_hits') if isinstance(plan, dict) else None),
            plan_ms=plan_ms,
        ), None

    xy_r = zone_xy_ratio(cur_zone)
    start_norm = xy(state)
    min_lead_norm = yards_to_norm_radius(2.0, cur_zone)
    wps_norm = []
    wps_world = []
    for wp in raw_wps[1:]:
        if not isinstance(wp, (list, tuple)) or len(wp) < 2:
            continue
        wx, wy = float(wp[0]), float(wp[1])
        if not (math.isfinite(wx) and math.isfinite(wy)):
            continue
        pt_norm = world_to_zone_norm(wx, wy, cur_zone)
        if not wps_norm and world_dist(start_norm, pt_norm, xy_r) <= min_lead_norm and len(raw_wps) > 2:
            continue
        if in_bounds is not None and _is_hard_danger(dict(state, pos_x=pt_norm[0], pos_y=pt_norm[1]), in_bounds):
            return None, dict(
                attempted=True, used=False, reason='waypoint_in_hard_danger',
                goal_world=goal_world_out,
                plan_ms=plan_ms,
            ), None
        wps_norm.append(pt_norm)
        wps_world.append([round(wx, 2), round(wy, 2), round(float(wp[2]), 2)] if len(wp) >= 3 else [round(wx, 2), round(wy, 2)])

    if not wps_norm:
        return None, dict(
            attempted=True, used=False, reason='empty_waypoints',
            goal_world=goal_world_out,
            plan_ms=plan_ms,
        ), None

    reach_norm = yards_to_norm_radius(eff_reach_yd, cur_zone)
    tracker = dict(
        idx=0,
        wps_norm=tuple(wps_norm),
        wps_world=tuple(wps_world),
        reach_norm=reach_norm,
        zone=cur_zone,
        xy_ratio=xy_r,
    )

    def _advance_tracker(cur_s):
        pos = xy(cur_s)
        wps = tracker['wps_norm']
        idx = tracker['idx']
        while idx < len(wps):
            if world_dist(pos, wps[idx], xy_r) <= reach_norm:
                idx += 1
                continue
            if idx + 1 < len(wps):
                vx = (wps[idx + 1][0] - wps[idx][0]) / xy_r
                vy = wps[idx + 1][1] - wps[idx][1]
                rx = (pos[0] - wps[idx][0]) / xy_r
                ry = pos[1] - wps[idx][1]
                seg_d = math.hypot(vx, vy)
                if seg_d > 1e-9 and (rx * vx + ry * vy) >= 0.0 and world_dist(pos, wps[idx + 1], xy_r) < seg_d:
                    idx += 1
                    continue
            break
        tracker['idx'] = idx
        return pos, idx

    def nav3d_heading_fn(cur_s):
        pos, idx = _advance_tracker(cur_s)
        wps = tracker['wps_norm']
        if idx < len(wps):
            return heading_to(pos, wps[idx], xy_r)
        if base_heading_fn is not None:
            return base_heading_fn(cur_s)
        return None

    def nav3d_active_heading(cur_s):
        pos, idx = _advance_tracker(cur_s)
        wps = tracker['wps_norm']
        if idx < len(wps):
            return heading_to(pos, wps[idx], xy_r)
        return None

    tracker['active_heading_fn'] = nav3d_active_heading
    tracker['advance_fn'] = _advance_tracker
    info = dict(
        attempted=True,
        used=True,
        reason='ok',
        goal_world=goal_world_out,
        waypoints_world=wps_world,
        waypoint_count=len(wps_norm),
        max_slope_deg=plan.get('max_slope_deg'),
        exclusion_hits=plan.get('exclusion_hits', 0),
        plan_ms=plan_ms,
        waypoints_reached=0,
    )
    return nav3d_heading_fn, info, tracker


def retreat_with_nova(state, *, read, send, running, nova_tracker=None,
                      blink_tracker=None, escape_pipeline=None,
                      ice_barrier_tracker=None, mana_shield_tracker=None,
                      session_cooldowns=None,
                      heading_fn=None, in_bounds=None, allow_nova=None,
                      nova_require_close=True,
                      cleared_trail=None, avoid_forward_facing=None,
                      retreat_attempt=0,
                      prev_escape_heading=None, max_turn_rad=None,
                      action_bar=None, max_run_s=None, reentry_grace_s=4.0,
                      shore_push_s=2.5, max_shore_push_s=12.0,
                      dry_land_speed=LAND_RUN_SPEED_MIN,
                      westfall_dry_x=WESTFALL_EAST_DRY_LAND_X,
                      cross_water_to_westfall=True,
                      retreat_config=None,
                      nav3d=None, retreat_goal_world=None,
                      escape_paths=None,
                      transit_forward_escape=False,
                      retreat_nav_timeout_s=0.30,
                      retreat_nav_waypoint_reach_yd=7.0,
                      clock=time.monotonic, sleep=time.sleep,
                      lease_type=TimedKey):
    """Single-turn forward escape driven by a pluggable `EscapePipeline` (`frost_nova`, `blink`, ...).

    Order of operations:
      1. If casting, cancel cast once via ESC (only when `casting=True` in-world).
      2. Run `'pre_turn'` escape modules (e.g. `frost_nova` when in melee range / took hit).
      3. Turn ONCE to `heading_fn(state)` (if provided) or opposite (`facing + pi`),
         clamped within `+-max_turn_rad` (default <= 90 deg) of `prev_escape_heading`.
      4. Run `'post_turn'` escape modules ONLY after escape heading alignment is confirmed
         (e.g. `blink` forward 20 yards along the safe escape heading; never blindly into
         pursuers or hard danger).
      5. Hold `W` continuously until `ForwardEscape` confirms >= 3 advancing out-of-combat
         frames over >= 2s, running `'while_running'` modules (reactive Nova / refreshed Blink /
         non-blocking Ice Barrier + low-HP Mana Shield refresh) and sliding along open
         tangents (<= 90 deg) on soft boundaries.
    """
    prev_retreating = None
    if cleared_trail is not None and hasattr(cleared_trail, 'retreating'):
        prev_retreating = bool(cleared_trail.retreating)
        cleared_trail.retreating = True
    try:
        return _retreat_with_nova_impl(
            state,
            read=read,
            send=send,
            running=running,
            nova_tracker=nova_tracker,
            blink_tracker=blink_tracker,
            escape_pipeline=escape_pipeline,
            ice_barrier_tracker=ice_barrier_tracker,
            mana_shield_tracker=mana_shield_tracker,
            session_cooldowns=session_cooldowns,
            heading_fn=heading_fn,
            in_bounds=in_bounds,
            allow_nova=allow_nova,
            nova_require_close=nova_require_close,
            cleared_trail=cleared_trail,
            avoid_forward_facing=avoid_forward_facing,
            retreat_attempt=retreat_attempt,
            prev_escape_heading=prev_escape_heading,
            max_turn_rad=max_turn_rad,
            action_bar=action_bar,
            max_run_s=max_run_s,
            reentry_grace_s=reentry_grace_s,
            shore_push_s=shore_push_s,
            max_shore_push_s=max_shore_push_s,
            dry_land_speed=dry_land_speed,
            westfall_dry_x=westfall_dry_x,
            cross_water_to_westfall=cross_water_to_westfall,
            retreat_config=retreat_config,
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            transit_forward_escape=transit_forward_escape,
            retreat_nav_timeout_s=retreat_nav_timeout_s,
            retreat_nav_waypoint_reach_yd=retreat_nav_waypoint_reach_yd,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
    finally:
        if cleared_trail is not None and prev_retreating is not None:
            cleared_trail.retreating = prev_retreating


def _retreat_with_nova_impl(state, *, read, send, running, nova_tracker=None,
                            blink_tracker=None, escape_pipeline=None,
                            ice_barrier_tracker=None, mana_shield_tracker=None,
                            session_cooldowns=None,
                            heading_fn=None, in_bounds=None, allow_nova=None,
                            nova_require_close=True,
                            cleared_trail=None, avoid_forward_facing=None,
                            retreat_attempt=0,
                            prev_escape_heading=None, max_turn_rad=None,
                            action_bar=None, max_run_s=None, reentry_grace_s=4.0,
                            shore_push_s=2.5, max_shore_push_s=12.0,
                            dry_land_speed=LAND_RUN_SPEED_MIN,
                            westfall_dry_x=WESTFALL_EAST_DRY_LAND_X,
                            cross_water_to_westfall=True,
                            retreat_config=None,
                            nav3d=None, retreat_goal_world=None,
                            escape_paths=None,
                            transit_forward_escape=False,
                            retreat_nav_timeout_s=0.30,
                            retreat_nav_waypoint_reach_yd=7.0,
                            clock=time.monotonic, sleep=time.sleep,
                            lease_type=TimedKey):
    r_cfg = retreat_config or RetreatPolicyConfig()
    eff_allow_nova = r_cfg.allow_nova if allow_nova is None else bool(allow_nova)
    if max_turn_rad is None:
        max_turn_rad = r_cfg.max_turn_rad
    max_run_s = r_cfg.max_run_s if max_run_s is None else float(max_run_s)
    bar = action_bar or ActionBarConfig()
    if not r_cfg.allow_blink and escape_pipeline is None and 'blink' in (bar.escape_skills or ()):
        bar = ActionBarConfig(
            **{
                **vars(bar),
                'escape_skills': tuple(s for s in bar.escape_skills if s != 'blink'),
            }
        )
    tracker = nova_tracker or NovaTracker(bar.nova_cooldown_s)
    b_tracker = blink_tracker or BlinkTracker(bar.blink_cooldown_s)
    if ice_barrier_tracker is not None:
        ib_tracker = ice_barrier_tracker
    elif isinstance(session_cooldowns, dict):
        ib_tracker = session_cooldowns.setdefault('ice_barrier', SkillCooldownTracker(bar.ice_barrier_cooldown_s))
    else:
        ib_tracker = SkillCooldownTracker(bar.ice_barrier_cooldown_s)
    if mana_shield_tracker is not None:
        ms_tracker = mana_shield_tracker
    elif isinstance(session_cooldowns, dict):
        ms_tracker = session_cooldowns.setdefault('mana_shield', SkillCooldownTracker(10.0))
    else:
        ms_tracker = SkillCooldownTracker(10.0)
    pipeline = escape_pipeline or build_escape_pipeline(bar)
    retreat_start_hp = state.get('health', 0)
    rec = dict(
        before=state,
        nova=None,
        blink=None,
        ice_barrier=None,
        mana_shield=None,
        blink_events=[],
        blink_count=0,
        blink_zero_disp_rotations=[],
        escape_pipeline=pipeline.names(),
        escape_skills=[],
        gcd_deferred_skills=[],
        turned=None,
        motion=[],
        boundary_slides=[],
        dynamic_heading_turns=[],
        nav3d_retreat=None,
        combat_exit_passed=False,
        stalled=False,
        frame_read_stats=dict(
            combat_frame_read_retries=0,
            combat_frame_read_recoveries=0,
            combat_frame_read_failures=0,
        ),
    )
    read = _wrap_combat_read(
        read,
        running=running,
        clock=clock,
        sleep=sleep,
        stats=rec['frame_read_stats'],
    )

    if state['dead'] or not running():
        rec['after'] = state
        return rec

    if state.get('casting'):
        with lease_type(lambda down: send(VK_ESCAPE, down), 0.065):
            sleep(0.065)
        state = read()

    esc_ctx = dict(
        allow_nova=eff_allow_nova,
        nova_require_close=nova_require_close,
        retreat_start_hp=retreat_start_hp,
        current_heading=None,
        gcd_deferred=rec['gcd_deferred_skills'],
        ice_barrier_key=bar.ice_barrier_key,
        ice_barrier_spell=bar.ice_barrier_spell,
        ice_barrier_min_mana=bar.ice_barrier_min_mana,
        mana_shield_hp_pct=bar.mana_shield_hp_pct,
    )

    def _forward_blink_safe(cur_s, heading):
        if in_bounds is None:
            return True
        if _is_corridor_escape_ok(cur_s, heading, in_bounds):
            return True
        xy_r = zone_xy_ratio(cur_s.get('zone_hash'))
        vx, vy = forward_vector(heading, xy_r)
        px, py = cur_s['pos_x'], cur_s['pos_y']
        for d in (0.005, 0.011):
            probe = dict(cur_s, pos_x=px + vx * d, pos_y=py + vy * d)
            if _is_hard_danger(probe, in_bounds):
                return False
        return True

    def _exec_esc_nova(cur_s, spec):
        nova_bar = ActionBarConfig(
            **{
                **vars(bar),
                'frost_nova_key': spec.key,
                'frost_nova_spell': spec.spell_id,
                'nova_min_mana': spec.min_mana,
                'nova_cooldown_s': spec.cooldown_s,
            }
        )
        return try_hotkey_nova(
            cur_s,
            read=read,
            send=send,
            allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
            tracker=tracker,
            action_bar=nova_bar,
            failed_backoff_s=spec.failed_backoff_s,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )

    def _exec_esc_blink(cur_s, spec, _heading):
        return try_hotkey_blink(
            cur_s,
            read=read,
            send=send,
            allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
            tracker=b_tracker,
            action_bar=bar,
            key=spec.key,
            spell_id=spec.spell_id,
            min_mana=spec.min_mana,
            min_level=spec.min_level,
            failed_backoff_s=spec.failed_backoff_s,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )

    def _exec_esc_ice_barrier(cur_s, spec):
        return try_hotkey_retreat_shield(
            cur_s,
            read=read,
            send=send,
            allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
            key=spec.key,
            spell_id=spec.spell_id,
            buff_field='ice_barrier',
            tracker=ib_tracker,
            min_mana=spec.min_mana,
            failed_backoff_s=spec.failed_backoff_s,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )

    def _exec_esc_mana_shield(cur_s, spec):
        return try_hotkey_retreat_shield(
            cur_s,
            read=read,
            send=send,
            allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
            key=spec.key,
            spell_id=spec.spell_id,
            buff_field='mana_shield',
            tracker=ms_tracker,
            min_mana=spec.min_mana,
            failed_backoff_s=spec.failed_backoff_s,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )

    esc_executors = dict(
        clock=clock,
        running=running,
        nova_tracker=tracker,
        blink_tracker=b_tracker,
        ice_barrier_tracker=ib_tracker,
        mana_shield_tracker=ms_tracker,
        melee_threat=_melee_threat_for_nova,
        forward_safe=_forward_blink_safe,
        frost_nova=_exec_esc_nova,
        blink=_exec_esc_blink,
        ice_barrier=_exec_esc_ice_barrier,
        mana_shield=_exec_esc_mana_shield,
    )

    def _record_escape_events(events):
        for ev in events:
            clean = {k: v for k, v in ev.items() if k != 'raw'}
            rec['escape_skills'].append(clean)
            if ev['skill'] == 'frost_nova':
                if ev['phase'] == 'pre_turn':
                    rec['nova'] = ev.get('raw')
                else:
                    rec['moving_nova'] = ev.get('raw')
            elif ev['skill'] == 'blink':
                rec['blink'] = ev.get('raw') or clean
                rec['blink_events'].append(clean)
                if ev.get('succeeded'):
                    rec['blink_count'] += 1
            elif ev['skill'] == 'ice_barrier':
                rec['ice_barrier'] = ev.get('raw') or clean
            elif ev['skill'] == 'mana_shield':
                rec['mana_shield'] = ev.get('raw') or clean

    pre_evs, state = pipeline.run_phase('pre_turn', state, esc_ctx, esc_executors)
    _record_escape_events(pre_evs)
    if state['dead'] or not running():
        rec['after'] = state
        return rec

    plan = ForwardEscape(state['facing'], clock(), budget=max_run_s)
    before_facing = float(state.get('facing', 0.0) or 0.0) % math.tau
    eff_retreat_goal_world = retreat_goal_world
    if (not transit_forward_escape
            and not r_cfg.prefer_explicit_escape_anchor
            and not escape_paths
            and cleared_trail is not None
            and hasattr(cleared_trail, 'backtrack_candidate')
            and r_cfg.prefer_cleared_trail):
        _ct_cand = cleared_trail.backtrack_candidate(
            state,
            in_bounds=in_bounds,
            min_dist=r_cfg.trail_min_dist,
            max_dist=r_cfg.trail_max_dist,
            avoid_facing=before_facing if r_cfg.avoid_forward_facing else None,
            min_away_rad=r_cfg.min_away_rad,
        )
        if _ct_cand is not None and _ct_cand.get('anchor') is not None:
            _az = state.get('zone_hash')
            _ax, _ay = _ct_cand['anchor']
            try:
                _wx, _wy = zone_norm_to_world(_ax, _ay, _az)
                eff_retreat_goal_world = (_wx, _wy)
                rec['retreat_goal_source'] = 'cleared_trail_3d'
            except Exception:
                pass
    nav3d_heading_fn, nav3d_info, nav3d_tracker = _plan_retreat_3d_path(
        state,
        nav3d=nav3d,
        retreat_goal_world=eff_retreat_goal_world,
        base_heading_fn=heading_fn,
        in_bounds=in_bounds,
        timeout_s=retreat_nav_timeout_s,
        reach_yd=retreat_nav_waypoint_reach_yd,
        escape_paths=escape_paths,
        retreat_config=r_cfg,
    )
    if nav3d_info is not None:
        rec['nav3d_retreat'] = nav3d_info
    eff_heading_fn = nav3d_heading_fn if nav3d_heading_fn is not None else heading_fn
    if prev_escape_heading is None and cleared_trail is not None:
        _last_h = getattr(cleared_trail, 'last_retreat_heading', None)
        _last_at = getattr(cleared_trail, 'last_retreat_at', None)
        if _last_h is not None and _last_at is not None and (clock() - _last_at) <= 20.0:
            prev_escape_heading = _last_h
    use_smart_retreat = (cleared_trail is not None) or (avoid_forward_facing is True) or (retreat_config is not None and r_cfg.avoid_forward_facing)
    nav3d_directed = nav3d_heading_fn(state) if nav3d_heading_fn is not None else None
    transit_fwd_directed = None
    transit_fwd_reason = None
    if transit_forward_escape and (nav3d_heading_fn is None or nav3d_directed is None) and eff_heading_fn is not None:
        raw_fwd = eff_heading_fn(state)
        if raw_fwd is not None:
            fwd_h = float(raw_fwd) % math.tau
            xy_r = zone_xy_ratio(state.get('zone_hash'))
            for delta in (0.0, 0.35, -0.35, 0.70, -0.70):
                cand_h = (fwd_h + delta) % math.tau
                if not _ray_hits_hard_danger(state, cand_h, in_bounds, xy_ratio=xy_r):
                    transit_fwd_directed = cand_h
                    transit_fwd_reason = 'transit_forward_goal' if delta == 0.0 else 'transit_forward_offset'
                    break
    if nav3d_heading_fn is not None and nav3d_directed is not None:
        # C1-10: Once 3D Detour produces a verified wall/slope-avoiding retreat path,
        # NEVER allow legacy 2D `choose_safe_retreat_decision` (`safe_rear_turn`) to
        # overwrite `plan.target` and drive the character uphill off the 3D path.
        directed = float(nav3d_directed) % math.tau
        plan.target = directed
        rec['retreat_mode'] = 'nav3d_retreat'
        rec['retreat_reason'] = (
            'escape_path'
            if isinstance(nav3d_info, dict) and nav3d_info.get('escape_path_name')
            else 'nav3d_path'
        )
        rec['retreat_anchor'] = None
        rec['retreat_river_bank'] = None
    elif transit_fwd_directed is not None:
        # HR-037: Overland transit danger escapes FORWARD toward destination instead of U-turning 180°.
        directed = transit_fwd_directed
        plan.target = directed
        rec['retreat_mode'] = 'transit_forward_escape'
        rec['retreat_reason'] = transit_fwd_reason
        rec['retreat_anchor'] = None
        rec['retreat_river_bank'] = None
    elif use_smart_retreat:
        dec = choose_safe_retreat_decision(
            state,
            cleared_trail=cleared_trail,
            in_bounds=in_bounds,
            fallback_heading_fn=eff_heading_fn,
            attempt=retreat_attempt,
            prev_heading=prev_escape_heading,
            avoid_forward_facing=(r_cfg.avoid_forward_facing if avoid_forward_facing is None else bool(avoid_forward_facing)),
            max_turn=max_turn_rad if max_turn_rad is not None else r_cfg.max_turn_rad,
            retreat_config=r_cfg,
        )
        directed = dec['heading']
        plan.target = directed
        rec['retreat_mode'] = dec['mode']
        rec['retreat_reason'] = dec['reason']
        rec['retreat_anchor'] = dec['anchor']
        rec['retreat_river_bank'] = dec['river_bank']
    else:
        directed = eff_heading_fn(state) if eff_heading_fn is not None else None
        if directed is not None:
            plan.target = directed
        rec['retreat_mode'] = 'directed' if directed is not None else 'opposite'
    # C3-5 anti-reversal guardrail: when `escape_paths` was rejected because the character has
    # already escaped far away (`escape_path_entry_too_far`), do NOT let a distant fallback
    # escape anchor execute a >110 deg U-turn back toward the rejected escape_path / mob zone.
    if (nav3d_heading_fn is None
            and isinstance(nav3d_info, dict)
            and nav3d_info.get('reason') == 'escape_path_entry_too_far'):
        rej_entry_h = nav3d_info.get('nearest_entry_heading')
        max_rev_rad = math.radians(getattr(r_cfg, 'escape_path_2d_fallback_max_turn_deg', 110.0))
        ref_heading = (prev_escape_heading % math.tau) if prev_escape_heading is not None else before_facing
        if (abs(angle_error(plan.target % math.tau, ref_heading)) > max_rev_rad
                and (rej_entry_h is None or abs(angle_error(plan.target % math.tau, float(rej_entry_h) % math.tau)) <= 1.35)):
            xy_r = zone_xy_ratio(state.get('zone_hash'))
            safe_cont = None
            for delta in (0.0, 0.35, -0.35, 0.70, -0.70, 1.05, -1.05):
                cand_h = (ref_heading + delta) % math.tau
                if not _ray_hits_hard_danger(state, cand_h, in_bounds, xy_ratio=xy_r):
                    safe_cont = cand_h
                    break
            if safe_cont is not None:
                rec['heading_clamped_from'] = plan.target
                plan.target = safe_cont
                directed = safe_cont
                rec['retreat_mode'] = 'continue_away'
                rec['retreat_reason'] = 'escape_path_entry_too_far_no_reversal'
    if prev_escape_heading is not None and max_turn_rad is not None:
        delta = angle_error(plan.target % math.tau, prev_escape_heading % math.tau)
        if abs(delta) > max_turn_rad:
            clamped = None
            if in_bounds is not None and abs(abs(delta) - math.pi) < 0.25:
                clamped, _ = _pick_boundary_slide_heading(
                    state,
                    prev_escape_heading,
                    in_bounds,
                    heading_fn=None,
                    max_turn=max_turn_rad,
                    allow_soft_continue=True,
                )
            if clamped is None:
                clamped = clamp_escape_heading(plan.target, prev_escape_heading, max_turn=max_turn_rad)
            rec['heading_clamped_from'] = plan.target
            plan.target = clamped
    current_heading = plan.target % math.tau
    rec['turned_away_rad'] = round(abs(angle_error(current_heading, before_facing)), 4)
    anchor_heading = (prev_escape_heading % math.tau) if prev_escape_heading is not None else current_heading
    rec['target_heading'] = current_heading
    rec['final_heading'] = current_heading
    rec['directed'] = directed is not None

    # C1-8: Unconditionally refresh telemetry after _plan_retreat_3d_path before turn_and_confirm
    # (and any key input) so foreground observation freshness never expires (>0.7s).
    state = read()
    if state['dead'] or not running():
        rec['after'] = state
        return rec

    confirmed, pulses = turn_and_confirm(
        current_heading,
        state,
        read=read,
        send=send,
        allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
        deadline=clock() + 3.0,
        clock=clock,
        lease_type=lease_type,
        tolerance=0.12,
    )
    rec['turn_pulses'] = pulses
    if confirmed is None:
        rec['after'] = read()
        rec['reason'] = 'turn_unconfirmed'
        return rec
    plan.turned = True
    state = confirmed
    rec['turned'] = state

    # Run post-turn directional escape skills (e.g. Blink) ONLY after heading alignment is confirmed.
    esc_ctx['current_heading'] = current_heading
    post_evs, state = pipeline.run_phase('post_turn', state, esc_ctx, esc_executors)
    _record_escape_events(post_evs)
    if state['dead'] or not running():
        rec['after'] = state
        return rec

    blink_zero_rot_idx = 0
    max_blink_zero_rots = 2

    def _blink_was_zero_disp(events):
        for ev in events:
            if ev.get('skill') == 'blink' and ev.get('succeeded'):
                raw = ev.get('raw') or ev
                disp = raw.get('displacement_est_yd', ev.get('displacement_est_yd'))
                if disp is not None and float(disp) < 3.0:
                    return float(disp)
        return None

    def _pick_blink_blocked_sidestep_heading(cur_s, heading, rot_idx):
        """Pick a bounded +-60..90 deg sidestep around a wall/tent-blocked Blink, avoiding hard danger."""
        primary_sign = 1.0 if (rot_idx % 2 == 0) else -1.0
        deltas = (
            primary_sign * 1.05,
            -primary_sign * 1.05,
            primary_sign * 1.35,
            -primary_sign * 1.35,
            primary_sign * 1.50,
            -primary_sign * 1.50,
        )
        xy_r = zone_xy_ratio(cur_s.get('zone_hash'))
        for d in deltas:
            cand_h = (heading + d) % math.tau
            if not _ray_hits_hard_danger(cur_s, cand_h, in_bounds, xy_ratio=xy_r):
                return cand_h, d
        d0 = primary_sign * 1.05
        return (heading + d0) % math.tau, d0

    post_zero_disp = _blink_was_zero_disp(post_evs)
    if post_zero_disp is not None and state.get('combat') and running() and not state['dead']:
        new_h, rot_delta = _pick_blink_blocked_sidestep_heading(state, current_heading, blink_zero_rot_idx)
        blink_zero_rot_idx += 1
        confirmed_rot, rot_pulses = turn_and_confirm(
            new_h,
            state,
            read=read,
            send=send,
            allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
            deadline=min(plan.deadline, clock() + 2.0),
            clock=clock,
            lease_type=lease_type,
            tolerance=0.14,
        )
        rec['turn_pulses'] += rot_pulses
        if confirmed_rot is not None:
            state = confirmed_rot
        rec['blink_zero_disp_rotations'].append(dict(
            phase='post_turn',
            displacement_est_yd=round(post_zero_disp, 2),
            from_heading=round(current_heading, 4),
            to_heading=round(new_h, 4),
            delta_rad=round(rot_delta, 4),
        ))
        current_heading = new_h
        plan.target = current_heading
        rec['final_heading'] = current_heading
        esc_ctx['current_heading'] = current_heading
        if state['dead'] or not running():
            rec['after'] = state
            return rec

    motion_anchor = state
    motion_at = clock()
    run_started = motion_at
    entered_bounds = (in_bounds is None) or bool(in_bounds(state))
    grace_s = min(reentry_grace_s, max_run_s)
    oob_best_dist = None if entered_bounds else _distance_to_bounds(state, in_bounds)
    oob_prev_dist = oob_best_dist
    oob_diverge_steps = 0
    soft_escape_override = False
    max_boundary_slides = 4
    boundary_slides = 0
    start_zone_hash = state.get('zone_hash')
    westfall_entered_at = None
    crossed_to_westfall = False
    westfall_dry_land = False
    shore_push_cap_reached = False
    water_corridor_active = False
    heading_fn_active = (
        eff_heading_fn is not None
        and rec.get('retreat_mode') in ('directed', 'safe_fallback', 'nav3d_directed', 'nav3d_retreat')
    )
    last_directed_heading = (
        (float(directed) % math.tau)
        if (heading_fn_active and directed is not None)
        else None
    )
    dynamic_heading_turns = 0
    max_dynamic_heading_turns = (
        max(8, len(nav3d_tracker['wps_norm']) + 4)
        if nav3d_tracker is not None
        else 8
    )
    last_dynamic_turn_at = -1e9
    heading_turn_threshold_rad = 0.35
    heading_turn_max_reversal_rad = 2.6

    while running() and not state['dead']:
        remaining_s = max(0.0, plan.deadline - clock())
        if remaining_s <= 0.05:
            rec['budget_stop'] = state
            break
        slide_heading = None
        slide_mode = None
        with lease_type(lambda down: send(VK_W, down), remaining_s) as lease:
            while not lease.expired.wait(0.05):
                state = read()
                rec['motion'].append(state)
                if state['dead'] or not running():
                    break
                cur_zone = state.get('zone_hash')
                xy_ratio = zone_xy_ratio(cur_zone)
                corridor_ok = _is_corridor_escape_ok(state, current_heading, in_bounds)
                if ((start_zone_hash == HASH_ZONE_DUSKWOOD and cur_zone == HASH_ZONE_WESTFALL)
                        or (corridor_ok and cur_zone == HASH_ZONE_WESTFALL and state.get('pos_x', 0.0) > westfall_dry_x)):
                    if westfall_entered_at is None:
                        westfall_entered_at = clock()
                    crossed_to_westfall = True
                if crossed_to_westfall and cur_zone == HASH_ZONE_WESTFALL:
                    if is_westfall_river_dry_land(
                        state,
                        min_land_speed=dry_land_speed,
                        dry_x=westfall_dry_x,
                    ):
                        westfall_dry_land = True
                if (corridor_ok and cur_zone == HASH_ZONE_DUSKWOOD
                        and in_bounds is not None and not in_bounds(state)
                        and state['pos_x'] < 0.0920):
                    water_corridor_active = True

                decision = plan.observe(state, clock())
                if decision == 'complete':
                    if cross_water_to_westfall and crossed_to_westfall and westfall_entered_at is not None:
                        shore_elapsed = clock() - westfall_entered_at
                        shore_cap = max(float(shore_push_s or 0.0), float(max_shore_push_s or 0.0))
                        if shore_cap > 0 and shore_elapsed >= shore_cap:
                            shore_push_cap_reached = not westfall_dry_land
                            break
                        if shore_push_s > 0 and shore_elapsed < shore_push_s:
                            pass
                        elif not westfall_dry_land and shore_cap > 0:
                            pass
                        else:
                            break
                    elif cross_water_to_westfall and water_corridor_active and cur_zone == HASH_ZONE_DUSKWOOD and corridor_ok:
                        pass
                    else:
                        break
                if decision == 'budget_exhausted':
                    rec['budget_stop'] = state
                    break
                if in_bounds is not None:
                    if corridor_ok:
                        # Approved cross-zone / West-River emergency escape corridor:
                        # forbid `oob_diverging` and soft-edge stop, while strictly enforcing
                        # `hard_danger_fn` (Sven's Camp, Cemetery, Forlorn Rowe, Lupos).
                        oob_diverge_steps = 0
                        vx, vy = forward_vector(current_heading, xy_ratio)
                        ahead = dict(state, pos_x=state['pos_x'] + vx * 0.008, pos_y=state['pos_y'] + vy * 0.008)
                        if _is_hard_danger(state, in_bounds) or _is_hard_danger(ahead, in_bounds):
                            if state['combat'] and boundary_slides < max_boundary_slides:
                                cand_h, cand_m = _pick_boundary_slide_heading(
                                    state,
                                    current_heading,
                                    in_bounds,
                                    heading_fn=eff_heading_fn,
                                    anchor_heading=anchor_heading,
                                    max_turn=max_turn_rad if max_turn_rad is not None else math.pi / 2,
                                    allow_soft_continue=True,
                                )
                                if cand_h is not None:
                                    slide_heading, slide_mode = cand_h, cand_m
                                    break
                            rec['boundary_stop'] = state
                            rec['boundary_stop_reason'] = 'hard_danger'
                            break
                    elif soft_escape_override:
                        if in_bounds(state):
                            entered_bounds = True
                            soft_escape_override = False
                        else:
                            vx, vy = forward_vector(current_heading, xy_ratio)
                            ahead = dict(state, pos_x=state['pos_x'] + vx * 0.008, pos_y=state['pos_y'] + vy * 0.008)
                            if _is_hard_danger(state, in_bounds) or _is_hard_danger(ahead, in_bounds):
                                if state['combat'] and boundary_slides < max_boundary_slides:
                                    cand_h, cand_m = _pick_boundary_slide_heading(
                                        state,
                                        current_heading,
                                        in_bounds,
                                        heading_fn=eff_heading_fn,
                                        anchor_heading=anchor_heading,
                                        max_turn=max_turn_rad if max_turn_rad is not None else math.pi / 2,
                                        allow_soft_continue=True,
                                    )
                                    if cand_h is not None:
                                        slide_heading, slide_mode = cand_h, cand_m
                                        break
                                rec['boundary_stop'] = state
                                rec['boundary_stop_reason'] = 'hard_danger'
                                break
                    elif in_bounds(state):
                        entered_bounds = True
                    elif entered_bounds or (clock() - run_started) >= grace_s:
                        # Escape-first when still in combat: slide along an open tangent (<= 90 deg)
                        # instead of stopping dead or reversing 180 deg into the pursuer.
                        if state['combat'] and boundary_slides < max_boundary_slides:
                            cand_h, cand_m = _pick_boundary_slide_heading(
                                state,
                                current_heading,
                                in_bounds,
                                heading_fn=eff_heading_fn,
                                anchor_heading=anchor_heading,
                                max_turn=max_turn_rad if max_turn_rad is not None else math.pi / 2,
                                allow_soft_continue=entered_bounds,
                            )
                            if cand_h is not None:
                                slide_heading, slide_mode = cand_h, cand_m
                                break
                        rec['boundary_stop'] = state
                        break
                    else:
                        cur_dist = _distance_to_bounds(state, in_bounds)
                        if cur_dist is not None and oob_prev_dist is not None:
                            if cur_dist > oob_prev_dist + 1e-5:
                                oob_diverge_steps += 1
                            elif cur_dist < oob_prev_dist - 1e-5:
                                oob_diverge_steps = 0
                                oob_best_dist = min(oob_best_dist, cur_dist)
                            oob_prev_dist = cur_dist
                            if oob_diverge_steps >= 2 and (cur_dist - oob_best_dist) >= 0.0004:
                                rec['boundary_stop'] = state
                                rec['boundary_stop_reason'] = 'oob_diverging'
                                break
                esc_ctx['current_heading'] = current_heading
                run_evs, state = pipeline.run_phase('while_running', state, esc_ctx, esc_executors)
                if run_evs:
                    _record_escape_events(run_evs)
                    if state['dead'] or not running():
                        break
                    if any(e['skill'] == 'blink' and e.get('succeeded') for e in run_evs):
                        motion_anchor = state
                        motion_at = clock()
                        run_zero_disp = _blink_was_zero_disp(run_evs)
                        if (run_zero_disp is not None and state.get('combat')
                                and len(rec['blink_zero_disp_rotations']) < max_blink_zero_rots):
                            slide_heading, rot_delta = _pick_blink_blocked_sidestep_heading(
                                state, current_heading, blink_zero_rot_idx
                            )
                            blink_zero_rot_idx += 1
                            slide_mode = 'blink_zero_disp_rotate'
                            rec['blink_zero_disp_rotations'].append(dict(
                                phase='while_running',
                                displacement_est_yd=round(run_zero_disp, 2),
                                from_heading=round(current_heading, 4),
                                to_heading=round(slide_heading, 4),
                                delta_rad=round(rot_delta, 4),
                            ))
                            break
                if (heading_fn_active
                        and state.get('combat')
                        and dynamic_heading_turns < max_dynamic_heading_turns
                        and (clock() - last_dynamic_turn_at) >= 0.25):
                    desired_h = eff_heading_fn(state)
                    if desired_h is not None:
                        desired_h = float(desired_h) % math.tau
                        delta_cur = abs(angle_error(desired_h, current_heading))
                        deflected = bool(boundary_slides > 0 or rec['blink_zero_disp_rotations'])
                        delta_prev_dir = (
                            abs(angle_error(desired_h, last_directed_heading))
                            if last_directed_heading is not None
                            else delta_cur
                        )
                        eff_turn_thresh = (
                            0.22
                            if (nav3d_tracker is not None and nav3d_tracker['idx'] < len(nav3d_tracker['wps_norm']))
                            else heading_turn_threshold_rad
                        )
                        turn_probe_dists = (
                            (
                                yards_to_norm_radius(8.0, cur_zone),
                                yards_to_norm_radius(16.0, cur_zone),
                                yards_to_norm_radius(24.0, cur_zone),
                            )
                            if cur_zone
                            else (0.004, 0.008, 0.012)
                        )
                        if (delta_cur >= eff_turn_thresh
                                and not (dynamic_heading_turns > 0 and delta_cur > heading_turn_max_reversal_rad)
                                and (not deflected or delta_prev_dir >= eff_turn_thresh)
                                and not _ray_hits_hard_danger(
                                    state, desired_h, in_bounds, xy_ratio=xy_ratio, dists=turn_probe_dists
                                )):
                            slide_heading = desired_h
                            slide_mode = 'heading_fn_turn'
                            last_directed_heading = desired_h
                            break
                if clock() - motion_at > 0.75:
                    if abs(state['pos_x'] - motion_anchor['pos_x']) + abs(state['pos_y'] - motion_anchor['pos_y']) < 0.00004:
                        rec['collision'] = state
                        rec['stalled'] = True
                        # Tree trunk / steep slope during retreat: NEVER turn back toward pursuers!
                        # Immediately strafe ~5 yd sideways (A/D ~0.75s) while keeping escape heading;
                        # if the first side is also blocked, immediately strafe the opposite side.
                        first_vk = VK_A if (blink_zero_rot_idx % 2 == 0) else VK_D
                        second_vk = VK_D if first_vk == VK_A else VK_A
                        blink_zero_rot_idx += 1
                        strafe_before = state
                        with lease_type(lambda down, k=first_vk: send(k, down), 0.75):
                            sleep(0.75)
                        state = read()
                        moved1 = abs(state['pos_x'] - strafe_before['pos_x']) + abs(state['pos_y'] - strafe_before['pos_y'])
                        used_key = 'A' if first_vk == VK_A else 'D'
                        if moved1 < 0.00025 and running() and not state['dead'] and state.get('combat'):
                            with lease_type(lambda down, k=second_vk: send(k, down), 0.75):
                                sleep(0.75)
                            state = read()
                            used_key += ('->D' if second_vk == VK_D else '->A')
                        rec.setdefault('collision_strafes', []).append(dict(
                            keys=used_key,
                            moved=round(abs(state['pos_x'] - strafe_before['pos_x']) + abs(state['pos_y'] - strafe_before['pos_y']), 6),
                        ))
                    motion_anchor = state
                    motion_at = clock()

        if slide_heading is not None and running() and not state['dead'] and state['combat']:
            prev_h = current_heading
            turn_delta = angle_error(slide_heading, prev_h)
            if slide_mode == 'heading_fn_turn':
                dynamic_heading_turns += 1
                last_dynamic_turn_at = clock()
                rec['dynamic_heading_turns'].append(dict(
                    turn=dynamic_heading_turns,
                    mode=slide_mode,
                    from_heading=prev_h,
                    to_heading=slide_heading,
                    turn_rad=turn_delta,
                    pos=list(xy(state)),
                ))
            else:
                boundary_slides += 1
                rec['boundary_slides'].append(dict(
                    slide=boundary_slides,
                    mode=slide_mode,
                    from_heading=prev_h,
                    to_heading=slide_heading,
                    turn_rad=turn_delta,
                    pos=list(xy(state)),
                ))
            if abs(angle_error(slide_heading, state['facing'])) > 0.12:
                confirmed, slide_pulses = turn_and_confirm(
                    slide_heading,
                    state,
                    read=read,
                    send=send,
                    allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                    deadline=min(plan.deadline, clock() + 2.0),
                    clock=clock,
                    lease_type=lease_type,
                    tolerance=0.14,
                )
                rec['turn_pulses'] += slide_pulses
                if confirmed is not None:
                    state = confirmed
            current_heading = slide_heading % math.tau
            esc_ctx['current_heading'] = current_heading
            slide_evs, state = pipeline.run_phase('post_turn', state, esc_ctx, esc_executors)
            if slide_evs:
                _record_escape_events(slide_evs)
                slide_zero_disp = _blink_was_zero_disp(slide_evs)
                if (slide_zero_disp is not None and state.get('combat')
                        and running() and not state['dead']
                        and len(rec['blink_zero_disp_rotations']) < max_blink_zero_rots):
                    new_h, rot_delta = _pick_blink_blocked_sidestep_heading(
                        state, current_heading, blink_zero_rot_idx
                    )
                    blink_zero_rot_idx += 1
                    confirmed_srot, srot_pulses = turn_and_confirm(
                        new_h,
                        state,
                        read=read,
                        send=send,
                        allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                        deadline=min(plan.deadline, clock() + 2.0),
                        clock=clock,
                        lease_type=lease_type,
                        tolerance=0.14,
                    )
                    rec['turn_pulses'] += srot_pulses
                    if confirmed_srot is not None:
                        state = confirmed_srot
                    rec['blink_zero_disp_rotations'].append(dict(
                        phase='slide_post_turn',
                        displacement_est_yd=round(slide_zero_disp, 2),
                        from_heading=round(current_heading, 4),
                        to_heading=round(new_h, 4),
                        delta_rad=round(rot_delta, 4),
                    ))
                    current_heading = new_h
                    esc_ctx['current_heading'] = current_heading
            plan.target = current_heading
            rec['final_heading'] = current_heading
            soft_escape_override = (slide_mode == 'soft_escape_continue')
            entered_bounds = True if in_bounds is None else bool(in_bounds(state))
            run_started = clock()
            grace_s = min(reentry_grace_s, max(0.5, plan.deadline - clock()))
            oob_best_dist = None if entered_bounds else _distance_to_bounds(state, in_bounds)
            oob_prev_dist = oob_best_dist
            oob_diverge_steps = 0
            motion_anchor = state
            motion_at = clock()
            continue
        break

    state = read()
    rec['after'] = state
    rec['final_heading'] = current_heading
    if nav3d_tracker is not None and isinstance(rec.get('nav3d_retreat'), dict):
        if state.get('zone_hash') == nav3d_tracker.get('zone') and callable(nav3d_tracker.get('advance_fn')):
            nav3d_tracker['advance_fn'](state)
        rec['nav3d_retreat']['waypoints_reached'] = int(nav3d_tracker.get('idx', 0))
    rec['stalled'] = bool(rec.get('collision'))
    if cleared_trail is not None:
        if state.get('combat') and not state.get('dead'):
            cleared_trail.last_retreat_heading = current_heading
            cleared_trail.last_retreat_at = clock()
        elif not state.get('combat'):
            cleared_trail.last_retreat_heading = None
            cleared_trail.last_retreat_at = None
    if crossed_to_westfall:
        rec['crossed_to_westfall'] = True
        rec['shore_push_s'] = round(max(0.0, clock() - westfall_entered_at), 2)
        rec['westfall_dry_land'] = bool(westfall_dry_land)
        if shore_push_cap_reached:
            rec['shore_push_cap_reached'] = True
    rec['combat_exit_passed'] = (plan.observe(state, clock()) == 'complete')
    if not rec['combat_exit_passed'] and not state['dead'] and not state['combat']:
        until = clock() + 3.0
        while running() and clock() < until:
            state = read()
            if state['dead'] or state['combat']:
                break
            if state['speed'] == 0 and plan.observe(state, clock()) == 'complete':
                rec['combat_exit_passed'] = True
                break
            sleep(0.10)
        rec['after'] = state
    if session_cooldowns is not None and (not state.get('combat') or state.get('dead')):
        session_cooldowns.pop('dense_mob_combat_kite_used', None)
    return rec


def wilderness_counterattack_target(state, *, require_in_range=True,
                                    max_hp_cap=None, max_level_delta=None,
                                    target_max_hp=None, combat_config=None):
    """Return True if the currently targeted unit is a single ordinary mob safe to counterattack.

    Uses configurable `max_level_delta` (or `combat_config.ambush_max_target_level_delta`,
    falling back to `combat_config.max_target_level_delta`, default `2`) and dynamic
    level-scaled / policy-inherited `max_hp_cap` (via `resolve_counterattack_max_hp`,
    eliminating legacy 550 HP hardcodes), while strictly refusing elites (`target_class not in (1, 5)`),
    high-HP bosses, and (when `require_in_range` is True) out-of-range units.
    """
    player_lvl = int(state.get('level', 12) or 12)
    if max_level_delta is not None:
        eff_delta = max(0, int(max_level_delta))
    elif combat_config is not None:
        amb_delta = getattr(combat_config, 'ambush_max_target_level_delta', None)
        if amb_delta is not None:
            eff_delta = max(0, int(amb_delta))
        else:
            eff_delta = max(0, int(combat_config.max_target_level_delta))
    else:
        eff_delta = DEFAULT_MAX_TARGET_LEVEL_DELTA
    max_lvl = player_lvl + eff_delta
    eff_max_hp_cap = resolve_counterattack_max_hp(
        player_lvl,
        max_hp_cap=max_hp_cap,
        target_max_hp=target_max_hp,
        combat_config=combat_config,
    )
    return bool(
        state.get('target_exists')
        and state.get('target_attackable')
        and not state.get('target_dead')
        and state.get('target_class') in (1, 5)
        and 1 <= state.get('target_level', 0) <= max_lvl
        and 0 < state.get('target_health', 0) <= state.get('target_max_health', 0) <= eff_max_hp_cap
        and (not require_in_range or state.get('spell_range') == 1)
    )


def wilderness_actionable_attacker(state, multiple, *, retreat_low_hp_pct=30,
                                   max_hp_cap=None, max_level_delta=None,
                                   target_max_hp=None, combat_config=None):
    """Frame-only check for counterattacking a bound single wilderness ambusher."""
    if (state.get('speed') or state.get('casting') or state.get('chat_open')
            or state.get('game_menu') or is_below_retreat_health(state, retreat_low_hp_pct)
            or state.get('power', 0) < 35 or not state.get('spell_learned')
            or not wilderness_counterattack_target(
                state,
                max_hp_cap=max_hp_cap,
                max_level_delta=max_level_delta,
                target_max_hp=target_max_hp,
                combat_config=combat_config,
            )):
        return None
    guid = attacker_binding(state)
    return guid if guid and not multiple(state, guid) else None


def acquire_wilderness_attacker(state, *, read, send, running, multiple,
                                hover_guid=None, select_hovered=None,
                                budget=1.8, rear_turn=True,
                                retreat_low_hp_pct=30,
                                attacker_count=None,
                                enable_two_mob_kite=False,
                                combat_config=None,
                                max_hp_cap=None,
                                max_level_delta=None,
                                target_max_hp=None,
                                recently_killed_guids=None,
                                turn_plan=None, retry_pass=0,
                                clock=time.monotonic, sleep=time.sleep,
                                lease_type=TimedKey):
    """Bind a wilderness ambusher for counterattack-first defense, including rear/flank ambushers.

    Scans the front cone first, then (when `rear_turn=True`) turns to rear (180 deg) and
    left/right flanks (+90 / -90 deg) with fast empty-cone skipping so a single ordinary
    charging or flanking mob is reliably bound and killed instead of triggering a false
    full-HP `binding_timeout` retreat. When `enable_two_mob_kite=True` and `attacker_count`
    reports `<= combat_config.max_adds_to_fight` (default 2), binds the primary ambusher so
    `engage_single_target` can execute Frost Nova + safe-trail Blink kiting; `>= 3` attackers,
    elite/overlevel, and low-HP threats still abort immediately on the very first frame.
    """
    c_cfg = combat_config or CombatKiteConfig()
    deadline = clock() + budget
    bound_grace_deadline = None
    previous = None
    next_select = 0.0
    tabs_in_sector = 0
    sector_max_tabs = 3
    sector_idx = 0
    start_facing = state.get('facing', 0.0)
    if turn_plan is None:
        turn_plan = AMBUSH_PURE_TRIAD_TURN_PLAN if int(retry_pass or 0) >= 1 else AMBUSH_TRIAD_TURN_PLAN
    bound_reason = 'attacker_bound'
    last_tab_guid = None
    tab_pending = False
    clicked = False
    player = state['player_guid']
    read = _wrap_combat_read(
        read,
        running=running,
        clock=clock,
        sleep=sleep,
    )

    def _known_live_attackers(s, killed_guids):
        eff_s = _mask_killed_attacker_state(s, killed_guids)
        live = set()
        cnt_owner = getattr(attacker_count, '__self__', None) if attacker_count is not None else None
        mul_owner = getattr(multiple, '__self__', None) if multiple is not None else None
        owner = cnt_owner if cnt_owner is not None else mul_owner
        if owner is not None:
            active_fn = getattr(owner, 'active_attackers', None)
            if callable(active_fn):
                live.update(active_fn(eff_s, None))
        att_g = eff_s.get('attacker_guid', ZERO)
        att_ser = eff_s.get('attacker_serial')
        ignored_ser = getattr(owner, '_ignored_attacker_serial', None) if owner is not None else None
        if (att_g and att_g != ZERO
                and att_g not in killed_guids
                and att_ser
                and att_ser != ignored_ser
                and (eff_s['game_ms'] - eff_s.get('attacker_at', 0)) % (1 << 32) <= 2500):
            live.add(att_g)
        if eff_s.get('target_dead'):
            t_dead_g = eff_s.get('target_guid', ZERO)
            if t_dead_g and t_dead_g != ZERO:
                live.discard(t_dead_g)
        live -= killed_guids
        live.discard(ZERO)
        return live

    def _allow_multi_bind(s, g, *, killed_guids=None):
        cnt = _resolve_attacker_count(
            s,
            g,
            multiple,
            attacker_count,
            recently_killed_guids=killed_guids if killed_guids is not None else recently_killed_guids,
        )
        if cnt is not None and cnt <= 1:
            return True
        if not (enable_two_mob_kite and c_cfg.enable_two_mob_kite and cnt is not None):
            return False
        if cnt <= c_cfg.max_adds_to_fight:
            return True
        if c_cfg.three_add_nova_kill_one_then_retreat and cnt <= c_cfg.three_add_max_attackers:
            mhp = int(s.get('max_health') or 0)
            hp_ok = mhp > 0 and int(s.get('health') or 0) * 100 >= int(c_cfg.three_add_min_hp_pct) * mhp
            mp_ok = int(s.get('power') or 0) >= int(c_cfg.three_add_min_mana)
            return bool(hp_ok and mp_ok)
        return False

    while running() and clock() < (bound_grace_deadline if bound_grace_deadline is not None else deadline):
        if state['player_guid'] != player:
            return state, None, 'identity_changed'
        token = state['sequence'], state['game_ms']
        if previous is None or FrameGuard.advances(previous, token):
            previous = token
            if state['dead'] or not state['combat']:
                return state, None, 'player_dead' if state['dead'] else 'out_of_combat'
            if state['chat_open'] or state['game_menu']:
                return state, None, 'ui_busy'
            if not state.get('spell_learned'):
                return state, None, 'spell_unavailable'
            _t_hp_now = int(state.get('target_health') or 0)
            _t_max_now = int(state.get('target_max_health') or 0)
            _p_hp_now = int(state.get('health') or 0)
            _p_lvl_now = int(state.get('level') or 0)
            from .execute_kite import estimate_level_shield_absorb
            _amb_shield = (
                estimate_level_shield_absorb(_p_lvl_now, kind='ice_barrier')
                if state.get('ice_barrier')
                else (estimate_level_shield_absorb(_p_lvl_now, kind='mana_shield') if state.get('mana_shield') else 0)
            )
            _p_eff_hp_now = _p_hp_now + _amb_shield
            _amb_max_pct = 0.30 if _amb_shield > 0 else 0.15
            _ambush_execute_ok = (
                state.get('power', 0) >= 35
                and state.get('spell_range') == 1
                and _t_hp_now > 0
                and _t_max_now > 0
                and _p_eff_hp_now > _t_hp_now
                and _t_hp_now <= max(50, int(_t_max_now * _amb_max_pct))
                and attacker_binding(state) is not None
            )
            if (is_below_retreat_health(state, retreat_low_hp_pct) and not _ambush_execute_ok) or state['power'] < 35:
                return state, None, 'health_or_mana'

            killed_set = (
                frozenset(recently_killed_guids())
                if callable(recently_killed_guids)
                else frozenset(recently_killed_guids or ())
            )
            bound = attacker_binding(state)
            incoming = state.get('attacker_guid', ZERO)
            recent = (
                incoming != ZERO
                and incoming not in killed_set
                and state.get('attacker_serial')
                and (state['game_ms'] - state.get('attacker_at', 0)) % (1 << 32) <= 2500
            )
            known_live = _known_live_attackers(state, killed_set)
            known = bound or (incoming if recent else (next(iter(known_live)) if known_live else None))
            if known and _has_multiple_live_attackers(
                state, known, multiple, attacker_count, recently_killed_guids=killed_set
            ):
                if not _allow_multi_bind(state, known, killed_guids=killed_set):
                    return state, None, 'multiple_attackers'
            if bound:
                if not wilderness_counterattack_target(
                    state,
                    require_in_range=False,
                    max_hp_cap=max_hp_cap,
                    max_level_delta=max_level_delta,
                    target_max_hp=target_max_hp,
                    combat_config=c_cfg,
                ):
                    return state, None, 'attacker_not_eligible'
                if state.get('spell_range') == 1 and not state['speed'] and not state['casting']:
                    return state, bound, bound_reason
                # Eligible single mob is temporarily at spell_range==0 (charging in) or
                # player momentum is settling: grant a bounded grace extension instead of
                # falsely fleeing at high/full HP.
                if bound_grace_deadline is None:
                    bound_grace_deadline = max(deadline, min(deadline + 1.8, clock() + 1.8))
                sleep(0.05)
                if not running() or clock() >= bound_grace_deadline:
                    break
                state = read()
                continue

            # Charging-mob fast bind:
            #   1. Preferred (`attacker_bound_by_threat`): combat=True, HP >= 80%, threat in 2..3,
            #      eligible in-range target, no conflicting recent attacker or recently-killed GUID.
            #   2. Solo WotLK fallback (`attacker_bound_by_range_combat`): when UnitThreatSituation
            #      reports THREAT_UNKNOWN (255), still bind a single eligible in-range target at
            #      high HP (>= 80%) once multiple-attackers and recently-killed GUID conflicts are
            #      explicitly excluded (fixes full-HP `patrol_after_fight` binding_timeout).
            # Explicit low threat (0 or 1) still NEVER fast-binds.
            # Guard against bystander Tab targets (WowProbeLive.lua falls back to
            # UnitThreatSituation("player")==3 on non-aggroed units): when known live
            # attackers exist and target is not among them (and not attacking player),
            # skip fast-bind completely so we neither count the bystander as an attacker
            # nor pull it, and keep Tabbing for the real attacker.
            t_guid = state.get('target_guid', ZERO)
            is_bystander = bool(
                known_live
                and t_guid != ZERO
                and t_guid not in known_live
                and not state.get('target_attacking_player')
            )
            threat_val = state.get('threat', 0)
            max_hp = int(state.get('max_health') or 0)
            hp_high = max_hp > 0 and int(state.get('health') or 0) * 100 >= max_hp * 80
            hp_healthy_fresh = max_hp > 0 and int(state.get('health') or 0) * 100 >= max_hp * 70
            is_threat_locked = isinstance(threat_val, int) and 2 <= threat_val <= 3
            is_threat_unknown = isinstance(threat_val, int) and threat_val == 255
            # Freshly spawned aggro fallback: when in combat at >=70% HP with NO other
            # known live attacker, and we already scanned/retried (`sector_idx >= 1` or
            # `retry_pass >= 1`) while Tab locked an eligible in-range mob whose threat
            # table hasn't ticked to 2..3 yet, allow solo fast-bind instead of spinning
            # to `binding_timeout` and fleeing at full HP!
            is_fresh_spawn_solo = bool(
                hp_healthy_fresh
                and not known_live
                and not recent
                and (sector_idx >= 1 or int(retry_pass or 0) >= 1)
            )
            if (not is_bystander
                    and (hp_high or is_fresh_spawn_solo)
                    and state.get('target_exists', True)
                    and t_guid != ZERO
                    and t_guid not in killed_set
                    and (not recent or incoming == t_guid or t_guid in known_live)
                    and state.get('spell_range') == 1
                    and (is_threat_locked or is_threat_unknown or is_fresh_spawn_solo)
                    and wilderness_counterattack_target(
                        state,
                        require_in_range=True,
                        max_hp_cap=max_hp_cap,
                        max_level_delta=max_level_delta,
                        target_max_hp=target_max_hp,
                        combat_config=c_cfg,
                    )):
                if _has_multiple_live_attackers(
                    state, t_guid, multiple, attacker_count, recently_killed_guids=killed_set
                ):
                    if is_threat_locked:
                        if not _allow_multi_bind(state, t_guid, killed_guids=killed_set):
                            return state, None, 'multiple_attackers'
                    else:
                        # For THREAT_UNKNOWN (255) / fresh-spawn solo fallback, strictly exclude multi-mob.
                        is_threat_unknown = False
                        is_fresh_spawn_solo = False
                if is_threat_locked or is_threat_unknown or is_fresh_spawn_solo:
                    fast_reason = (
                        'attacker_bound_by_threat'
                        if is_threat_locked
                        else (
                            'attacker_bound_by_range_combat'
                            if is_threat_unknown
                            else 'attacker_bound_by_fresh_combat'
                        )
                    )
                    if not state['speed'] and not state['casting']:
                        return state, t_guid, fast_reason
                    if bound_grace_deadline is None:
                        bound_grace_deadline = max(deadline, min(deadline + 1.8, clock() + 1.8))
                    sleep(0.05)
                    if not running() or clock() >= bound_grace_deadline:
                        break
                    state = read()
                    continue

            if tab_pending and clock() >= next_select:
                tab_pending = False
                # If Tab failed to switch to any new target in this cone (still empty or
                # stuck on the same dead/non-attacking unit), skip remaining redundant Tabs
                # in this sector and turn to the next sector immediately.
                if state.get('target_guid', ZERO) == last_tab_guid:
                    tabs_in_sector = sector_max_tabs

            if not state['speed'] and not state['casting'] and clock() >= next_select:
                hover = hover_guid(state) if hover_guid and not clicked else None
                if hover and select_hovered and select_hovered(state):
                    clicked = True
                    next_select = clock() + 0.20
                elif tabs_in_sector < sector_max_tabs:
                    last_tab_guid = state.get('target_guid', ZERO)
                    _tap(send, 0x09, sleep, lease_type)
                    tabs_in_sector += 1
                    tab_pending = True
                    next_select = clock() + 0.16
                elif rear_turn and sector_idx < len(turn_plan) and clock() + 0.40 < deadline:
                    offset_rad, next_reason = turn_plan[sector_idx]
                    sector_idx += 1
                    goal = (start_facing + offset_rad) % math.tau
                    confirmed, _ = turn_and_confirm(
                        goal,
                        state,
                        read=read,
                        send=send,
                        allowed=lambda s: (
                            running() and not s['dead'] and s['combat']
                            and not s['chat_open'] and not s['game_menu']
                            and not is_below_retreat_health(s, retreat_low_hp_pct)
                        ),
                        deadline=min(deadline, clock() + 1.15),
                        clock=clock,
                        lease_type=lease_type,
                        tolerance=0.25,
                    )
                    if confirmed is not None:
                        state = confirmed
                        bound_reason = next_reason
                    tabs_in_sector = 0
                    sector_max_tabs = 2
                    tab_pending = False
                    last_tab_guid = None
                    next_select = clock()
                    continue

        sleep(0.025)
        active_deadline = bound_grace_deadline if bound_grace_deadline is not None else deadline
        if not running() or clock() >= active_deadline:
            break
        state = read()
    return state, None, 'binding_timeout' if running() else 'owner_interrupted'


def handle_ambush(state, origin, *, ambush_state, read, send, running,
                  multiple, nova_tracker=None, blink_tracker=None,
                  combat_rotation=None, escape_pipeline=None,
                  session_cooldowns=None,
                  heading_fn=None, in_bounds=None,
                  action_bar=None, facing_offsets=OPPOSITE_THEN_TRIAD,
                  hover_guid=None, select_hovered=None, max_run_s=None,
                  prev_escape_heading=None, max_turn_rad=None,
                  cross_water_to_westfall=True,
                  cleared_trail=None, force_retreat=False,
                  kite_mode=False, attacker_count=None,
                  enable_two_mob_kite=False, avoid_forward_facing=None,
                  combat_config=None, retreat_config=None,
                  max_hp_cap=None, max_level_delta=None, target_max_hp=None,
                  recently_killed_guids=None,
                  nav3d=None, retreat_goal_world=None,
                  escape_paths=None,
                  transit_forward_escape=False,
                  wand_finisher_config=None,
                  counterspell_config=None,
                  budget_s=None,
                  clock=time.monotonic, sleep=time.sleep, lease_type=TimedKey):
    """Unified counterattack-first wilderness ambush handler.

    Order of priority:
      1. Unless `force_retreat=True`, bind single ordinary ambusher (front Tab + 180 deg rear
         + +-90 deg flank scan) and counterattack FIRST with Frostbolt/Fireball + Fire Blast
         (`engage_single_target`, with optional `kite_mode=True` Frost Nova/Blink kiting and
         execute-range commit).
      2. Fall back to hotkey Frost Nova (`7`) + explicit turn toward cleared trail or nearest
         perpendicular river jump + Blink + W escape (`retreat_with_nova`).
    """
    bar = action_bar or ActionBarConfig()
    c_cfg = combat_config or CombatKiteConfig()
    r_cfg = retreat_config or RetreatPolicyConfig()
    eff_acq_hp_pct = (
        min(r_cfg.retreat_low_hp_pct, c_cfg.second_mob_execute_player_min_hp_pct)
        if kite_mode
        else r_cfg.retreat_low_hp_pct
    )
    if not running() or state['dead'] or not state['combat']:
        return dict(state=state, actions=[], origin=origin)
    if state.get('chat_open') or state.get('game_menu'):
        return dict(state=state, actions=[], origin=origin, decision='ui_busy')

    # Post-retreat fading combat tail settle (2027-01-02): right after `retreat_with_nova`
    # finishes at an escape endpoint, WoW may keep `combat=True` for 1-2.5s while the
    # leashed mob runs home. When healthy and taking zero damage/aggro, wait briefly for
    # combat to clear instead of spinning into a redundant `binding_timeout` retreat #2.
    if (not force_retreat
            and isinstance(session_cooldowns, dict)
            and session_cooldowns.get('last_retreat_completed_mono') is not None
            and (clock() - float(session_cooldowns['last_retreat_completed_mono'])) <= 10.0
            and not is_below_retreat_health(state, eff_acq_hp_pct)):
        max_hp_tail = max(1, int(state.get('max_health') or 1))
        if int(state.get('health') or 0) * 100 >= 60 * max_hp_tail:
            tail_start_hp = int(state.get('health') or 0)
            tail_start_ser = int(state.get('attacker_serial') or 0)
            tail_deadline = clock() + 2.5
            s_tail = state
            while running() and clock() < tail_deadline:
                if (not s_tail.get('combat')
                        or s_tail.get('dead')
                        or int(s_tail.get('health') or 0) < tail_start_hp
                        or is_below_retreat_health(s_tail, eff_acq_hp_pct)
                        or int(s_tail.get('attacker_serial') or 0) > tail_start_ser
                        or s_tail.get('target_attacking_player')
                        or (s_tail.get('target_exists') and not s_tail.get('target_dead') and s_tail.get('spell_range') == 1)):
                    break
                sleep(0.15)
                s_tail = read()
            state = s_tail
            if not running() or state.get('dead') or not state.get('combat'):
                return dict(
                    state=state,
                    actions=[],
                    origin=origin,
                    decision='post_retreat_combat_tail_cleared' if not state.get('combat') else 'stopped',
                )

    fast_binding = [None]

    def acquire(s):
        def _run_acq(cur_s, budget_s=3.6, *, retry_pass=0):
            return acquire_wilderness_attacker(
                cur_s,
                read=read,
                send=send,
                running=running,
                multiple=multiple,
                hover_guid=hover_guid,
                select_hovered=select_hovered,
                budget=budget_s,
                rear_turn=True,
                retreat_low_hp_pct=eff_acq_hp_pct,
                attacker_count=attacker_count,
                enable_two_mob_kite=enable_two_mob_kite,
                combat_config=c_cfg,
                max_hp_cap=max_hp_cap,
                max_level_delta=max_level_delta,
                target_max_hp=target_max_hp,
                recently_killed_guids=recently_killed_guids,
                retry_pass=retry_pass,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
        acquired = _run_acq(s, 3.6, retry_pass=0)
        s_post, guid, reason = acquired
        # If healthy and still in combat after `binding_timeout` (e.g. newly spawned mob
        # overlapping our hitbox or standing just outside Tab cone), step back ~3 steps
        # (`VK_S` ~0.90s ≈ 4 yd) to pull the mob cleanly into front view, wait briefly for
        # any new attacker_serial / in-range lock, then retry once with pure 3x120 deg triad
        # scan (never repeating 180 deg flips) instead of fleeing at full HP!
        if (reason == 'binding_timeout'
                and running()
                and s_post.get('combat')
                and not s_post.get('dead')
                and not is_below_retreat_health(s_post, eff_acq_hp_pct)):
            wait_end = clock() + 2.0
            prev_ser = int(s_post.get('attacker_serial') or 0)
            got_fresh_attacker = False
            while running() and clock() < wait_end:
                sleep(0.15)
                s_post = read()
                if (s_post.get('dead')
                        or not s_post.get('combat')
                        or is_below_retreat_health(s_post, eff_acq_hp_pct)):
                    break
                cur_ser = int(s_post.get('attacker_serial') or 0)
                if cur_ser > prev_ser and s_post.get('attacker_guid') not in (None, '', ZERO_GUID):
                    got_fresh_attacker = True
                    break
                if s_post.get('target_exists') and not s_post.get('target_dead') and s_post.get('spell_range') == 1:
                    break
            # If no fresh attacker GUID just arrived (e.g. newly spawned mob overlapping our
            # hitbox or hidden behind our pivot), step back ~3 steps (`VK_S` ~0.90s ≈ 4 yd)
            # before retrying with pure 3x120 deg triad scan!
            if (not got_fresh_attacker
                    and running()
                    and s_post.get('combat')
                    and not s_post.get('dead')
                    and not is_below_retreat_health(s_post, eff_acq_hp_pct)):
                s_post, _sep_reason = step_back_separate_from_target(
                    s_post,
                    read=read,
                    send=send,
                    running=running,
                    in_bounds=in_bounds,
                    abort_fn=lambda cur_t: (
                        not cur_t.get('combat')
                        or is_below_retreat_health(cur_t, eff_acq_hp_pct)
                    ),
                    clock=clock,
                    sleep=sleep,
                    lease_type=lease_type,
                )
            if running() and s_post.get('combat') and not s_post.get('dead') and not is_below_retreat_health(s_post, eff_acq_hp_pct):
                acquired = _run_acq(s_post, 2.8, retry_pass=1)
                _, guid, reason = acquired
            else:
                # Never return stale pre-wait `acquired` (`combat=True, 'binding_timeout'`) when
                # combat already cleared (or state changed) during the 2.0s settle / backstep!
                if not running():
                    reason = 'stopped'
                elif s_post.get('dead'):
                    reason = 'dead'
                elif not s_post.get('combat'):
                    reason = 'out_of_combat'
                else:
                    reason = 'low_health'
                guid = None
                acquired = (s_post, None, reason)
        fast_binding[0] = guid if (guid and str(reason or '').startswith('attacker_bound')) else None
        return acquired

    last_fight = [None]

    def _ambush_kite_heading_fn(cur_s):
        if escape_paths:
            try:
                ep_fn, ep_info, _ep_tracker = _plan_escape_paths_3d(
                    cur_s,
                    nav3d=nav3d,
                    escape_paths=escape_paths,
                    base_heading_fn=heading_fn,
                    in_bounds=in_bounds,
                    retreat_config=r_cfg,
                )
                if ep_fn is not None and (ep_info or {}).get('used'):
                    ep_h = ep_fn(cur_s)
                    if ep_h is not None:
                        return ep_h
            except Exception:
                pass
        return heading_fn(cur_s) if heading_fn is not None else None

    eff_kite_heading_fn = _ambush_kite_heading_fn if (escape_paths or heading_fn is not None) else None

    def fight_fn(s, guid):
        res = engage_single_target(
            s,
            guid,
            read=read,
            send=send,
            running=running,
            multiple=multiple,
            action_bar=bar,
            require_attacker=guid != fast_binding[0],
            allow_range_combat_opening=(guid == fast_binding[0]),
            compact_defense=True,
            facing_offsets=facing_offsets,
            rotation=combat_rotation,
            nova_tracker=nova_tracker,
            blink_tracker=blink_tracker,
            attacker_count=attacker_count,
            cleared_trail=cleared_trail,
            in_bounds=in_bounds,
            kite_heading_fn=eff_kite_heading_fn,
            enable_two_mob_kite=enable_two_mob_kite,
            transit_forward_escape=transit_forward_escape,
            kite_mode=kite_mode,
            combat_config=c_cfg,
            retreat_config=r_cfg,
            session_cooldowns=session_cooldowns,
            recently_killed_guids=recently_killed_guids,
            wand_finisher_config=wand_finisher_config,
            counterspell_config=counterspell_config,
            nav3d=nav3d,
            **({'budget_s': float(budget_s)} if budget_s is not None else {}),
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        last_fight[0] = res
        return res.after

    last_retreat = [None]

    def retreat_fn(s):
        res = retreat_with_nova(
            s,
            read=read,
            send=send,
            running=running,
            nova_tracker=nova_tracker,
            blink_tracker=blink_tracker,
            escape_pipeline=escape_pipeline,
            session_cooldowns=session_cooldowns,
            heading_fn=heading_fn,
            in_bounds=in_bounds,
            allow_nova=r_cfg.allow_nova,
            cleared_trail=cleared_trail,
            avoid_forward_facing=avoid_forward_facing,
            prev_escape_heading=prev_escape_heading,
            max_turn_rad=max_turn_rad,
            action_bar=bar,
            max_run_s=max_run_s,
            cross_water_to_westfall=cross_water_to_westfall,
            retreat_config=r_cfg,
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            transit_forward_escape=transit_forward_escape,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        last_retreat[0] = res
        if isinstance(session_cooldowns, dict):
            session_cooldowns['last_retreat_completed_mono'] = clock()
        return res['after']

    if force_retreat:
        ambush_state.retreat_used = True
        after = retreat_fn(state)
        out = dict(
            state=after,
            actions=['retreat'],
            decision='forced_safe_retreat',
            origin=origin,
        )
        if last_retreat[0] is not None:
            out['retreat'] = last_retreat[0]
        return out

    out = ambush_state.respond(
        state,
        acquire=acquire,
        fight=fight_fn,
        retreat=retreat_fn,
        running=running,
        recheck=lambda s: wilderness_actionable_attacker(
            s,
            lambda s2, g2: _has_multiple_live_attackers(
                s2, g2, multiple, attacker_count, recently_killed_guids=recently_killed_guids
            ),
            retreat_low_hp_pct=eff_acq_hp_pct,
            max_hp_cap=max_hp_cap,
            max_level_delta=max_level_delta,
            target_max_hp=target_max_hp,
            combat_config=c_cfg,
        ),
        defer_retreat=lambda _s: bool(
            (
                transit_forward_escape
                and not _s.get('dead')
                and int(_s.get('target_level') or 0) > 0
                and int(_s.get('level') or 0) > 0
                and int(_s.get('target_level') or 0) <= int(_s.get('level') or 0) - 2
                and not _has_multiple_live_attackers(
                    _s, _s.get('target_guid'), multiple, attacker_count, recently_killed_guids=recently_killed_guids
                )
                and int(_s.get('health') or 0) * 100 >= 50 * max(1, int(_s.get('max_health') or 1))
                and last_fight[0] is not None
                and getattr(last_fight[0], 'outcome', None) in ('facing_budget', 'facing_failed', 'no_progress')
            )
            or (
                enable_two_mob_kite
                and last_fight[0] is not None
                and (
                    getattr(last_fight[0], 'outcome', None) in ('two_mob_primary_killed', 'multi_harvest_kill')
                    or (
                        c_cfg.three_add_continue_if_healthy
                        and getattr(last_fight[0], 'outcome', None) == 'three_add_primary_killed'
                    )
                )
            )
        ),
    )
    out['origin'] = origin
    if last_fight[0] is not None:
        out['fight'] = last_fight[0]
        out['last_error_reason'] = int(
            getattr(last_fight[0], 'last_error_reason', 0)
            or (out.get('state') or {}).get('last_error_reason', 0)
            or 0
        )
        out['cast_spell_failed_retries'] = int(
            getattr(last_fight[0], 'cast_spell_failed_retries', 0) or 0
        )
    else:
        out['last_error_reason'] = int((out.get('state') or {}).get('last_error_reason', 0) or 0)
        out['cast_spell_failed_retries'] = 0
    if last_retreat[0] is not None:
        out['retreat'] = last_retreat[0]
    return out


def _tap(send, vk, sleep, lease_type):
    with lease_type(lambda down: send(vk, down), 0.065):
        sleep(0.065)


_SUSPICIOUS_RETREAT_FIGHT_OUTCOMES = frozenset({
    'binding_timeout',
    'cast_timeout',
    'facing_failed',
    'facing_budget',
    'out_of_range',
    'no_progress',
    'cast_precast_gate',
    'cast_cast_interrupted',
})


def classify_retreat_anomaly(
    *,
    actions,
    decision=None,
    fight_outcome=None,
    source='',
    hp=None,
    max_health=None,
    power=None,
    max_power=None,
    frostbolt_started=0,
    since_prev_retreat_s=None,
):
    """Automatically flag suspicious / bug-driven retreats vs legitimate safety retreats.

    Returns `dict(retreated, suspicious, flags, hp_pct, mp_pct, summary)`.
    Used live in `patrol.py` (emitting `runtime.alert('suspicious_retreat:...')`) and
    offline in post-run audits so full-HP `cast_error_*` / `binding_timeout` / back-to-back
    retreats are NEVER misclassified as "normal safety retreats".
    """
    retreated = any('retreat' in str(a) for a in (actions or ()))
    hp_pct = round(100.0 * float(hp) / max(1.0, float(max_health)), 1) if (hp is not None and max_health) else None
    mp_pct = round(100.0 * float(power) / max(1.0, float(max_power)), 1) if (power is not None and max_power) else None
    if not retreated:
        return dict(retreated=False, suspicious=False, flags=[], hp_pct=hp_pct, mp_pct=mp_pct, summary='no_retreat')

    dec = str(decision or '')
    fout = str(fight_outcome or '')
    src = str(source or '')
    flags = []

    if fout.startswith('cast_error_') or fout in _SUSPICIOUS_RETREAT_FIGHT_OUTCOMES:
        flags.append(f'technical_fight_abort:{fout}')
    if dec == 'binding_timeout':
        flags.append('binding_timeout')
    if since_prev_retreat_s is not None and float(since_prev_retreat_s) <= 15.0:
        flags.append(f'rapid_back_to_back_retreat:{float(since_prev_retreat_s):.1f}s')

    # Legitimate explicit safety reasons (3+ add / forced post-primary low HP/MP / elite/overlevel)
    explicit_safety = (
        dec in ('forced_safe_retreat', 'multiple_attackers_3plus', 'multiple_attackers', 'elite_or_overlevel', 'low_health')
        or '3plus' in src
        or 'after_primary_retreat' in src
        or '3add_after_kill_one_retreat' in src
    )
    if (not explicit_safety
            and hp_pct is not None and hp_pct >= 65.0
            and (mp_pct is None or mp_pct >= 30.0)):
        flags.append(f'healthy_hp_mp_retreat:{hp_pct:.0f}%hp')
    if (not explicit_safety
            and int(frostbolt_started or 0) == 0
            and 'zero_casts_retreat' not in flags
            and (hp_pct is None or hp_pct >= 60.0)):
        flags.append('zero_frostbolt_retreat')

    suspicious = bool(flags)
    summary = ('suspicious:' + ','.join(flags)) if suspicious else 'expected_safety_retreat'
    return dict(
        retreated=True,
        suspicious=suspicious,
        flags=flags,
        hp_pct=hp_pct,
        mp_pct=mp_pct,
        summary=summary,
    )
