"""Unified lifecycle recovery: world login, dynamic corpse run, closed-loop accept, exit, and logout.

Replaces the ad-hoc `lakeghost.py` + `enter_passive_1121.py` + `accept_current_resurrect.py`
stack with composable functions that:
  1. Never hardcode a single historical corpse coordinate (reads live `corpse_x/y`).
  2. Immediately stop walking as soon as v19 `corpse_popup_state in (1, 2)` appears.
  3. Aim and click `Accept` via the closed-loop relative cursor servo (`wowclient.cursor`),
     automatically recovering out-of-bounds `(8192, -5596)` internal cursors.
  4. Pre-align ghost facing toward the open exit BEFORE clicking Accept, immediately
     run out on the first alive frame, defend with hotkey Frost Nova (`4`) + `AmbushResponse`
     if aggroed at half HP, and certify 32s continuous quiet survival via `SurvivalWatch`.
  5. Log out safely via UI menu buttons (`MainMenuMicroButton` -> `GameMenuButtonLogout`),
     never pressing Esc on fullscreen or login screens.
"""
import time

from client_ambush_response import AmbushResponse
from client_frame_guard import FrameGuard
from client_live_state import name_hash
from client_read_fresh import find_logout_button, game_menu_open
from client_resurrection import accept_once
from client_survival_watch import SurvivalWatch
from client_timed_key import TimedKey

from .combat import NovaTracker, ensure_frost_armor, handle_ambush, retreat_with_nova
from .constants import (
    ActionBarConfig,
    HASH_STATIC_POPUP_BUTTON1,
    HASH_ZONE_ELWYNN_FOREST,
    PLAYER_GUID_PROBEHUMAN,
    SCREEN_MAIN_MENU_BUTTON,
    SCREEN_MENU_RETURN_BUTTON,
    VK_RETURN,
)
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui
from .navigation import (
    EASTVALE_GRASS_TO_WEST_EXIT,
    EASTVALE_GY_TO_GRASS_WAYPOINTS,
    eastvale_safe_escape_bounds,
    eastvale_safe_escape_heading,
    follow_waypoints,
    heading_to,
    trim_waypoints_from_position,
    turn_to,
    walk_to_waypoint,
    xy,
)
from .targeting import loot_corpse_by_guid, rest_until_ready
from .telemetry import wait_advancing_frames


def selection_screen_matches(image, reference, max_channel_diff=3.0):
    """Recognize the selected character on character-select UI (ignoring animated 3D scene)."""
    from PIL import ImageChops, ImageStat

    if image is None or reference is None or image.size != (1920, 1080) or reference.size != image.size:
        return False
    for box in ((880, 980, 1036, 1004), (1577, 440, 1711, 485), (1707, 1011, 1850, 1027)):
        diff = ImageChops.difference(image.crop(box).convert('RGB'), reference.crop(box).convert('RGB'))
        if max(ImageStat.Stat(diff).mean) > max_channel_diff:
            return False
    return True


