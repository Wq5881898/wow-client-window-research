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
import math
import time

from client_ambush_response import AmbushResponse, acquire_attacker, actionable_attacker
from client_attacker_guard import ZERO, attacker_binding, below_retreat_health, may_finish
from client_facing_cast import cast_feedback, cast_with_facing, turn_and_confirm
from client_forward_escape import ForwardEscape, angle_error
from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .constants import (
    ActionBarConfig,
    DUSKWOOD_XY_RATIO,
    ELWYNN_XY_RATIO,
    EVENT_CAST_SUCCEEDED,
    EVENT_UI_ERROR,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_WESTFALL,
    REASON_FACING,
    REASON_NOT_READY,
    REASON_RANGE,
    VK_A,
    VK_ESCAPE,
    VK_W,
)
from .navigation import (
    LAND_RUN_SPEED_MIN,
    WESTFALL_EAST_DRY_LAND_X,
    clamp_escape_heading,
    forward_vector,
    is_westfall_river_dry_land,
    xy,
)

OPPOSITE_THEN_SIDES = (180, 90, 270)
QUARTER_THEN_OPPOSITE = (90, 180, 270)


def cast_spell_guarded(key, spell_id, guid, *, read, send, can_cast,
                       deadline=None, tap_s=0.065, wait_s=0.85,
                       error_grace_s=0.22, clock=time.monotonic,
                       sleep=time.sleep, lease_type=TimedKey):
    """Press action-bar hotkey `key` for `spell_id` and classify new cast feedback.

    Waits briefly (`error_grace_s`) after `UNIT_SPELLCAST_FAILED` so a trailing
    `UI_ERROR_MESSAGE` (e.g. `error_5` facing) is not lost as generic `spell_failed`.
    """
    before = read()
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
        if state.get('dead') or below_retreat_health(state):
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


def ensure_frost_armor(state, *, read, send, allowed, action_bar=None,
                       min_mana=60, clock=time.monotonic,
                       sleep=time.sleep, lease_type=TimedKey):
    """Ensure Frost Armor (`3`, spell 168) is cast when missing, learned, and out of combat."""
    bar = action_bar or ActionBarConfig()
    if state.get('frost_armor'):
        return dict(submitted=False, succeeded=True, reason='already_active', before=state, after=state)
    if (bar.frost_armor_spell not in state.get('known_spells', ())
            or state.get('power', 0) < min_mana
            or state.get('dead')
            or state.get('combat')
            or state.get('casting')
            or state.get('chat_open')
            or state.get('game_menu')):
        return dict(submitted=False, succeeded=False, reason='not_ready', before=state, after=state)
    return cast_instant_hotkey(
        bar.frost_armor_key,
        bar.frost_armor_spell,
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
    """Ensure Arcane Intellect (`4`, spell 1459) is cast when missing, learned, and out of combat."""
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


def engage_single_target(state, guid, *, read, send, running, multiple,
                         action_bar=None, require_attacker=False,
                         compact_defense=False,
                         facing_offsets=OPPOSITE_THEN_SIDES,
                         budget_s=24.0, error_grace_s=0.22,
                         clock=time.monotonic, sleep=time.sleep,
                         lease_type=TimedKey):
    """Single-GUID combat loop with strict 30% retreat, bounded execute finish, and facing retry.

    Does NOT invoke retreat directly when `compact_defense=True` (returns control to the
    caller's `AmbushResponse` / `retreat_with_nova` so escape ownership stays in one place).
    """
    bar = action_bar or ActionBarConfig()
    before = state
    if (state['target_guid'] != guid or state['dead'] or state['speed']
            or state['spell_range'] != 1 or state['target_dead']
            or not state['target_attackable']):
        return FightResult('precondition_rejected', guid, 0, before, state)
    if require_attacker and (attacker_binding(state) != guid or multiple(state, guid)):
        return FightResult('attacker_gate_rejected', guid, 0, before, state)

    casts = []
    facing_turns = []
    deadline = clock() + budget_s
    observed_hit = 0
    hit_at = 0.0
    last_target_hp = state['target_health']
    finish_deadline = None
    turns_used = 0
    not_ready_retries = 0
    fire_blast_cd_until = -1e9
    fire_blast_range_retry_at = -1e9
    outcome = 'completed'
    defense_result = None

    while True:
        state = read()
        if not running():
            outcome = 'interrupted'
            break
        if state['dead']:
            outcome = 'player_dead'
            break
        if not state['combat'] and (state['target_guid'] != guid or state['target_dead']):
            outcome = 'out_of_combat'
            break
        if multiple(state, guid):
            outcome = defense_result = 'multiple_attackers'
            break
        if require_attacker and (not state['combat'] or attacker_binding(state) != guid):
            outcome = 'attacker_cleared_or_changed'
            break
        if state['spell_range'] != 1:
            # If we already initiated combat with this target (e.g. it wandered 1yd past 35yd
            # while our opening Fireball was in flight), hold briefly while it closes back in.
            already_pulled = state['combat'] and any(c.get('result') == 'started' for c in casts)
            if already_pulled and not below_retreat_health(state):
                close_deadline = min(deadline, clock() + 2.5)
                while running() and clock() < close_deadline:
                    sleep(0.06)
                    state = read()
                    if (state['dead'] or not state['combat'] or multiple(state, guid)
                            or state['target_guid'] != guid or state['target_dead']
                            or below_retreat_health(state)
                            or attacker_binding(state) not in (guid, None)
                            or state['spell_range'] == 1):
                        break
                if state['spell_range'] == 1:
                    continue
            outcome = defense_result = 'out_of_range'
            break
        if state['combat'] and attacker_binding(state) not in (guid, None):
            outcome = defense_result = 'attacker_changed'
            break
        if state['target_guid'] != guid or state['target_dead']:
            if state['combat']:
                sleep(0.20)
                state = read()
                if state['combat']:
                    outcome = defense_result = 'target_lost_in_combat'
            else:
                outcome = 'target_dead_or_gone'
            break

        if 0 < state['target_health'] < last_target_hp:
            observed_hit = last_target_hp - state['target_health']
            last_target_hp = state['target_health']
            hit_at = clock()

        # Strict < 30% max_health OR normal budget triggers boundary; bounded execute finish allowed.
        boundary = below_retreat_health(state) or clock() > deadline
        if boundary and finish_deadline is None:
            finish_deadline = clock() + 5.0
        if boundary and not (
            not multiple(state, guid)
            and may_finish(
                state,
                guid,
                observed_hit,
                clock() < finish_deadline and (clock() - hit_at) < 6.0,
            )
        ):
            outcome = defense_result = 'low_health_or_budget'
            break

        if state['power'] < 25:
            outcome = defense_result = 'low_mana'
            break
        if state['casting']:
            sleep(0.04)
            continue

        opening = not any(c['result'] == 'started' for c in casts)

        def can_act(t):
            binding = attacker_binding(t)
            return (
                running()
                and not t['dead']
                and not t['speed']
                and not t['casting']
                and not t['chat_open']
                and not t['game_menu']
                and t['target_guid'] == guid
                and not t['target_dead']
                and t['target_attackable']
                and t['spell_range'] == 1
                and t['power'] >= 25
                and not below_retreat_health(t)
                and not multiple(t, guid)
                and (
                    binding == guid
                    if (require_attacker or (opening and t['combat']))
                    else binding in (None, guid)
                )
            )

        # Mixed Fireball + Fire Blast rotation:
        # Fire `fire_blast_after_fireballs` (default 3) Fireballs first while the mob closes
        # from 35 yards; if the target is still alive, weave instant Fire Blast at close range
        # so we never waste taps out of 20-yard range and finish with zero cast pushback.
        fireballs_started = sum(
            1 for c in casts if c.get('spell') != 'fire_blast' and c.get('result') == 'started'
        )
        now = clock()
        if (bar.fire_blast_key is not None
                and fireballs_started >= max(0, bar.fire_blast_after_fireballs)
                and now >= fire_blast_cd_until
                and now >= fire_blast_range_retry_at
                and state['power'] >= bar.fire_blast_min_mana
                and can_act(state)):
            fb_started = clock()
            fb_res, fb_state = try_hotkey_fire_blast(
                state,
                guid,
                read=read,
                send=send,
                can_cast=can_act,
                action_bar=bar,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            casts.append(dict(
                spell='fire_blast',
                result=fb_res,
                event_spell=fb_state.get('event_spell', 0),
                event_kind=fb_state.get('event_kind', 0),
            ))
            state = fb_state
            if fb_res == 'succeeded':
                fire_blast_cd_until = clock() + bar.fire_blast_cooldown_s
                # Settle the 1.5s Mage GCD while staying interruptible by death/adds/low HP.
                gcd_until = fb_started + 1.55
                while clock() < gcd_until:
                    t = read()
                    state = t
                    if (t['dead'] or not running() or multiple(t, guid)
                            or below_retreat_health(t)
                            or t['target_guid'] != guid or t['target_dead']
                            or not t['combat']):
                        break
                    sleep(0.04)
                continue
            if fb_res == 'out_of_range':
                fire_blast_range_retry_at = clock() + 1.2
            elif fb_res == 'cooldown':
                fire_blast_cd_until = clock() + 2.0
            elif fb_res == 'unconfirmed':
                fire_blast_range_retry_at = clock() + 1.0
            elif fb_res == 'target_gone':
                continue
            elif fb_res == 'player_dead':
                outcome = 'player_dead'
                break

        observed_holder = [state]

        def do_cast(key, spell, target_guid, *, deadline=None):
            res, st = cast_spell_guarded(
                key,
                spell,
                target_guid,
                read=read,
                send=send,
                can_cast=can_act,
                deadline=deadline,
                error_grace_s=error_grace_s,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
            )
            observed_holder[0] = st
            return res

        use_frostbolt = (
            bar.prefer_frostbolt
            and bar.frostbolt_key is not None
            and (not state.get('known_spells') or bar.frostbolt_spell in state.get('known_spells', ()))
        )
        primary_key = bar.frostbolt_key if use_frostbolt else bar.fireball_key
        primary_spell = bar.frostbolt_spell if use_frostbolt else bar.fireball_spell
        remaining_offsets = facing_offsets[turns_used:] if turns_used < len(facing_offsets) else ()
        result, attempts, corrections = cast_with_facing(
            state,
            primary_key,
            primary_spell,
            cast=do_cast,
            read=read,
            observed=lambda: observed_holder[0],
            send=send,
            can_turn=can_act,
            offsets=remaining_offsets,
            budget=min(3.5, max(0.0, (finish_deadline or deadline) - clock())),
            clock=clock,
            turn=lambda goal, s, **kw: turn_and_confirm(goal, s, lease_type=lease_type, **kw),
        )
        casts.extend(attempts)
        if corrections:
            facing_turns.extend(corrections)
            turns_used += len(corrections)

        if result != 'started':
            after = read()
            if (result == f'error_{REASON_NOT_READY}' and not_ready_retries < 2
                    and running() and not after['dead']
                    and not below_retreat_health(after)
                    and not multiple(after, guid)
                    and after['target_guid'] == guid and not after['target_dead']
                    and clock() < (finish_deadline or deadline)):
                not_ready_retries += 1
                sleep(0.25)
                state = read()
                continue
            if result == 'error_4' and after['combat'] and not below_retreat_health(after) and not multiple(after, guid):
                # Projectile in flight can kill the mob just before combat clears.
                recheck_end = min(deadline, clock() + 0.35)
                while after['combat'] and clock() < recheck_end:
                    sleep(0.04)
                    after = read()
                    if below_retreat_health(after) or multiple(after, guid):
                        break
            state = after
            outcome = defense_result = f'cast_{result}'
            break

        not_ready_retries = 0
        # Wait for cast completion while continuously checking HP/adds/target death.
        cast_start = clock()
        cast_until = cast_start + 3.2
        saw_casting = bool(observed_holder[0].get('casting'))
        while clock() < cast_until:
            t = read()
            state = t
            if t['casting']:
                saw_casting = True
            if (t['dead'] or multiple(t, guid) or below_retreat_health(t)
                    or not running() or t['target_dead'] or t['target_guid'] != guid):
                break
            if not t['casting'] and (saw_casting or (clock() - cast_start) > 1.8):
                sleep(0.08)
                state = read()
                break
            sleep(0.04)

    after = state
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
        casts=casts,
        facing_turns=facing_turns,
        defense_result=defense_result,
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


def _melee_threat_for_nova(cur_state, start_hp, *, melee_dist=10.0):
    """True when the player has taken a hit during retreat or a target is within 10yd Nova radius."""
    if cur_state.get('health', 0) < start_hp:
        return True
    dist = cur_state.get('target_distance', 0) or 0
    return 0 < dist <= melee_dist


def _is_hard_danger(state, in_bounds):
    """Return True if `state` lies inside a fatal hard-danger zone (river/elite/exclusion)."""
    if in_bounds is None:
        return False
    hard_fn = getattr(in_bounds, 'hard_danger_fn', None)
    if hard_fn is not None:
        return bool(hard_fn(state))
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
    xy_ratio = DUSKWOOD_XY_RATIO if state.get('zone_hash') == HASH_ZONE_DUSKWOOD else ELWYNN_XY_RATIO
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


def retreat_with_nova(state, *, read, send, running, nova_tracker=None,
                      heading_fn=None, in_bounds=None, allow_nova=True,
                      nova_require_close=True,
                      prev_escape_heading=None, max_turn_rad=math.pi / 2,
                      action_bar=None, max_run_s=35.0, reentry_grace_s=4.0,
                      shore_push_s=2.5, max_shore_push_s=12.0,
                      dry_land_speed=LAND_RUN_SPEED_MIN,
                      westfall_dry_x=WESTFALL_EAST_DRY_LAND_X,
                      clock=time.monotonic, sleep=time.sleep,
                      lease_type=TimedKey):
    """Single-turn forward escape with reactive instant hotkey Frost Nova (`7`).

    Order of operations:
      1. If casting, cancel cast once via ESC (only when `casting=True` in-world).
      2. If `allow_nova` and Nova is ready AND (already in melee range <= 10yd or
         `not nova_require_close`), fire instant hotkey `7` before turning; otherwise
         turn and run immediately without whiffing Nova at long range, and fire Nova
         reactively while running the moment the player takes melee damage (`health < start_hp`).
      3. Turn ONCE to `heading_fn(state)` (if provided) or opposite (`facing + pi`),
         clamped within `+-max_turn_rad` (default <= 90 deg) of `prev_escape_heading`
         whenever continuing an unresolved combat escape without a physical stall.
      4. Hold `W` continuously until `ForwardEscape` confirms >= 3 advancing out-of-combat
         frames over >= 2s; if touching a soft `in_bounds` edge while still in combat,
         slide along an open tangent (<= 90 deg) instead of stopping or reversing 180 deg.
    """
    bar = action_bar or ActionBarConfig()
    tracker = nova_tracker or NovaTracker(bar.nova_cooldown_s)
    retreat_start_hp = state.get('health', 0)
    rec = dict(
        before=state,
        nova=None,
        turned=None,
        motion=[],
        boundary_slides=[],
        combat_exit_passed=False,
        stalled=False,
    )

    if state['dead'] or not running():
        rec['after'] = state
        return rec

    if state.get('casting'):
        with lease_type(lambda down: send(VK_ESCAPE, down), 0.065):
            sleep(0.065)
        state = read()

    if (allow_nova and state['combat']
            and (not nova_require_close or _melee_threat_for_nova(state, retreat_start_hp))):
        rec['nova'] = try_hotkey_nova(
            state,
            read=read,
            send=send,
            allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
            tracker=tracker,
            action_bar=bar,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        state = rec['nova']['after']
        if state['dead'] or not running():
            rec['after'] = state
            return rec

    plan = ForwardEscape(state['facing'], clock(), budget=max_run_s)
    directed = heading_fn(state) if heading_fn is not None else None
    if directed is not None:
        plan.target = directed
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
    anchor_heading = (prev_escape_heading % math.tau) if prev_escape_heading is not None else current_heading
    rec['target_heading'] = current_heading
    rec['final_heading'] = current_heading
    rec['directed'] = directed is not None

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
                xy_ratio = DUSKWOOD_XY_RATIO if cur_zone == HASH_ZONE_DUSKWOOD else ELWYNN_XY_RATIO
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
                    if crossed_to_westfall and westfall_entered_at is not None:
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
                    elif water_corridor_active and cur_zone == HASH_ZONE_DUSKWOOD and corridor_ok:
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
                                    heading_fn=heading_fn,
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
                                        heading_fn=heading_fn,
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
                                heading_fn=heading_fn,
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
                if (allow_nova and state['combat']
                        and (not nova_require_close or _melee_threat_for_nova(state, retreat_start_hp))
                        and tracker.ready(state, clock(), min_mana=bar.nova_min_mana, spell_id=bar.frost_nova_spell)):
                    rec['moving_nova'] = try_hotkey_nova(
                        state,
                        read=read,
                        send=send,
                        allowed=lambda s: running() and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                        tracker=tracker,
                        action_bar=bar,
                        clock=clock,
                        sleep=sleep,
                        lease_type=lease_type,
                    )
                    if rec['moving_nova'].get('succeeded'):
                        retreat_start_hp = rec['moving_nova']['after'].get('health', retreat_start_hp)
                if clock() - motion_at > 0.85:
                    if abs(state['pos_x'] - motion_anchor['pos_x']) + abs(state['pos_y'] - motion_anchor['pos_y']) < 0.00004:
                        rec['collision'] = state
                        rec['stalled'] = True
                        with lease_type(lambda down: send(VK_A, down), 0.35):
                            sleep(0.35)
                    motion_anchor = state
                    motion_at = clock()

        if slide_heading is not None and running() and not state['dead'] and state['combat']:
            boundary_slides += 1
            prev_h = current_heading
            turn_delta = angle_error(slide_heading, prev_h)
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
            plan.target = current_heading
            rec['final_heading'] = current_heading
            soft_escape_override = (slide_mode == 'soft_escape_continue')
            entered_bounds = bool(in_bounds(state))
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
    rec['stalled'] = bool(rec.get('collision'))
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
    return rec


def wilderness_counterattack_target(state, *, require_in_range=True):
    """Return True if the currently targeted unit is a single ordinary mob safe to counterattack.

    Enforces the mage no-overlevel iron law (`target_level <= player_level + 1` whenever
    `player_level > 0`), while refusing elites, high-HP bosses, and (when `require_in_range`
    is True) out-of-range units so those go straight to Frost Nova + retreat.
    """
    player_lvl = int(state.get('level', 12) or 12)
    if player_lvl >= 16:
        max_lvl = player_lvl + 1
        max_hp_cap = 550
    elif player_lvl >= 13:
        max_lvl = max(10, player_lvl - 1)
        max_hp_cap = 360
    else:
        max_lvl = max(10, player_lvl - 1)
        max_hp_cap = 210
    if player_lvl > 0:
        max_lvl = min(max_lvl, player_lvl + 1)
    return bool(
        state.get('target_exists')
        and state.get('target_attackable')
        and not state.get('target_dead')
        and state.get('target_class') == 1
        and 1 <= state.get('target_level', 0) <= max_lvl
        and 0 < state.get('target_health', 0) <= state.get('target_max_health', 0) <= max_hp_cap
        and (not require_in_range or state.get('spell_range') == 1)
    )


def wilderness_actionable_attacker(state, multiple):
    """Frame-only check for counterattacking a bound single wilderness ambusher."""
    if (state.get('speed') or state.get('casting') or state.get('chat_open')
            or state.get('game_menu') or below_retreat_health(state)
            or state.get('power', 0) < 35 or not state.get('spell_learned')
            or not wilderness_counterattack_target(state)):
        return None
    guid = attacker_binding(state)
    return guid if guid and not multiple(state, guid) else None


def acquire_wilderness_attacker(state, *, read, send, running, multiple,
                                hover_guid=None, select_hovered=None,
                                budget=1.8, rear_turn=True,
                                clock=time.monotonic, sleep=time.sleep,
                                lease_type=TimedKey):
    """Bind a wilderness ambusher for counterattack-first defense, including rear ambushers.

    Tries up to 3 front-cone Tab selections; if a single healthy ambush is still
    unbound (commonly a melee mob attacking from behind outside WoW's front Tab cone),
    turns 180 degrees once and re-Tabs so counterattack succeeds instead of fleeing.
    """
    deadline = clock() + budget
    previous = None
    next_select = 0.0
    tabs = 0
    max_tabs = 3
    turned_rear = False
    clicked = False
    player = state['player_guid']

    while running() and clock() < deadline:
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
            if below_retreat_health(state) or state['power'] < 35:
                return state, None, 'health_or_mana'

            bound = attacker_binding(state)
            incoming = state.get('attacker_guid', ZERO)
            recent = (
                incoming != ZERO
                and state.get('attacker_serial')
                and (state['game_ms'] - state.get('attacker_at', 0)) % (1 << 32) <= 2500
            )
            known = bound or (incoming if recent else None)
            if known and multiple(state, known):
                return state, None, 'multiple_attackers'
            if bound:
                if not wilderness_counterattack_target(state, require_in_range=False):
                    return state, None, 'attacker_not_eligible'
                if state.get('spell_range') == 1 and not state['speed'] and not state['casting']:
                    reason = 'attacker_bound_after_180' if turned_rear else 'attacker_bound'
                    return state, bound, reason
                # Eligible single mob is temporarily at spell_range==0 (charging in):
                # wait inside the remaining budget instead of immediately fleeing for 25s at full HP.
                sleep(0.05)
                if not running() or clock() >= deadline:
                    break
                state = read()
                continue

            if not state['speed'] and not state['casting'] and clock() >= next_select:
                hover = hover_guid(state) if hover_guid and not clicked else None
                if hover and select_hovered and select_hovered(state):
                    clicked = True
                    next_select = clock() + 0.20
                elif tabs < max_tabs:
                    _tap(send, 0x09, sleep, lease_type)
                    tabs += 1
                    next_select = clock() + 0.18
                elif rear_turn and not turned_rear and clock() + 0.55 < deadline:
                    turned_rear = True
                    goal = (state['facing'] + math.pi) % math.tau
                    confirmed, _ = turn_and_confirm(
                        goal,
                        state,
                        read=read,
                        send=send,
                        allowed=lambda s: (
                            running() and not s['dead'] and s['combat']
                            and not s['chat_open'] and not s['game_menu']
                            and not below_retreat_health(s)
                        ),
                        deadline=min(deadline, clock() + 1.15),
                        clock=clock,
                        lease_type=lease_type,
                        tolerance=0.25,
                    )
                    if confirmed is not None:
                        state = confirmed
                    max_tabs = tabs + 2
                    next_select = clock()
                    continue

        sleep(0.025)
        if not running() or clock() >= deadline:
            break
        state = read()
    return state, None, 'binding_timeout' if running() else 'owner_interrupted'


def handle_ambush(state, origin, *, ambush_state, read, send, running,
                  multiple, nova_tracker=None, heading_fn=None, in_bounds=None,
                  action_bar=None, facing_offsets=OPPOSITE_THEN_SIDES,
                  hover_guid=None, select_hovered=None, max_run_s=35.0,
                  prev_escape_heading=None, max_turn_rad=math.pi / 2,
                  clock=time.monotonic, sleep=time.sleep, lease_type=TimedKey):
    """Unified counterattack-first wilderness ambush handler.

    Order of priority:
      1. Bind single ordinary ambusher (front Tab + 180 deg rear check) and
         counterattack FIRST with Fireball + Fire Blast (`engage_single_target`).
      2. Fall back to hotkey Frost Nova (`7`) + single-turn W escape (`retreat_with_nova`)
         only on multi-add, <30% HP, high-level/elite mob, or unresolved fight.
    """
    bar = action_bar or ActionBarConfig()
    if not running() or state['dead'] or not state['combat']:
        return dict(state=state, actions=[], origin=origin)
    if state.get('chat_open') or state.get('game_menu'):
        return dict(state=state, actions=[], origin=origin, decision='ui_busy')

    def acquire(s):
        return acquire_wilderness_attacker(
            s,
            read=read,
            send=send,
            running=running,
            multiple=multiple,
            hover_guid=hover_guid,
            select_hovered=select_hovered,
            budget=2.2,
            rear_turn=True,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )

    def fight_fn(s, guid):
        res = engage_single_target(
            s,
            guid,
            read=read,
            send=send,
            running=running,
            multiple=multiple,
            action_bar=bar,
            require_attacker=True,
            compact_defense=True,
            facing_offsets=facing_offsets,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        return res.after

    last_retreat = [None]

    def retreat_fn(s):
        res = retreat_with_nova(
            s,
            read=read,
            send=send,
            running=running,
            nova_tracker=nova_tracker,
            heading_fn=heading_fn,
            in_bounds=in_bounds,
            allow_nova=True,
            prev_escape_heading=prev_escape_heading,
            max_turn_rad=max_turn_rad,
            action_bar=bar,
            max_run_s=max_run_s,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
        )
        last_retreat[0] = res
        return res['after']

    out = ambush_state.respond(
        state,
        acquire=acquire,
        fight=fight_fn,
        retreat=retreat_fn,
        running=running,
        recheck=lambda s: wilderness_actionable_attacker(s, multiple),
    )
    out['origin'] = origin
    if last_retreat[0] is not None:
        out['retreat'] = last_retreat[0]
    return out


def _tap(send, vk, sleep, lease_type):
    with lease_type(lambda down: send(vk, down), 0.065):
        sleep(0.065)