def enter_world_from_selection(runtime, *, reference_image, expect_ghost=False,
                               timeout=15.0, desktop_check=None):
    """Verify selected character on char-select, send one Enter, and wait for 3 world frames.

    If the client is already in-world (does not match `reference_image`), skips sending
    Enter and directly validates 3 advancing world frames.
    """
    from .telemetry import is_interactive_desktop_ready

    rec = dict(enter_sent=False, result='failed')
    if desktop_check is not None:
        desktop_ok = desktop_check()
    else:
        desktop_ok = is_interactive_desktop_ready()
    if not desktop_ok:
        rec['result'] = 'interactive_desktop_unavailable'
        return rec

    if not runtime.telemetry.display_check()['ready']:
        rec['result'] = 'game_display_unavailable'
        return rec

    runtime.phase('world_entry_preflight')
    image = runtime.telemetry.capture()
    runtime.io.capture(lambda: image, 'entry_before.png')
    on_selection = selection_screen_matches(image, reference_image) if reference_image is not None else False
    rec['on_selection_screen'] = on_selection

    if on_selection:
        if not runtime.running or not runtime.telemetry.display_check()['ready']:
            rec['result'] = 'entry_not_safe'
            return rec
        if runtime.input_backend.modifier_held():
            rec['result'] = 'modifier_key_held'
            return rec
        rec['enter_sent'] = True
        rec['enter_sent_mono'] = runtime.clock()
        runtime.tap_key(VK_RETURN, require_fresh=False)

    runtime.phase('world_entry_wait_frames')

    def expected_state(s):
        if expect_ghost:
            return bool(
                s['dead']
                and s['health'] == 1
                and s['corpse_exists']
                and not (s['combat'] or s['speed'] or s['chat_open'] or s['game_menu'])
            )
        return bool(not s['dead'] and not s['chat_open'] and not s['game_menu'])

    frames, err = wait_advancing_frames(
        lambda: runtime.read(allow_ui_open=True),
        count=3,
        predicate=expected_state,
        timeout=timeout if on_selection else 4.0,
        running=lambda: runtime.running,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    if frames:
        rec['first_world_frame_mono'] = runtime.clock()
        rec['state'] = frames[-1]
    if err is not None:
        rec['result'] = 'world_frame_timeout' if err == 'timeout' else err
        return rec
    rec['ready_mono'] = runtime.clock()
    rec['result'] = 'entered_ghost' if expect_ghost else 'entered_alive'
    return rec


def release_spirit_servo(runtime, *, screen_xy=(960, 232), aim_budget=6.0, wait_ghost_s=18.0):
    """Click `Release Spirit` (`StaticPopup1Button1`) via closed-loop servo when dead & unreleased.

    Refuses to click if already a ghost (`corpse_exists == True`) or alive (`not dead`).
    Waits through the graveyard teleport loading transition until `dead and health == 1 and corpse_exists`.
    """
    runtime.phase('release_spirit_servo')

    def read_adv():
        end = runtime.clock() + 1.5
        while runtime.running and runtime.clock() < end:
            try:
                return runtime.read(allow_ui_open=True)
            except RuntimeError as exc:
                if str(exc) in ('waiting for advancing game frames', 'capture interrupted'):
                    runtime.sleep(0.05)
                    continue
                raise
        return runtime.read(allow_ui_open=True)

    state = read_adv()
    if not state['dead']:
        return dict(result='player_alive', state=state)
    if state.get('corpse_exists') and state.get('health') == 1:
        return dict(result='already_released_ghost', state=state)

    raw_xy = screen_to_raw_ui(*screen_xy)
    click_res = aim_and_click(
        raw_xy,
        read=read_adv,
        move_rel=runtime.move_mouse_rel,
        click=lambda: runtime.click_mouse('left', hold_s=0.06),
        active=lambda: runtime.running and runtime.can_send_input(),
        focus_check=lambda s: s.get('mouse_focus_hash') == HASH_STATIC_POPUP_BUTTON1 and s['dead'] and not s.get('corpse_exists'),
        tolerance=5.0,
        max_steps=32,
        budget=aim_budget,
        strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    if not click_res.ok:
        return dict(result='release_click_' + click_res.reason, steps=click_res.steps, state=click_res.state)

    deadline = runtime.clock() + wait_ghost_s
    last_st = click_res.state
    while runtime.running and runtime.clock() < deadline:
        runtime.sleep(0.15)
        try:
            st = runtime.read(allow_ui_open=True)
        except RuntimeError:
            continue
        last_st = st
        if st['dead'] and st.get('health') == 1 and st.get('corpse_exists'):
            runtime.io.capture(runtime.telemetry.capture, 'ghost_graveyard.png')
            return dict(
                result='released_to_graveyard',
                pos=list(xy(st)),
                corpse=[st['corpse_x'], st['corpse_y']],
                zone_hash=st.get('zone_hash'),
                subzone_hash=st.get('subzone_hash'),
                state=st,
            )
    return dict(result='ghost_wait_timeout', state=last_st)


def accept_corpse_popup_servo(runtime, *, inspect=False, countdown_timeout=65.0,
                              aim_budget=5.0, max_steps=32):
    """Accept a v19-verified `Resurrect now?` popup using closed-loop relative cursor servo.

    Fixes the 12-01 `SetCursorPos` -> `(8192, -5596)` cursor desync bug by servoing
    directly in WoW's native raw UI space (`corpse_popup_x/y` vs `ui_cursor_x/y`).
    """
    state = runtime.wait_ready(allow_ui_open=True)
    if 'corpse_popup_state' not in state:
        return dict(result='corpse_popup_telemetry_unavailable', submitted=False, state=state)

    # Wait out server resurrection countdown (`corpse_popup_state == 1`) if active.
    if state['corpse_popup_state'] == 1:
        runtime.phase('corpse_popup_countdown')
        end = runtime.clock() + countdown_timeout
        while runtime.running and runtime.clock() < end:
            state = runtime.read(allow_ui_open=True)
            if not state['dead'] or not state['corpse_exists']:
                return dict(result='ghost_state_changed', submitted=False, state=state)
            if state['corpse_popup_state'] == 2:
                break
            if state['corpse_popup_state'] == 0:
                return dict(result='popup_disappeared_during_countdown', submitted=False, state=state)
            runtime.sleep(0.25)

    def read_accept():
        # Clicking Accept can cause a brief client render hitch (>0.7s) while
        # exiting the ghost shader, tripping FrameGuard into 2-frame recovery.
        # Retry only that transient advancing-frame wait so post-click live
        # confirmation never drops control of a newly resurrected character.
        wait_end = runtime.clock() + 1.0
        while runtime.running and runtime.clock() < wait_end:
            try:
                return runtime.read(allow_ui_open=True)
            except RuntimeError as exc:
                if str(exc) != 'waiting for advancing game frames':
                    raise
                runtime.sleep(0.04)
        return runtime.read(allow_ui_open=True)

    def active():
        if not runtime.running or runtime.handed_off or runtime.command == 'stop':
            return False
        if not runtime.telemetry.display_check()['ready']:
            return False
        return True

    def locate(s):
        x, y = s.get('corpse_popup_x', 0), s.get('corpse_popup_y', 0)
        return (x, y) if (x > 0 and y > 0) else None

    aim_trace = []

    def servo_aim(raw_point):
        res = aim_ui_point(
            raw_point,
            read=read_accept,
            move_rel=runtime.move_mouse_rel,
            active=lambda: runtime.running and runtime.can_send_input(),
            focus_check=lambda s: bool(s.get('corpse_popup_focused')),
            tolerance=8.0,
            max_steps=max_steps,
            budget=aim_budget,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        aim_trace.extend(res.trace)
        return res.ok

    receipt = accept_once(
        read=read_accept,
        locate=locate,
        aim=servo_aim,
        click=lambda: runtime.click_mouse('left', hold_s=0.05),
        active=active,
        inspect=inspect,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    receipt['aim_trace'] = aim_trace
    return receipt


def certify_quiet_survival(runtime, *, required_s=32.0, max_wait_s=70.0,
                           require_full_hp=True, ambush_state=None,
                           nova_tracker=None, exit_heading_fn=None,
                           in_bounds=None, action_bar=None):
    """Certify continuous alive, out-of-combat, stationary survival via `SurvivalWatch`."""
    runtime.phase('certify_quiet_survival')
    state = runtime.wait_ready(allow_ui_open=True)
    watcher = SurvivalWatch(required=required_s, player_guid=state['player_guid'])
    ambush = ambush_state or AmbushResponse(clock=runtime.clock)
    nova = nova_tracker or NovaTracker()
    deadline = runtime.clock() + max_wait_s

    while runtime.running and runtime.clock() < deadline:
        state = runtime.read(allow_ui_open=True)
        if state['dead']:
            return dict(passed=False, reason='died_during_certification', state=state, summary=watcher.summary())
        if state['combat']:
            ambush_out = handle_ambush(
                state,
                'certify_quiet_survival',
                ambush_state=ambush,
                read=lambda: runtime.read(allow_ui_open=True),
                send=runtime.send_key,
                running=lambda: runtime.running,
                multiple=runtime.multiple_attackers,
                nova_tracker=nova,
                heading_fn=exit_heading_fn,
                in_bounds=in_bounds,
                action_bar=action_bar,
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            state = ambush_out['state']
            watcher.observe(state, runtime.clock())
            if state['dead']:
                return dict(passed=False, reason='died_after_ambush', state=state, summary=watcher.summary())
            if state['combat']:
                return dict(passed=False, reason='combat_unresolved', state=state, summary=watcher.summary())
            continue

        if require_full_hp and state['health'] < state['max_health']:
            watcher.quiet = 0.0
            watcher.last = runtime.clock()
            watcher.last_sequence = state['sequence']
        else:
            watcher.observe(state, runtime.clock())
            if watcher.passed:
                return dict(passed=True, reason='certified', state=state, summary=watcher.summary())
        runtime.sleep(0.15)

    return dict(passed=False, reason='certification_timeout', state=state, summary=watcher.summary())


def recover_corpse_and_revive(runtime, *, waypoints=EASTVALE_GY_TO_GRASS_WAYPOINTS,
                              exit_waypoints=EASTVALE_GRASS_TO_WEST_EXIT,
                              direct_corpse_approach=True,
                              expected_zone_hash=HASH_ZONE_ELWYNN_FOREST,
                              expected_corpse=None,
                              inspect_only=False,
                              certify_seconds=32.0,
                              exit_heading_fn=None,
                              in_bounds=None,
                              action_bar=None,
                              ghost_timeout=110.0,
                              exit_timeout=85.0):
    """End-to-end ghost corpse run -> pre-align -> closed-loop accept -> live exit -> 32s certify.

    Safe to call from ANY point along the ghost run — including standing directly in
    front of the corpse with `Resurrect now?` already visible!
    """
    rec = dict(legs=[], result='init')
    frames, err = wait_advancing_frames(
        lambda: runtime.read(allow_ui_open=True),
        count=3,
        timeout=4.0,
        running=lambda: runtime.running,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    if err is not None:
        rec['result'] = 'world_frame_unavailable_' + err
        return rec

    state = frames[-1]
    if not (state['dead'] and state['health'] == 1 and state['corpse_exists']):
        rec.update(result='not_released_ghost', state=state)
        return rec
    if expected_zone_hash is not None and state.get('zone_hash') != expected_zone_hash:
        rec.update(result='unexpected_zone', state=state)
        return rec
    corpse = (state['corpse_x'], state['corpse_y'])
    if expected_corpse is not None and corpse != tuple(expected_corpse):
        rec.update(result='corpse_mismatch', expected=expected_corpse, observed=corpse, state=state)
        return rec
    if 'corpse_popup_state' not in state:
        rec.update(result='corpse_popup_telemetry_unavailable', state=state)
        return rec

    rec['corpse'] = list(corpse)

    def popup_present(s):
        return s.get('corpse_popup_state') in (1, 2)

    def ghost_valid(s):
        return bool(
            runtime.running
            and s['dead']
            and s['health'] == 1
            and s['corpse_exists']
            and (s['corpse_x'], s['corpse_y']) == corpse
            and (expected_zone_hash is None or s.get('zone_hash') == expected_zone_hash)
            and not s['combat']
            and not s['chat_open']
            and not s['game_menu']
        )

    # Step 1: walk to corpse ONLY if the resurrection popup is not already visible.
    if not popup_present(state):
        runtime.phase('ghost_to_corpse')
        route = []
        if waypoints:
            route.extend(trim_waypoints_from_position(waypoints, xy(state)))
        if direct_corpse_approach:
            route.append(corpse)
        ok, walk_reason, state, leg_records = follow_waypoints(
            route,
            state,
            read=lambda: runtime.read(allow_ui_open=True),
            send=runtime.send_key,
            allowed=ghost_valid,
            stop_if=popup_present,
            arrival_radius=0.00045,
            detour_strafe=True,
            ghost=True,
            total_timeout=ghost_timeout,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        rec['legs'] = leg_records
        if not popup_present(state):
            rec.update(result='corpse_approach_' + walk_reason, final=state)
            return rec

    # Step 2: pre-align facing toward the first exit waypoint while still a safe ghost.
    if exit_waypoints and not inspect_only:
        runtime.phase('ghost_prealign_exit')
        exit_route = trim_waypoints_from_position(exit_waypoints, xy(state))
        if exit_route:
            face_out = heading_to(xy(state), exit_route[0])
            turn_to(
                face_out,
                state,
                read=lambda: runtime.read(allow_ui_open=True),
                send=runtime.send_key,
                allowed=ghost_valid,
                tolerance=0.14,
                timeout=2.5,
                clock=runtime.clock,
            )
            state = runtime.read(allow_ui_open=True)

    # Step 3: closed-loop relative cursor accept.
    runtime.phase('corpse_popup_accept')
    receipt = rec['resurrection'] = accept_corpse_popup_servo(runtime, inspect=inspect_only)
    if inspect_only:
        rec['result'] = receipt['result']
        rec['final'] = runtime.latest
        return rec
    if receipt['result'] != 'resurrected':
        rec['result'] = receipt['result']
        rec['final'] = runtime.latest
        return rec

    state = receipt['alive']
    rec['accepted'] = state

    # Step 4: immediate live exit with ambush + hotkey Frost Nova defense.
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker((action_bar or ActionBarConfig()).nova_cooldown_s)

    if exit_waypoints:
        runtime.phase('live_corpse_exit')
        exit_route = trim_waypoints_from_position(exit_waypoints, xy(state))
        exit_deadline = runtime.clock() + exit_timeout
        for goal in exit_route:
            while runtime.running and runtime.clock() < exit_deadline and not state['dead']:
                if state['combat']:
                    if state['health'] < (state['max_health'] * 0.70):
                        # Freshly resurrected at ~50% HP with no Frost Armor: fire instant Frost Nova
                        # and sprint along the verified exit vector instead of hard-casting in melee.
                        esc = retreat_with_nova(
                            state,
                            read=lambda: runtime.read(allow_ui_open=True),
                            send=runtime.send_key,
                            running=lambda: runtime.running,
                            nova_tracker=nova,
                            heading_fn=exit_heading_fn or (lambda s: heading_to(xy(s), goal)),
                            in_bounds=in_bounds,
                            allow_nova=True,
                            action_bar=action_bar,
                            clock=runtime.clock,
                            sleep=runtime.sleep,
                        )
                        ambush_out = dict(state=esc['after'], actions=['retreat'], decision='half_hp_resurrect_escape', origin='live_corpse_exit', escape=esc)
                    else:
                        ambush_out = handle_ambush(
                            state,
                            'live_corpse_exit',
                            ambush_state=ambush,
                            read=lambda: runtime.read(allow_ui_open=True),
                            send=runtime.send_key,
                            running=lambda: runtime.running,
                            multiple=runtime.multiple_attackers,
                            nova_tracker=nova,
                            heading_fn=exit_heading_fn or (lambda s: heading_to(xy(s), goal)),
                            in_bounds=in_bounds,
                            action_bar=action_bar,
                            clock=runtime.clock,
                            sleep=runtime.sleep,
                        )
                    state = ambush_out['state']
                    rec.setdefault('exit_ambushes', []).append(ambush_out)
                    if state['dead']:
                        rec.update(result='died_on_live_exit', final=state)
                        return rec
                    if state['combat']:
                        rec.update(result='exit_combat_unresolved', final=state)
                        return rec
                    continue

                leg = walk_to_waypoint(
                    goal,
                    state,
                    read=lambda: runtime.read(allow_ui_open=True),
                    send=runtime.send_key,
                    allowed=lambda s: runtime.running and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                    arrival_radius=0.00095,
                    heading_tolerance=0.14,
                    stop_if=lambda s: bool(s['combat']),
                    detour_strafe=True,
                    max_step_s=0.65,
                    timeout=max(1.0, exit_deadline - runtime.clock()),
                    ghost=False,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                )
                state = leg.state
                if state['combat']:
                    continue
                if leg.reached:
                    break
                rec.update(result='live_exit_' + leg.reason, final=state)
                return rec
            if state['dead']:
                rec.update(result='died_on_live_exit', final=state)
                return rec

    # Step 5: 32-second continuous quiet certification.
    if certify_seconds > 0:
        cert = rec['certification'] = certify_quiet_survival(
            runtime,
            required_s=certify_seconds,
            ambush_state=ambush,
            nova_tracker=nova,
            exit_heading_fn=exit_heading_fn,
            in_bounds=in_bounds,
            action_bar=action_bar,
        )
        rec['final'] = cert['state']
        rec['result'] = 'revived_safe' if cert['passed'] else cert['reason']
        return rec

    rec.update(result='revived_unverified', final=state)
    return rec


def walk_route_guarded(runtime, waypoints, *, action_bar=None, cast_armor=True,
                       arrival_radius=0.00095, timeout=120.0,
                       exit_heading_fn=None, in_bounds=None,
                       stop_if=None, snap_every=0,
                       max_stalls=3, detour_strafe=True, max_step_s=0.85,
                       trim_start=True, rest_after_ambush=True,
                       lease_type=TimedKey):
    """Walk a verified live route with automatic Frost Armor buff and ambush defense.

    Resets `AmbushResponse` budgets after 10s of continuous peaceful travel so multi-minute
    inter-zone road transits (e.g. Eastvale -> Goldshire) can defend multiple separate
    roadside ambushes cleanly without running out of budget.
    """
    state = runtime.wait_ready()
    rec = dict(result='init', waypoints=[list(p) for p in waypoints], legs=[], ambushes=[], armor=None)
    if state['dead']:
        rec.update(result='player_dead', final=state)
        return rec

    bar = action_bar or ActionBarConfig()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)
    out_of_combat_since = runtime.clock()

    def reset_ambush_if_peaceful(cur_state):
        nonlocal out_of_combat_since
        if cur_state['combat'] or cur_state['dead']:
            out_of_combat_since = None
            return
        ambush.observe_clear(cur_state)
        now = runtime.clock()
        if out_of_combat_since is None:
            out_of_combat_since = now
        elif (ambush.fight_used or ambush.retreat_used) and (now - out_of_combat_since) >= 1.5:
            ambush.fight_used = False
            ambush.retreat_used = False
            ambush.recheck_until = None
            ambush.recheck_token = None
            ambush.recheck_player = None

    if cast_armor and not state['combat']:
        rec['armor'] = ensure_frost_armor(
            state,
            read=runtime.read,
            send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
            action_bar=bar,
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        state = rec['armor']['after']

    route = (
        trim_waypoints_from_position(waypoints, xy(state), arrival_radius=arrival_radius)
        if trim_start else list(waypoints)
    )
    deadline = runtime.clock() + timeout
    runtime.phase('walk_route_guarded')

    for idx, goal in enumerate(route, start=1):
        while runtime.running and runtime.clock() < deadline and not state['dead']:
            if stop_if is not None and stop_if(state):
                rec.update(result='stop_condition', final=state)
                return rec
            if state['combat']:
                out_of_combat_since = None
                out = handle_ambush(
                    state,
                    'walk_route_guarded',
                    ambush_state=ambush,
                    read=runtime.read,
                    send=runtime.send_key,
                    running=lambda: runtime.running,
                    multiple=runtime.multiple_attackers,
                    nova_tracker=nova,
                    heading_fn=exit_heading_fn or (lambda s: heading_to(xy(s), goal)),
                    in_bounds=in_bounds,
                    action_bar=bar,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
                state = out['state']
                rec['ambushes'].append(out)
                if state['dead']:
                    rec.update(result='died_on_route', final=state)
                    return rec
                if state['combat']:
                    rec.update(result='route_combat_unresolved', final=state)
                    return rec
                reset_ambush_if_peaceful(state)
                if rest_after_ambush and runtime.running and runtime.clock() < deadline:
                    state = rest_until_ready(
                        runtime,
                        min_hp_pct=85,
                        min_mana=220,
                        action_bar=bar,
                        timeout=min(25.0, max(1.0, deadline - runtime.clock())),
                    )
                    if state['dead']:
                        rec.update(result='died_on_route', final=state)
                        return rec
                    if not state['combat']:
                        ambush.fight_used = False
                        ambush.retreat_used = False
                        ambush.recheck_until = None
                        ambush.recheck_token = None
                        ambush.recheck_player = None
                    runtime.phase('walk_route_guarded')
                continue

            reset_ambush_if_peaceful(state)
            leg = walk_to_waypoint(
                goal,
                state,
                read=runtime.read,
                send=runtime.send_key,
                allowed=lambda s: runtime.running and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                arrival_radius=arrival_radius,
                heading_tolerance=0.14,
                stop_if=lambda s: bool(s['combat']) or (stop_if is not None and bool(stop_if(s))),
                max_stalls=max_stalls,
                detour_strafe=detour_strafe,
                max_step_s=max_step_s,
                timeout=max(1.0, deadline - runtime.clock()),
                ghost=False,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            state = leg.state
            rec['legs'].append(dict(goal=list(goal), reached=leg.reached, reason=leg.reason, pos=list(xy(state)), zone_hash=state.get('zone_hash'), subzone_hash=state.get('subzone_hash')))
            if state['combat']:
                continue
            if stop_if is not None and stop_if(state):
                rec.update(result='stop_condition', final=state)
                return rec
            reset_ambush_if_peaceful(state)
            if leg.reached:
                if snap_every and (idx % snap_every == 0):
                    runtime.io.capture(runtime.telemetry.capture, f'wp_{idx:02d}.png')
                break
            rec.update(result='route_' + leg.reason, final=state)
            return rec
        if state['dead']:
            rec.update(result='died_on_route', final=state)
            return rec

    rec.update(result='completed' if runtime.running else 'interrupted', final=state)
    return rec


def _read_fresh_for_safety(runtime, *, allow_ui_open=True, timeout=2.0, active_fn=None):
    """Read a fresh world frame, retrying transient advancing-frame or strip-occlusion hiccups."""
    is_active = active_fn or (lambda: not runtime.handed_off and runtime.command != 'stop')
    deadline = runtime.clock() + timeout
    nudged = False
    last_exc = None
    while is_active() and runtime.clock() < deadline:
        try:
            return runtime.read(allow_ui_open=allow_ui_open)
        except RuntimeError as exc:
            last_exc = exc
            msg = str(exc)
            if msg == 'waiting for advancing game frames':
                runtime.sleep(0.04)
                continue
            if msg == 'capture interrupted' and not nudged and runtime.telemetry.display_check()['ready']:
                nudged = True
                runtime.input_backend.move_mouse_rel(0, -60)
                runtime.sleep(0.08)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return runtime.read(allow_ui_open=allow_ui_open)


def _close_game_menu(runtime, *, active, strip_nudge, can_act=None):
    """Close WoW's GameMenu via `GameMenuButtonContinue` (never pressing Esc)."""
    is_alive = can_act or (lambda: not runtime.handed_off and runtime.command != 'stop')
    try:
        _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_alive)
    except RuntimeError:
        return runtime.latest
    cont_hash = name_hash('GameMenuButtonContinue')

    def click_and_retract():
        runtime.click_mouse('left')
        # Return-to-Game sits right over the 7px telemetry strip; retract cursor upward immediately.
        runtime.move_mouse_rel(0, -65, require_fresh=False)

    res = aim_and_click(
        screen_to_raw_ui(*SCREEN_MENU_RETURN_BUTTON),
        read=lambda: _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.2, active_fn=is_alive),
        move_rel=runtime.move_mouse_rel,
        click=click_and_retract,
        active=active,
        focus_check=lambda s: s.get('mouse_focus_hash') == cont_hash,
        strip_nudge=strip_nudge,
        budget=2.2,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    if not res.ok:
        # Even if aiming failed near the strip, retract cursor upward so telemetry stays readable.
        if runtime.telemetry.display_check()['ready']:
            runtime.move_mouse_rel(0, -65, require_fresh=False)
    if res.ok:
        end = runtime.clock() + 1.2
        while is_alive() and runtime.clock() < end:
            try:
                st = runtime.read(allow_ui_open=True)
            except RuntimeError:
                runtime.sleep(0.04)
                continue
            if not st.get('game_menu'):
                return st
            runtime.sleep(0.04)
    return runtime.latest


def _drain_combat_first(runtime, *, ambush_state, nova_tracker, action_bar,
                        escape_heading_fn, escape_bounds_fn, origin,
                        max_rounds=3, active_fn=None, lease_type=TimedKey):
    """Counterattack-first combat drain: never abandon an active wilderness fight."""
    is_active = active_fn or (lambda: not runtime.handed_off and runtime.command != 'stop')
    bar = action_bar or ActionBarConfig()
    ambushes = []
    state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.0, active_fn=is_active)

    def active_input():
        return is_active() and runtime.can_send_input()

    def strip_nudge(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    for round_idx in range(max_rounds):
        if not is_active() or state['dead'] or not state['combat']:
            break
        if state.get('game_menu'):
            _close_game_menu(runtime, active=active_input, strip_nudge=strip_nudge)
            state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active)
            if state['dead'] or not state['combat']:
                break

        before_xp = state.get('xp', 0)
        before_lvl = state.get('level', 0)
        before_max = state.get('xp_max', 0)
        runtime.phase(f'{origin}_ambush_defense')
        out = handle_ambush(
            state,
            f'{origin}_round_{round_idx + 1}',
            ambush_state=ambush_state,
            read=lambda: _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active),
            send=runtime.send_key,
            running=is_active,
            multiple=runtime.multiple_attackers,
            nova_tracker=nova_tracker,
            heading_fn=escape_heading_fn,
            in_bounds=escape_bounds_fn,
            action_bar=bar,
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        state = out['state']
        if state.get('level', 0) == before_lvl:
            xp_gain = max(0, state.get('xp', 0) - before_xp)
        else:
            xp_gain = max(0, before_max - before_xp + state.get('xp', 0))
        out['xp_gain'] = xp_gain
        if xp_gain > 0:
            runtime.last_gain = dict(at=time.time(), xp=xp_gain, guid=state.get('attacker_guid'))
        ambushes.append(out)
        if state['dead']:
            break
        if not state['combat']:
            ambush_state.observe_clear(state)
            break
        # If combat continues after one AmbushResponse cycle, re-read fresh frame before next round.
        runtime.sleep(0.15)
        state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active)
        if not state['combat']:
            ambush_state.observe_clear(state)
            break
        # Allow a fresh defense cycle if a brand-new add engaged after clearing/retreating.
        ambush_state.fight_used = False
        ambush_state.retreat_used = False

    return state, ambushes


def logout_via_menu(runtime, *, selection_reference, allow_open_menu=False,
                    confirm_timeout=32.0, defend_on_combat=True,
                    action_bar=None,
                    escape_heading_fn=eastvale_safe_escape_heading,
                    escape_bounds_fn=eastvale_safe_escape_bounds,
                    max_combat_retries=3, lease_type=TimedKey):
    """Safe normal logout via UI buttons (`MainMenuMicroButton` -> `GameMenuButtonLogout`).

    Never presses Esc (which minimizes fullscreen WoW 3.3.5a and closes the client on
    login screens). Uses the closed-loop relative cursor servo for every click and
    requires positive character-selection screen match rather than telemetry loss alone.
    When `defend_on_combat=True` (default), any ambush before opening the menu, while
    the menu is open, or during the 20s wilderness logout countdown is counterattacked
    FIRST (`handle_ambush`), after which logout is retried until confirmed.
    """
    runtime.phase('safe_menu_logout')
    rec = dict(result='quiet_precondition', quiet_frames=[], submitted=False, ambushes=[])

    expected_guid = runtime.telemetry.expected_player_guid or PLAYER_GUID_PROBEHUMAN
    bar = action_bar or ActionBarConfig()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)

    def can_act():
        return not runtime.handed_off and runtime.command != 'stop'

    def active():
        return can_act() and runtime.can_send_input()

    def strip_nudge(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    attempt = 0

    def quiet(s):
        return bool(
            can_act()
            and s.get('player_guid') == expected_guid
            and (allow_open_menu or attempt > 0 or not s.get('game_menu'))
            and not any(s.get(k) for k in ('combat', 'dead', 'speed', 'casting', 'chat_open', 'loot_shown'))
        )

    for attempt in range(max_combat_retries + 1):
        if not can_act():
            rec['result'] = 'stopped_before_logout'
            return rec

        # Check current live state first; if already at char-select, confirm immediately.
        try:
            probe_state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.0, active_fn=can_act)
        except (RuntimeError, ValueError) as exc:
            rec['last_read_error'] = str(exc)
            if selection_reference is not None and runtime.telemetry.display_check()['ready']:
                check_img = runtime.telemetry.capture()
                if selection_screen_matches(check_img, selection_reference):
                    runtime.io.capture(lambda: check_img, 'logged_out.png')
                    rec['result'] = 'character_selection_confirmed'
                    return rec
            if attempt >= max_combat_retries:
                return rec
            runtime.sleep(0.15)
            continue

        if probe_state['dead']:
            rec['result'] = 'logout_blocked_player_dead'
            rec['last_world_frame'] = probe_state
            return rec

        if probe_state.get('chat_open') and not probe_state['combat']:
            runtime.tap_key(VK_RETURN)
            runtime.sleep(0.15)
            continue

        if probe_state['combat']:
            if not defend_on_combat:
                rec['result'] = 'quiet_precondition'
                rec['last_world_frame'] = probe_state
                return rec
            probe_state, fought = _drain_combat_first(
                runtime,
                ambush_state=ambush,
                nova_tracker=nova,
                action_bar=bar,
                escape_heading_fn=escape_heading_fn,
                escape_bounds_fn=escape_bounds_fn,
                origin='logout_preflight',
                active_fn=can_act,
                lease_type=lease_type,
            )
            rec['ambushes'].extend(fought)
            if probe_state['dead'] or probe_state['combat']:
                rec['result'] = 'logout_interrupted_by_combat_or_death'
                rec['last_world_frame'] = probe_state
                return rec
            runtime.phase('safe_menu_logout')

        frames, err = wait_advancing_frames(
            lambda: runtime.read(allow_ui_open=True),
            count=3,
            predicate=quiet,
            timeout=4.0,
            running=can_act,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        rec['quiet_frames'] = frames
        if err is not None:
            latest = frames[-1] if frames else runtime.latest
            if defend_on_combat and latest and latest.get('combat') and not latest.get('dead'):
                after_fight, fought = _drain_combat_first(
                    runtime,
                    ambush_state=ambush,
                    nova_tracker=nova,
                    action_bar=bar,
                    escape_heading_fn=escape_heading_fn,
                    escape_bounds_fn=escape_bounds_fn,
                    origin='logout_quiet_wait',
                    active_fn=can_act,
                    lease_type=lease_type,
                )
                rec['ambushes'].extend(fought)
                if after_fight['dead'] or after_fight['combat']:
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    rec['last_world_frame'] = after_fight
                    return rec
                runtime.phase('safe_menu_logout')
                continue
            return rec

        state = frames[-1]

        # Step 1: open game menu via MainMenuMicroButton if not already open.
        if not state.get('game_menu'):
            btn_hash = name_hash('MainMenuMicroButton')
            menu_res = aim_and_click(
                screen_to_raw_ui(*SCREEN_MAIN_MENU_BUTTON),
                read=lambda: runtime.read(allow_ui_open=True),
                move_rel=runtime.move_mouse_rel,
                click=lambda: runtime.click_mouse('left'),
                active=active,
                focus_check=lambda s: s.get('mouse_focus_hash') == btn_hash and not s.get('combat') and not s.get('dead'),
                strip_nudge=strip_nudge,
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            if not menu_res.ok:
                latest = runtime.latest
                if defend_on_combat and latest and latest.get('combat') and not latest.get('dead'):
                    after_fight, fought = _drain_combat_first(
                        runtime,
                        ambush_state=ambush,
                        nova_tracker=nova,
                        action_bar=bar,
                        escape_heading_fn=escape_heading_fn,
                        escape_bounds_fn=escape_bounds_fn,
                        origin='logout_menu_aim',
                        active_fn=can_act,
                        lease_type=lease_type,
                    )
                    rec['ambushes'].extend(fought)
                    if not after_fight['dead'] and not after_fight['combat']:
                        runtime.phase('safe_menu_logout')
                        continue
                if menu_res.reason in ('frame_timeout_during_aim', 'focus_lost_before_click', 'inactive') and attempt < max_combat_retries:
                    runtime.sleep(0.18)
                    continue
                rec['result'] = 'menu_button_' + menu_res.reason
                return rec

            open_deadline = runtime.clock() + 3.0
            opened = None
            interrupted_combat = False
            while can_act() and runtime.clock() < open_deadline:
                try:
                    cand = runtime.read(allow_ui_open=True)
                except RuntimeError as exc:
                    if str(exc) == 'waiting for advancing game frames':
                        runtime.sleep(0.04)
                        continue
                    raise
                if cand.get('dead'):
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    rec['last_world_frame'] = cand
                    return rec
                if cand.get('combat'):
                    interrupted_combat = True
                    break
                if cand.get('game_menu'):
                    opened = cand
                    break
                runtime.sleep(0.05)

            if interrupted_combat:
                if not defend_on_combat:
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    return rec
                after_fight, fought = _drain_combat_first(
                    runtime,
                    ambush_state=ambush,
                    nova_tracker=nova,
                    action_bar=bar,
                    escape_heading_fn=escape_heading_fn,
                    escape_bounds_fn=escape_bounds_fn,
                    origin='logout_menu_open',
                    active_fn=can_act,
                    lease_type=lease_type,
                )
                rec['ambushes'].extend(fought)
                if after_fight['dead'] or after_fight['combat']:
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    rec['last_world_frame'] = after_fight
                    return rec
                runtime.phase('safe_menu_logout')
                continue

            if opened is None:
                rec['result'] = 'menu_open_unconfirmed'
                return rec
            state = opened

        # Step 2: locate Logout button on current frame image, aim via servo, verify focus, click once.
        img = runtime.last_image
        runtime.io.capture(lambda: img, 'logout_menu.png')
        logout_screen = find_logout_button(img) if (img is not None and game_menu_open(img)) else None
        if logout_screen is None:
            rec['result'] = 'logout_button_not_detected'
            return rec

        logout_hash = name_hash('GameMenuButtonLogout')
        click_res = aim_and_click(
            screen_to_raw_ui(*logout_screen),
            read=lambda: runtime.read(allow_ui_open=True),
            move_rel=runtime.move_mouse_rel,
            click=lambda: runtime.click_mouse('left'),
            active=active,
            focus_check=lambda s: s.get('mouse_focus_hash') == logout_hash and not s.get('combat') and not s.get('dead'),
            strip_nudge=strip_nudge,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        if not click_res.ok:
            latest = runtime.latest
            if defend_on_combat and latest and latest.get('combat') and not latest.get('dead'):
                _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                after_fight, fought = _drain_combat_first(
                    runtime,
                    ambush_state=ambush,
                    nova_tracker=nova,
                    action_bar=bar,
                    escape_heading_fn=escape_heading_fn,
                    escape_bounds_fn=escape_bounds_fn,
                    origin='logout_click_ambush',
                    active_fn=can_act,
                    lease_type=lease_type,
                )
                rec['ambushes'].extend(fought)
                if not after_fight['dead'] and not after_fight['combat']:
                    runtime.phase('safe_menu_logout')
                    continue
            retryable_aim = (
                'frame_timeout_during_aim',
                'focus_lost_before_click',
                'focus_mismatch_at_target',
                'step_budget_exhausted',
                'budget_exhausted',
                'inactive',
            )
            if click_res.reason in retryable_aim and attempt < max_combat_retries:
                # Keep GameMenu open when retrying peaceful Logout aim (avoid unnecessary strip crossing).
                runtime.sleep(0.18)
                continue
            _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
            rec['result'] = 'logout_click_' + click_res.reason
            return rec

        rec['submitted'] = True
        rec['result'] = 'selection_not_confirmed'
        end = runtime.clock() + confirm_timeout
        countdown_ambushed = False
        while can_act() and runtime.clock() < end:
            try:
                state = runtime.read(allow_ui_open=True)
            except (RuntimeError, ValueError) as exc:
                rec['last_read_error'] = str(exc)
                if runtime.telemetry.display_check()['ready']:
                    check_img = runtime.telemetry.capture()
                    if selection_screen_matches(check_img, selection_reference):
                        runtime.io.capture(lambda: check_img, 'logged_out.png')
                        rec['result'] = 'character_selection_confirmed'
                        return rec
            else:
                rec['last_world_frame'] = state
                if state['dead']:
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    return rec
                if state['combat']:
                    countdown_ambushed = True
                    break
            runtime.sleep(0.18)

        if countdown_ambushed:
            if not defend_on_combat:
                rec['result'] = 'logout_interrupted_by_combat_or_death'
                return rec
            after_fight, fought = _drain_combat_first(
                runtime,
                ambush_state=ambush,
                nova_tracker=nova,
                action_bar=bar,
                escape_heading_fn=escape_heading_fn,
                escape_bounds_fn=escape_bounds_fn,
                origin='logout_countdown',
                active_fn=can_act,
                lease_type=lease_type,
            )
            rec['ambushes'].extend(fought)
            if after_fight['dead'] or after_fight['combat']:
                rec['result'] = 'logout_interrupted_by_combat_or_death'
                rec['last_world_frame'] = after_fight
                return rec
            runtime.phase('safe_menu_logout')
            continue

        return rec

    return rec


def guard_standby(runtime, *, duration_s=None, action_bar=None,
                  escape_heading_fn=eastvale_safe_escape_heading,
                  escape_bounds_fn=eastvale_safe_escape_bounds,
                  logout_on_exit=True, selection_reference=None,
                  enable_loot=True, auto_loot=False,
                  poll_s=0.10, lease_type=TimedKey):
    """Active wilderness guardian: never leave the character idle and undefended.

    Continuously monitors live frames. If an ambush occurs in the wilderness,
    counterattacks FIRST (`handle_ambush` -> Fireball + Fire Blast, falling back
    to hotkey Frost Nova + escape only on multi-add / <30% HP / high-level mob),
    loots on kill, rests back to healthy, and resumes guarding. Responds to HTTP
    `POST /logout` or `duration_s` expiry with ambush-guarded `logout_via_menu`.
    """
    bar = action_bar or ActionBarConfig()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)
    started = runtime.clock()
    deadline = (started + duration_s) if duration_s is not None else None
    rec = dict(result='running', ambushes=[], gains=[], armor=None, logout=None)

    state = runtime.wait_ready(allow_ui_open=True, running=lambda: not runtime.handed_off and runtime.command != 'stop')
    if state['dead']:
        rec.update(result='player_dead', final=state)
        return rec

    if not state['combat']:
        rec['armor'] = ensure_frost_armor(
            state,
            read=runtime.read,
            send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
            action_bar=bar,
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        state = rec['armor']['after']

    runtime.phase('guard_standby')
    while True:
        if deadline is not None and runtime.clock() >= deadline:
            break
        if runtime.command == 'logout':
            break
        state = _read_fresh_for_safety(
            runtime,
            allow_ui_open=True,
            timeout=2.0,
            active_fn=lambda: not runtime.handed_off and runtime.command != 'stop',
        )
        if state['dead']:
            rec.update(result='player_dead', final=state)
            return rec

        if state['combat']:
            after_fight, fought = _drain_combat_first(
                runtime,
                ambush_state=ambush,
                nova_tracker=nova,
                action_bar=bar,
                escape_heading_fn=escape_heading_fn,
                escape_bounds_fn=escape_bounds_fn,
                origin='guard_standby',
                active_fn=lambda: not runtime.handed_off and runtime.command != 'stop',
                lease_type=lease_type,
            )
            rec['ambushes'].extend(fought)
            state = after_fight
            for item in fought:
                if item.get('xp_gain', 0) > 0:
                    entry = dict(xp=item['xp_gain'], at_mono=runtime.clock(), origin=item.get('origin'))
                    guid = state.get('attacker_guid')
                    if enable_loot and guid and not state['combat'] and not state['dead'] and runtime.command != 'stop':
                        loot_rec = loot_corpse_by_guid(runtime, guid, auto_loot=auto_loot)
                        entry['loot'] = loot_rec.get('result')
                        state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5)
                    rec['gains'].append(entry)
            if state['dead']:
                rec.update(result='player_dead', final=state)
                return rec
            if not state['combat'] and runtime.command == 'run':
                state = rest_until_ready(
                    runtime,
                    min_hp_pct=95,
                    min_mana=300,
                    action_bar=bar,
                    timeout=min(35.0, max(1.0, (deadline - runtime.clock()) if deadline else 35.0)),
                )
            runtime.phase('guard_standby')
            runtime.persist(force=True)
            continue

        ambush.observe_clear(state)
        runtime.persist()
        if runtime.command == 'stop':
            rec.update(result='stopped_by_command', final=state)
            return rec
        runtime.sleep(poll_s)

    if logout_on_exit and selection_reference is not None and runtime.command != 'stop':
        rec['logout'] = logout_via_menu(
            runtime,
            selection_reference=selection_reference,
            allow_open_menu=True,
            defend_on_combat=True,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            lease_type=lease_type,
        )
        rec['result'] = rec['logout']['result']
        rec['final'] = rec['logout'].get('last_world_frame', runtime.latest)
        return rec

    rec.update(result='guard_completed', final=runtime.latest)
    return rec


def ensure_safe_finish(runtime, *, after='logout', selection_reference=None,
                       action_bar=None, guard_duration_s=None,
                       escape_heading_fn=eastvale_safe_escape_heading,
                       escape_bounds_fn=eastvale_safe_escape_bounds,
                       lease_type=TimedKey):
    """Mandatory post-task safety net: drain active combat FIRST, then logout or guard.

    Ensures no open-world CLI command can ever exit (on success, early boundary stop,
    or exception) leaving the character in combat or standing undefended in the field.
    """
    bar = action_bar or ActionBarConfig()
    rec = dict(after=after, result='init', ambushes=[], logout=None, guard=None)

    if runtime.handed_off or runtime.command == 'stop':
        rec['result'] = 'skipped_stopped_or_handed_off'
        return rec

    try:
        state = _read_fresh_for_safety(
            runtime,
            allow_ui_open=True,
            timeout=2.0,
            active_fn=lambda: not runtime.handed_off and runtime.command != 'stop',
        )
    except (RuntimeError, ValueError) as exc:
        rec['read_error'] = str(exc)
        if selection_reference is not None and runtime.telemetry.display_check()['ready']:
            check_img = runtime.telemetry.capture()
            if selection_screen_matches(check_img, selection_reference):
                rec['result'] = 'already_on_character_selection'
                return rec
        rec['result'] = 'telemetry_unavailable'
        return rec

    if state['dead']:
        rec.update(result='player_dead', final=state)
        return rec

    # Step 1 (ALWAYS): never exit while in combat — counterattack first!
    if state['combat']:
        ambush = AmbushResponse(clock=runtime.clock)
        nova = NovaTracker(bar.nova_cooldown_s)
        state, fought = _drain_combat_first(
            runtime,
            ambush_state=ambush,
            nova_tracker=nova,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            origin='safe_finish',
            active_fn=lambda: not runtime.handed_off and runtime.command != 'stop',
            lease_type=lease_type,
        )
        rec['ambushes'].extend(fought)
        if state['dead']:
            rec.update(result='player_dead', final=state)
            return rec
        if state['combat']:
            rec.update(result='combat_unresolved', final=state)
            return rec

    # Step 2: transition cleanly to logout or active guard_standby.
    if after == 'logout':
        if selection_reference is None:
            rec.update(result='missing_selection_reference', final=state)
            return rec
        rec['logout'] = logout_via_menu(
            runtime,
            selection_reference=selection_reference,
            allow_open_menu=True,
            defend_on_combat=True,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            lease_type=lease_type,
        )
        rec['result'] = rec['logout']['result']
        rec['final'] = rec['logout'].get('last_world_frame', runtime.latest)
        return rec

    if after == 'guard':
        rec['guard'] = guard_standby(
            runtime,
            duration_s=guard_duration_s,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            logout_on_exit=(selection_reference is not None),
            selection_reference=selection_reference,
            lease_type=lease_type,
        )
        rec['result'] = rec['guard']['result']
        rec['final'] = rec['guard'].get('final', runtime.latest)
        return rec

    rec.update(result='drained_no_logout', final=state)
    return rec
