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
from collections.abc import Sequence
import inspect
import math
import os
from pathlib import Path
import time

from client_ambush_response import AmbushResponse
from client_forward_escape import angle_error
from client_frame_guard import FrameGuard
from client_live_state import decode as decode_live_telemetry, name_hash
from client_read_fresh import find_logout_button, game_menu_open
from client_resurrection import accept_once
from client_survival_watch import SurvivalWatch
from client_timed_key import TimedKey

from .combat import NovaTracker, ensure_arcane_intellect, ensure_frost_armor, ensure_ice_barrier, handle_ambush, has_active_armor, retreat_with_nova
from .constants import (
    ELWYNN_XY_RATIO,
    ActionBarConfig,
    DEFAULT_TELEMETRY_ROWS,
    DUSKWOOD_XY_RATIO,
    HASH_STATIC_POPUP_BUTTON1,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_WESTFALL,
    PLAYER_GUID_PROBEHUMAN,
    SCREEN_MAIN_MENU_BUTTON,
    SCREEN_MENU_RETURN_BUTTON,
    VK_ESCAPE,
    VK_RETURN,
    VK_W,
    ZERO_GUID,
    ZONE_WORLD_MAP_BOUNDS,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_map_id,
    zone_norm_to_world,
    zone_xy_ratio,
)
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui
from .navigation import (
    EASTVALE_GRASS_TO_WEST_EXIT,
    EASTVALE_GY_TO_GRASS_WAYPOINTS,
    clamp_escape_heading,
    duskwood_nw_escape_bounds,
    duskwood_nw_escape_heading,
    eastvale_safe_escape_bounds,
    eastvale_safe_escape_heading,
    follow_waypoints,
    heading_to,
    is_in_water,
    is_westfall_river_dry_land,
    needs_duskwood_east_bank_return,
    project_segment,
    swim_to_duskwood_east_bank,
    trim_waypoints_from_position,
    turn_to,
    walk_to_waypoint,
    world_dist,
    xy,
)
from .rotation import BlinkTracker, EvocationTracker, IcyVeinsTracker
from .targeting import ensure_mage_ready, loot_corpse_by_guid, rest_until_ready
from .telemetry import frames_advance, wait_advancing_frames


SELECTION_STRICT_BOXES = (
    (880, 980, 1036, 1004),   # Enter World button
    (1577, 440, 1711, 485),   # Selected character slot (name / level / zone)
    (1707, 1011, 1850, 1027), # Back button
)
SELECTION_BOTTOM_ANCHOR_BOXES = (
    (62, 1005, 198, 1030),    # AddOns button
    (880, 980, 1036, 1004),   # Enter World button
    (1707, 1011, 1850, 1027), # Back button
)
SELECTION_RIGHT_UI_ANCHOR_BOXES = (
    (1656, 69, 1800, 81),     # Change Realm button (opaque 2D red button interior)
    (1632, 860, 1824, 876),   # Create New Character button (opaque 2D red button interior)
    (1538, 1012, 1695, 1024), # Delete Character button (opaque 2D red button interior)
)


def _has_live_telemetry_strip(image):
    """Return True iff ``image`` contains a valid in-world telemetry strip on DEFAULT_TELEMETRY_ROWS.

    Scans strictly ``DEFAULT_TELEMETRY_ROWS`` without triggering full-frame fallback so
    Layer 0 immediately rejects live in-world frames while keeping character-select checks fast.
    """
    if image is None or getattr(image, 'size', None) != (1920, 1080):
        return False
    try:
        decode_live_telemetry(image, rows=DEFAULT_TELEMETRY_ROWS)
        return True
    except ValueError:
        return False


def selection_screen_metrics(
    image,
    reference,
    max_channel_diff=3.0,
    *,
    max_full_diff=8.0,
    max_lighting_full_diff=40.0,
    max_lighting_anchor_diff=4.0,
):
    """Compute lightweight 4-layer character-select matching metrics and decision."""
    from PIL import ImageChops, ImageStat

    if (
        image is None
        or reference is None
        or getattr(image, 'size', None) != (1920, 1080)
        or getattr(reference, 'size', None) != image.size
    ):
        return dict(
            matched=False,
            tier='invalid_size',
            has_telemetry_strip=False,
            full_diff=None,
            strict_diffs=None,
            bottom_anchor_diffs=None,
            right_ui_anchor_diffs=None,
            max_bottom_anchor_diff=None,
            max_right_ui_anchor_diff=None,
        )

    if _has_live_telemetry_strip(image):
        return dict(
            matched=False,
            tier='telemetry_strip',
            has_telemetry_strip=True,
            full_diff=None,
            strict_diffs=None,
            bottom_anchor_diffs=None,
            right_ui_anchor_diffs=None,
            max_bottom_anchor_diff=None,
            max_right_ui_anchor_diff=None,
        )

    img_rgb = image.convert('RGB')
    ref_rgb = reference.convert('RGB')

    def _mean_max_diff(box=None):
        a = img_rgb.crop(box) if box is not None else img_rgb
        b = ref_rgb.crop(box) if box is not None else ref_rgb
        return max(ImageStat.Stat(ImageChops.difference(a, b)).mean)

    strict_diffs = [_mean_max_diff(box) for box in SELECTION_STRICT_BOXES]
    bottom_diffs = [_mean_max_diff(box) for box in SELECTION_BOTTOM_ANCHOR_BOXES]
    right_diffs = [_mean_max_diff(box) for box in SELECTION_RIGHT_UI_ANCHOR_BOXES]
    full_diff = _mean_max_diff(None)
    lighting_anchor_limit = max(max_channel_diff, max_lighting_anchor_diff)

    if all(d <= max_channel_diff for d in strict_diffs):
        matched, tier = True, 'strict_3box'
    elif full_diff <= max_full_diff and all(d <= max_channel_diff for d in bottom_diffs):
        matched, tier = True, 'bottom_anchor_mild'
    elif (
        full_diff <= max_lighting_full_diff
        and all(d <= lighting_anchor_limit for d in bottom_diffs)
        and all(d <= lighting_anchor_limit for d in right_diffs)
    ):
        matched, tier = True, 'multi_ui_lighting'
    else:
        matched, tier = False, 'mismatch'

    return dict(
        matched=matched,
        tier=tier,
        has_telemetry_strip=False,
        full_diff=round(full_diff, 3),
        strict_diffs=[round(d, 3) for d in strict_diffs],
        bottom_anchor_diffs=[round(d, 3) for d in bottom_diffs],
        right_ui_anchor_diffs=[round(d, 3) for d in right_diffs],
        max_bottom_anchor_diff=round(max(bottom_diffs), 3),
        max_right_ui_anchor_diff=round(max(right_diffs), 3),
    )


def selection_screen_matches(
    image,
    reference,
    max_channel_diff=3.0,
    *,
    max_full_diff=8.0,
    max_lighting_full_diff=40.0,
    max_lighting_anchor_diff=4.0,
):
    """Recognize the selected character on character-select UI (ignoring animated 3D scene).

    Four-layer defense against dusk/night sky lighting drift while guaranteeing zero
    in-world false positives:
      - Layer 0: Immediately returns ``False`` if ``_has_live_telemetry_strip(image)``
        decodes an active in-world telemetry strip on ``DEFAULT_TELEMETRY_ROWS``.
      - Tier 1: Original strict 3-box check (Enter World / character slot / Back)
        ``<= max_channel_diff`` (3.0).
      - Tier 2: Mild drift / level-up fallback: ``full_diff <= max_full_diff`` (8.0)
        AND ``SELECTION_BOTTOM_ANCHOR_BOXES <= max_channel_diff``.
      - Tier 3: Day/night sky lighting fallback: ``full_diff <= max_lighting_full_diff``
        (40.0) AND both ``SELECTION_BOTTOM_ANCHOR_BOXES`` and
        ``SELECTION_RIGHT_UI_ANCHOR_BOXES`` remain within
        ``max(max_channel_diff, max_lighting_anchor_diff)`` (default 4.0).
    """
    from PIL import ImageChops, ImageStat

    if (
        image is None
        or reference is None
        or getattr(image, 'size', None) != (1920, 1080)
        or getattr(reference, 'size', None) != image.size
    ):
        return False

    if _has_live_telemetry_strip(image):
        return False

    img_rgb = image.convert('RGB')
    ref_rgb = reference.convert('RGB')

    def _mean_max_diff(box=None):
        a = img_rgb.crop(box) if box is not None else img_rgb
        b = ref_rgb.crop(box) if box is not None else ref_rgb
        return max(ImageStat.Stat(ImageChops.difference(a, b)).mean)

    if all(_mean_max_diff(box) <= max_channel_diff for box in SELECTION_STRICT_BOXES):
        return True

    full_diff = _mean_max_diff(None)
    if full_diff <= max_full_diff:
        if all(_mean_max_diff(box) <= max_channel_diff for box in SELECTION_BOTTOM_ANCHOR_BOXES):
            return True

    lighting_anchor_limit = max(max_channel_diff, max_lighting_anchor_diff)
    if full_diff <= max_lighting_full_diff:
        if (
            all(_mean_max_diff(box) <= lighting_anchor_limit for box in SELECTION_BOTTOM_ANCHOR_BOXES)
            and all(_mean_max_diff(box) <= lighting_anchor_limit for box in SELECTION_RIGHT_UI_ANCHOR_BOXES)
        ):
            return True
    return False


def _resolve_selection_candidates(reference_image, *, allow_ghost_fallback=False):
    if reference_image is None:
        return []
    if isinstance(reference_image, (str, bytes, os.PathLike)) or not isinstance(reference_image, Sequence):
        candidates = [reference_image]
        if allow_ghost_fallback and isinstance(reference_image, (str, os.PathLike)):
            ref_path = Path(reference_image)
            if ref_path.name == 'park_before.png':
                ghost_sibling = ref_path.with_name('pilgrim_logout_state.png')
                if ghost_sibling.is_file():
                    candidates.append(ghost_sibling)
        return candidates
    return list(reference_image)


def _match_selection_references(image, reference_image, *, allow_ghost_fallback=False):
    """Match ``image`` against one reference or a sequence of references.

    Each candidate may be a PIL Image, a file path (``str`` / ``os.PathLike``), or ``None``.
    When ``allow_ghost_fallback=True`` and a single default ``park_before.png`` path was given,
    automatically checks sibling ``pilgrim_logout_state.png`` if present and the first missed.
    Returns ``(matched: bool, matched_index: int | None)``.
    """
    candidates = _resolve_selection_candidates(
        reference_image,
        allow_ghost_fallback=allow_ghost_fallback,
    )
    for idx, cand in enumerate(candidates):
        if cand is None:
            continue
        if isinstance(cand, (str, os.PathLike)):
            ref_path = Path(cand)
            if not ref_path.is_file():
                continue
            from PIL import Image
            with Image.open(ref_path) as raw_ref:
                ref_img = raw_ref.convert('RGB')
            matched = selection_screen_matches(image, ref_img)
        else:
            matched = selection_screen_matches(image, cand)
        if matched:
            return True, idx
    return False, None


def enter_world_from_selection(runtime, *, reference_image, expect_ghost=False,
                               allow_ghost_or_alive=False,
                               timeout=15.0, desktop_check=None):
    """Verify selected character on char-select, send one Enter, and wait for 3 world frames.

    ``reference_image`` accepts a PIL Image, a file path (``str`` / ``Path``), ``None``, or a
    sequence of candidate references checked in order (e.g. alive ``park_before.png`` + ghost
    ``pilgrim_logout_state.png`` when ``allow_ghost_or_alive=True``).

    If the client is already in-world (does not match any reference), skips sending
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
    on_selection, matched_idx = _match_selection_references(
        image,
        reference_image,
        allow_ghost_fallback=allow_ghost_or_alive,
    )
    rec['on_selection_screen'] = on_selection
    if matched_idx is not None:
        rec['matched_reference_index'] = matched_idx
    else:
        candidates = _resolve_selection_candidates(
            reference_image,
            allow_ghost_fallback=allow_ghost_or_alive,
        )
        has_strip = _has_live_telemetry_strip(image)
        cand_metrics = []
        if not has_strip:
            for idx, cand in enumerate(candidates):
                if cand is None:
                    continue
                if isinstance(cand, (str, os.PathLike)):
                    ref_path = Path(cand)
                    if not ref_path.is_file():
                        continue
                    from PIL import Image
                    with Image.open(ref_path) as raw_ref:
                        ref_img = raw_ref.convert('RGB')
                    m = selection_screen_metrics(image, ref_img)
                    ref_label = ref_path.name
                else:
                    m = selection_screen_metrics(image, cand)
                    ref_label = 'in_memory'
                cand_metrics.append(dict(index=idx, reference=ref_label, **m))
        rec['selection_match_metrics'] = dict(
            has_telemetry_strip=has_strip,
            tier='telemetry_strip' if has_strip else (cand_metrics[0]['tier'] if cand_metrics else 'no_reference'),
            candidates=cand_metrics,
        )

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
        if allow_ghost_or_alive:
            return bool(not s['chat_open'] and not s['game_menu'])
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
        rec['entered_dead'] = bool(frames[-1].get('dead'))
    if err is not None:
        rec['result'] = 'world_frame_timeout' if err == 'timeout' else err
        return rec
    rec['ready_mono'] = runtime.clock()
    if allow_ghost_or_alive:
        rec['result'] = 'entered_world'
    else:
        rec['result'] = 'entered_ghost' if expect_ghost else 'entered_alive'
    return rec


def release_spirit_servo(runtime, *, screen_xy=(960, 232), aim_budget=6.0, wait_ghost_s=18.0,
                         read_timeout=5.0, max_transient_capture_failures=3):
    """Click `Release Spirit` (`StaticPopup1Button1`) via closed-loop servo when dead & unreleased.

    Refuses to click if already a ghost (`corpse_exists == True`) or alive (`not dead`).
    Waits through the graveyard teleport loading transition until `dead and health == 1 and corpse_exists`.
    Tolerates bounded transient `capture interrupted` / advancing-frame hiccups (e.g. a 1-frame
    strip occlusion or brief render stall) instead of aborting corpse recovery immediately.
    """
    runtime.phase('release_spirit_servo')

    def read_adv():
        end = runtime.clock() + read_timeout
        capture_failures = 0
        nudged = False
        last_exc = None
        while runtime.running and runtime.clock() < end:
            try:
                return runtime.read(allow_ui_open=True)
            except RuntimeError as exc:
                last_exc = exc
                msg = str(exc)
                if msg == 'waiting for advancing game frames':
                    runtime.sleep(0.05)
                    continue
                if msg == 'capture interrupted':
                    capture_failures += 1
                    if capture_failures > max_transient_capture_failures:
                        raise
                    if not nudged and runtime.telemetry.display_check()['ready']:
                        nudged = True
                        runtime.input_backend.move_mouse_rel(0, -60)
                        runtime.sleep(0.08)
                        continue
                    runtime.sleep(0.10)
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        return runtime.read(allow_ui_open=True)

    try:
        state = read_adv()
    except (RuntimeError, ValueError) as exc:
        return dict(result='release_telemetry_unavailable', error=str(exc), state=runtime.latest)
    if not state['dead']:
        return dict(result='player_alive', state=state)
    if state.get('corpse_exists') and state.get('health') == 1:
        return dict(result='already_released_ghost', state=state)

    y_candidates = []
    for cand_y in (screen_xy[1], 232, 226, 238, 220, 244):
        if cand_y not in y_candidates:
            y_candidates.append(cand_y)
    per_try_budget = max(1.2, aim_budget / max(1, min(3, len(y_candidates))))
    aim_deadline = runtime.clock() + aim_budget
    click_res = None
    for cand_y in y_candidates:
        if not runtime.running or runtime.clock() >= aim_deadline:
            break
        raw_xy = screen_to_raw_ui(screen_xy[0], cand_y)
        rem_budget = max(0.6, min(per_try_budget, aim_deadline - runtime.clock()))
        click_res = aim_and_click(
            raw_xy,
            read=read_adv,
            move_rel=runtime.move_mouse_rel,
            click=lambda: runtime.click_mouse('left', hold_s=0.06),
            active=lambda: runtime.running and runtime.can_send_input(),
            focus_check=lambda s: s.get('mouse_focus_hash') == HASH_STATIC_POPUP_BUTTON1 and s['dead'] and not s.get('corpse_exists'),
            tolerance=5.0,
            max_steps=32,
            budget=rem_budget,
            strip_nudge=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        if click_res.ok:
            break
        st_chk = click_res.state
        if st_chk and (not st_chk.get('dead') or (st_chk.get('corpse_exists') and st_chk.get('health') == 1)):
            break
    if click_res is None or not click_res.ok:
        reason = click_res.reason if click_res is not None else 'budget_exhausted'
        steps = click_res.steps if click_res is not None else 0
        st_out = click_res.state if click_res is not None else state
        return dict(result='release_click_' + reason, steps=steps, state=st_out)

    deadline = runtime.clock() + wait_ghost_s
    last_st = click_res.state
    while runtime.running and runtime.clock() < deadline:
        runtime.sleep(0.15)
        try:
            st = runtime.read(allow_ui_open=True)
        except (RuntimeError, ValueError):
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


def _should_flee_only(state, flee_only=False):
    """True when combat defense must skip counterattack casting and flee immediately with Frost Nova."""
    if flee_only:
        return True
    if not state:
        return False
    max_hp = state.get('max_health', 0) or 0
    if max_hp > 0 and state.get('health', 0) < (max_hp * 0.70):
        return True
    if any(k in state for k in ('frost_armor', 'mage_armor', 'armor_active')):
        if not (state.get('frost_armor') or state.get('mage_armor') or state.get('armor_active')):
            return True
    return False


def _detect_gear_damaged(state, *, baseline_max_health=None):
    """Detect broken/red gear from abnormally low or dropped `max_health`."""
    max_hp = int((state or {}).get('max_health') or 0)
    level = int((state or {}).get('level') or 0)
    detail = dict(max_health=max_hp, level=level)
    if baseline_max_health and baseline_max_health > 0:
        detail['baseline_max_health'] = int(baseline_max_health)
        if max_hp > 0 and max_hp <= int(baseline_max_health * 0.90):
            detail['reason'] = 'max_health_dropped'
            return True, detail
    if level >= 15 and max_hp > 0:
        expected_floor = level * 30
        detail['expected_min_max_health'] = expected_floor
        if max_hp < expected_floor:
            detail['reason'] = 'max_health_below_level_floor'
            return True, detail
    return False, detail


def _should_use_duskwood_west_river_exit(state, expected_zone_hash, exit_heading_fn, in_bounds):
    """True when reviving on Duskwood NW west arm and west-river crossing to Westfall is enabled."""
    if not state or state.get('map_id') != 0:
        return False
    if expected_zone_hash != HASH_ZONE_DUSKWOOD and state.get('zone_hash') != HASH_ZONE_DUSKWOOD:
        return False
    uses_duskwood_escape = (
        exit_heading_fn is duskwood_nw_escape_heading
        or in_bounds is duskwood_nw_escape_bounds
        or getattr(in_bounds, 'corridor_escape_fn', None) is not None
    )
    if not uses_duskwood_escape:
        return False
    if state.get('zone_hash') == HASH_ZONE_WESTFALL:
        return True
    if state.get('zone_hash') == HASH_ZONE_DUSKWOOD:
        x, y = xy(state)
        return x <= 0.1450 and y >= 0.2850
    return False


def accept_corpse_popup_servo(runtime, *, inspect=False, countdown_timeout=135.0,
                              aim_budget=5.0, max_steps=32,
                              max_transient_capture_failures=3):
    """Accept a v19-verified `Resurrect now?` popup using closed-loop relative cursor servo.

    Fixes the 12-01 `SetCursorPos` -> `(8192, -5596)` cursor desync bug by servoing
    directly in WoW's native raw UI space (`corpse_popup_x/y` vs `ui_cursor_x/y`).
    """
    cursor_nudge_count = [0]
    last_aim_nudge_count = [0]
    popup_coord_tol = 8.0

    def _cursor_near_popup(s, pt):
        cx = s.get('ui_cursor_x')
        cy = s.get('ui_cursor_y')
        if cx is None or cy is None:
            return False
        return (
            abs(float(cx) - float(pt[0])) <= popup_coord_tol
            and abs(float(cy) - float(pt[1])) <= popup_coord_tol
        )

    def read_accept(read_timeout=3.0):
        # Clicking Accept or exiting ghost shader can cause a brief client render hitch
        # or single-frame strip decode hiccup; tolerate bounded transient retries so
        # entry and post-click live confirmation never drop control of the character.
        wait_end = runtime.clock() + read_timeout
        capture_failures = 0
        nudged = False
        last_exc = None
        while runtime.running and runtime.clock() < wait_end:
            try:
                return runtime.read(allow_ui_open=True)
            except (RuntimeError, ValueError) as exc:
                last_exc = exc
                msg = str(exc)
                if msg == 'waiting for advancing game frames':
                    runtime.sleep(0.04)
                    continue
                if isinstance(exc, ValueError) or msg == 'capture interrupted':
                    capture_failures += 1
                    if capture_failures > max_transient_capture_failures:
                        raise
                    if not nudged and runtime.telemetry.display_check()['ready']:
                        nudged = True
                        cursor_nudge_count[0] += 1
                        runtime.input_backend.move_mouse_rel(0, -60)
                        runtime.sleep(0.08)
                        continue
                    runtime.sleep(0.08)
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        return runtime.read(allow_ui_open=True)

    try:
        state = read_accept(read_timeout=5.0)
    except (RuntimeError, ValueError) as exc:
        return dict(result='accept_telemetry_unavailable', error=str(exc), submitted=False, state=runtime.latest)

    if 'corpse_popup_state' not in state:
        return dict(result='corpse_popup_telemetry_unavailable', submitted=False, state=state)

    # Wait out server resurrection countdown (`corpse_popup_state == 1`) if active.
    if state['corpse_popup_state'] == 1:
        runtime.phase('corpse_popup_countdown')
        end = runtime.clock() + countdown_timeout
        while runtime.running and runtime.clock() < end:
            try:
                state = read_accept()
            except (RuntimeError, ValueError) as exc:
                return dict(result='accept_telemetry_unavailable', error=str(exc), submitted=False, state=runtime.latest)
            if not state['dead'] or not state['corpse_exists']:
                return dict(result='ghost_state_changed', submitted=False, state=state)
            if state['corpse_popup_state'] == 2:
                break
            if state['corpse_popup_state'] == 0:
                return dict(result='popup_disappeared_during_countdown', submitted=False, state=state)
            runtime.sleep(0.25)
        if state.get('corpse_popup_state') == 1:
            return dict(result='corpse_popup_countdown_timeout', submitted=False, state=state)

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
            focus_check=lambda s: bool(s.get('corpse_popup_focused')) and _cursor_near_popup(s, raw_point),
            tolerance=3.0,
            max_steps=max_steps,
            budget=aim_budget,
            require_cursor_near_target=True,
            cursor_near_tolerance=popup_coord_tol,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        aim_trace.extend(res.trace)
        if res.ok:
            last_aim_nudge_count[0] = cursor_nudge_count[0]
            return True
        if not (runtime.running and runtime.can_send_input()):
            return False
        # Cursor can occasionally clamp at the top UI edge (`ui_cursor_y >= ui_height - 20`).
        # Nudge downward into mid-screen and retry servo aiming once.
        cursor_nudge_count[0] += 1
        runtime.move_mouse_rel(0, 240, require_fresh=False)
        runtime.sleep(0.06)
        retry = aim_ui_point(
            raw_point,
            read=read_accept,
            move_rel=runtime.move_mouse_rel,
            active=lambda: runtime.running and runtime.can_send_input(),
            focus_check=lambda s: bool(s.get('corpse_popup_focused')) and _cursor_near_popup(s, raw_point),
            tolerance=3.0,
            max_steps=max_steps,
            budget=aim_budget,
            require_cursor_near_target=True,
            cursor_near_tolerance=popup_coord_tol,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        aim_trace.extend(retry.trace)
        if retry.ok:
            last_aim_nudge_count[0] = cursor_nudge_count[0]
        return retry.ok

    try:
        receipt = accept_once(
            read=read_accept,
            locate=locate,
            aim=servo_aim,
            click=lambda: runtime.click_mouse('left', hold_s=0.05),
            active=active,
            inspect=inspect,
            cursor_check=_cursor_near_popup,
            reaim_needed=lambda: cursor_nudge_count[0] != last_aim_nudge_count[0],
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
    except (RuntimeError, ValueError) as exc:
        return dict(
            result='accept_telemetry_unavailable',
            error=str(exc),
            submitted=False,
            state=runtime.latest,
            aim_trace=aim_trace,
        )
    receipt['aim_trace'] = aim_trace
    return receipt


def certify_quiet_survival(runtime, *, required_s=32.0, max_wait_s=70.0,
                           require_full_hp=True, ambush_state=None,
                           nova_tracker=None, blink_tracker=None, exit_heading_fn=None,
                           in_bounds=None, action_bar=None,
                           flee_only=False,
                           escape_paths=None, nav3d=None,
                           retreat_goal_world=None, retreat_config=None,
                           combat_config=None,
                           cleared_trail=None,
                           lease_type=TimedKey):
    """Certify continuous alive, out-of-combat, stationary survival via `SurvivalWatch`."""
    runtime.phase('certify_quiet_survival')
    state = runtime.wait_ready(allow_ui_open=True)
    watcher = SurvivalWatch(required=required_s, player_guid=state['player_guid'])
    if action_bar is not None:
        bar = action_bar
    else:
        from .constants import load_live_action_bar_config
        bar = load_live_action_bar_config()
    ambush = ambush_state or AmbushResponse(clock=runtime.clock)
    nova = nova_tracker if nova_tracker is not None else NovaTracker(bar.nova_cooldown_s)
    blink = blink_tracker if blink_tracker is not None else BlinkTracker(bar.blink_cooldown_s)
    deadline = runtime.clock() + max_wait_s
    ambushes = []
    rest_done_for_stretch = False
    pending_state = None

    def _recovery_needs(cur_state):
        if (cur_state['dead']
                or cur_state['combat']
                or cur_state.get('chat_open')
                or cur_state.get('game_menu')
                or cur_state.get('speed', 0) > 0
                or is_in_water(cur_state)
                or not cur_state.get('consumables_telemetry')):
            return False, 260
        need_hp = bool(
            require_full_hp
            and cur_state.get('max_health', 0) > 0
            and cur_state.get('health', 0) < cur_state['max_health']
        )
        max_mp = int(cur_state.get('max_power') or 0)
        low_mp_floor = max(260, int(max_mp * 0.55)) if max_mp > 0 else 260
        power = int(cur_state.get('power') or 0)
        need_mp = bool(power < low_mp_floor)
        known = cur_state.get('known_spells', ())
        need_armor = bool(
            bar.effective_armor_key is not None
            and not has_active_armor(cur_state, bar)
            and bar.effective_armor_spell in known
            and power >= 60
        )
        need_ai = bool(
            bar.arcane_intellect_key is not None
            and not cur_state.get('arcane_intellect')
            and bar.arcane_intellect_spell in known
            and power >= 60
        )
        need_water = bool(
            not cur_state.get('has_water')
            and not cur_state.get('drinking')
            and bar.conjure_water_key is not None
            and power >= 60
        )
        need_food = bool(
            not cur_state.get('has_food')
            and not cur_state.get('eating')
            and bar.conjure_food_key is not None
            and power >= 60
        )
        return (need_hp or need_mp or need_armor or need_ai or need_water or need_food), low_mp_floor

    def _reset_watcher(cur_state):
        watcher.quiet = 0.0
        watcher.last = runtime.clock()
        watcher.last_sequence = cur_state['sequence']

    while runtime.running and runtime.clock() < deadline:
        if pending_state is not None:
            state = pending_state
            pending_state = None
        else:
            state = runtime.read(allow_ui_open=True)
        if state['dead']:
            return dict(passed=False, reason='died_during_certification', state=state, summary=watcher.summary(), ambushes=ambushes)
        if state['combat']:
            rest_done_for_stretch = False
            if _should_flee_only(state, flee_only):
                esc = retreat_with_nova(
                    state,
                    read=lambda: runtime.read(allow_ui_open=True),
                    send=runtime.send_key,
                    running=lambda: runtime.running,
                    nova_tracker=nova,
                    blink_tracker=blink,
                    heading_fn=exit_heading_fn,
                    in_bounds=in_bounds,
                    allow_nova=True,
                    nova_require_close=False,
                    cleared_trail=cleared_trail,
                    action_bar=bar,
                    retreat_config=retreat_config,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
                ambush_out = dict(
                    state=esc['after'],
                    actions=['retreat'],
                    decision='half_hp_resurrect_escape',
                    origin='certify_quiet_survival',
                    escape=esc,
                )
            else:
                ambush_out = handle_ambush(
                    state,
                    'certify_quiet_survival',
                    ambush_state=ambush,
                    read=lambda: runtime.read(allow_ui_open=True),
                    send=runtime.send_key,
                    running=lambda: runtime.running,
                    multiple=runtime.multiple_attackers,
                    attacker_count=getattr(runtime, 'attacker_count', None),
                    recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
                    nova_tracker=nova,
                    blink_tracker=blink,
                    heading_fn=exit_heading_fn,
                    in_bounds=in_bounds,
                    cleared_trail=cleared_trail,
                    action_bar=bar,
                    combat_config=combat_config,
                    retreat_config=retreat_config,
                    max_level_delta=(
                        combat_config.effective_ambush_level_delta()
                        if combat_config is not None
                        else None
                    ),
                    max_hp_cap=(
                        combat_config.counterattack_max_hp
                        if combat_config is not None
                        else None
                    ),
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
            ambushes.append(ambush_out)
            state = ambush_out['state']
            watcher.observe(state, runtime.clock())
            if state['dead']:
                return dict(passed=False, reason='died_after_ambush', state=state, summary=watcher.summary(), ambushes=ambushes)
            if state['combat']:
                return dict(passed=False, reason='combat_unresolved', state=state, summary=watcher.summary(), ambushes=ambushes)
            pending_state = state
            continue

        need_prep, low_mp_floor = _recovery_needs(state)
        if need_prep and not rest_done_for_stretch:
            _reset_watcher(state)
            prep_budget = min(35.0, max(1.0, deadline - runtime.clock()))
            prep = ensure_mage_ready(
                runtime,
                state,
                min_hp_pct=100 if require_full_hp else 90,
                min_mana=low_mp_floor,
                target_mana_pct=80,
                eat_when_sitting_hp_pct=100 if require_full_hp else 95,
                use_consumables=True,
                auto_conjure=True,
                action_bar=bar,
                timeout=prep_budget,
                allow_ui_open=True,
                lease_type=lease_type,
            )
            runtime.phase('certify_quiet_survival')
            state = prep['after']
            if state['dead']:
                return dict(passed=False, reason='died_during_certification', state=state, summary=watcher.summary(), ambushes=ambushes)
            if state['combat']:
                pending_state = state
                continue
            rest_done_for_stretch = True
            _reset_watcher(state)
            pending_state = state
            continue

        if require_full_hp and state['health'] < state['max_health']:
            _reset_watcher(state)
        else:
            watcher.observe(state, runtime.clock())
            if watcher.passed:
                return dict(passed=True, reason='certified', state=state, summary=watcher.summary(), ambushes=ambushes)
        runtime.sleep(0.15)

    return dict(passed=False, reason='certification_timeout', state=state, summary=watcher.summary(), ambushes=ambushes)


def _make_live_exit_heading_fn(
    exit_route,
    *,
    start_idx=0,
    exit_heading_fn=None,
    xy_ratio=ELWYNN_XY_RATIO,
    waypoint_switch_radius=0.0018,
    end_switch_radius=None,
):
    """Build a stateful multi-waypoint escape heading callback for `live_corpse_exit`.

    Tracks live progression along `exit_route` from `start_idx` so a fleeing
    character advances through each remaining safe waypoint and, upon reaching
    or approaching the final safe waypoint (e.g., WP#12), smoothly hands off to
    `exit_heading_fn(state)` (e.g., `escape_continue`) instead of running straight
    past the corner into a fence/wall.
    """
    pts = list(exit_route)
    cursor = [max(0, min(int(start_idx), len(pts) - 1))] if pts else [0]
    handed_off = [False]

    def _heading(s):
        if not pts:
            return exit_heading_fn(s) if exit_heading_fn is not None else None
        pos = xy(s)
        zh = s.get('zone_hash')
        wp_rad = max(float(waypoint_switch_radius), yards_to_norm_radius(4.5, zh)) if zh else float(waypoint_switch_radius)
        base_end_rad = 0.0020 if end_switch_radius is None else float(end_switch_radius)
        end_rad = max(base_end_rad, yards_to_norm_radius(6.0, zh)) if zh else base_end_rad

        while cursor[0] < len(pts) - 1:
            cur_wp = pts[cursor[0]]
            nxt_wp = pts[cursor[0] + 1]
            if world_dist(pos, cur_wp, xy_ratio) <= wp_rad:
                cursor[0] += 1
                continue
            along, _, seg_len = project_segment(pos, cur_wp, nxt_wp)
            if (seg_len > 1e-9 and along > 0.0
                    and world_dist(pos, nxt_wp, xy_ratio) < world_dist(cur_wp, nxt_wp, xy_ratio)):
                cursor[0] += 1
                continue
            break

        if not handed_off[0] and cursor[0] >= len(pts) - 1:
            end_wp = pts[-1]
            reached_end = world_dist(pos, end_wp, xy_ratio) <= end_rad
            passed_end = False
            if not reached_end and len(pts) >= 2:
                prev_wp = pts[-2]
                along, _, seg_len = project_segment(pos, prev_wp, end_wp)
                if seg_len > 1e-9 and along >= max(0.0, seg_len - end_rad):
                    passed_end = True
            if reached_end or passed_end:
                handed_off[0] = True

        if handed_off[0]:
            if exit_heading_fn is not None:
                return exit_heading_fn(s)
            return None
        return heading_to(pos, pts[cursor[0]], xy_ratio)

    _heading.cursor_ref = cursor
    _heading.handed_off_ref = handed_off
    return _heading


def recover_corpse_and_revive(runtime, *, waypoints=EASTVALE_GY_TO_GRASS_WAYPOINTS,
                              exit_waypoints=EASTVALE_GRASS_TO_WEST_EXIT,
                              direct_corpse_approach=True,
                              expected_zone_hash=HASH_ZONE_ELWYNN_FOREST,
                              expected_corpse=None,
                              expected_max_health=None,
                              inspect_only=False,
                              certify_seconds=32.0,
                              exit_heading_fn=None,
                              in_bounds=None,
                              action_bar=None,
                              flee_only=True,
                              ghost_detour_strafe=True,
                              ghost_xy_ratio=ELWYNN_XY_RATIO,
                              live_exit_segment_allowed=None,
                              ghost_timeout=110.0,
                              exit_timeout=85.0,
                              escape_paths=None,
                              nav3d=None,
                              retreat_goal_world=None,
                              retreat_config=None,
                              combat_config=None,
                              cleared_trail=None,
                              nova_tracker=None,
                              blink_tracker=None,
                              previous_corpse=None,
                              same_corpse_radius_yd=25.0,
                              pre_revive_clear_wait_s=0.0,
                              pre_revive_abort_fn=None,
                              lease_type=TimedKey):
    """End-to-end ghost corpse run -> pre-align -> closed-loop accept -> live exit -> 32s certify.

    Safe to call from ANY point along the ghost run — including standing directly in
    front of the corpse with `Resurrect now?` already visible!
    """
    rec = dict(legs=[], result='init')
    init_nudged = [False]

    def read_initial():
        try:
            return runtime.read(allow_ui_open=True)
        except RuntimeError as exc:
            if str(exc) == 'capture interrupted' and not init_nudged[0] and runtime.telemetry.display_check()['ready']:
                init_nudged[0] = True
                runtime.input_backend.move_mouse_rel(0, -60)
                runtime.sleep(0.08)
                return runtime.read(allow_ui_open=True)
            raise

    frames, err = wait_advancing_frames(
        read_initial,
        count=3,
        timeout=6.0,
        running=lambda: runtime.running,
        clock=runtime.clock,
        sleep=runtime.sleep,
        retry_transient=True,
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

    # Auto-close any lingering open chat box before running to corpse
    # (prevents `corpse_approach_gate_closed` stalls after slash-command/manual chat).
    if state.get('chat_open') and runtime.running:
        with lease_type(lambda down: runtime.send_key(VK_ESCAPE, down), 0.06):
            runtime.sleep(0.06)
        runtime.sleep(0.20)
        state = runtime.read(allow_ui_open=True)
        rec['chat_auto_closed'] = not bool(state.get('chat_open'))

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
        eff_zone_hash = expected_zone_hash if expected_zone_hash is not None else state.get('zone_hash')
        route = []
        used_nav3d_ghost_plan = False
        if nav3d is not None and (direct_corpse_approach or not waypoints) and eff_zone_hash is not None:
            try:
                from .constants import world_to_zone_norm, zone_norm_to_world
                gx, gy = zone_norm_to_world(state['pos_x'], state['pos_y'], eff_zone_hash)
                cx_w, cy_w = zone_norm_to_world(corpse[0], corpse[1], eff_zone_hash)
                gz = float(nav3d.estimate_ground_z(gx, gy) or 0.0)
                cz = float(nav3d.estimate_ground_z(cx_w, cy_w) or 0.0)
                gplan = nav3d.plan_path_world(
                    (gx, gy, gz),
                    (cx_w, cy_w, cz),
                    map_id=int(state.get('map_id', 0) or 0),
                    max_slope_deg=50.0,
                    epsilon_yd=2.0,
                )
                gpts = gplan.get('waypoints_world') if isinstance(gplan, dict) else None
                if isinstance(gplan, dict) and gplan.get('ok') and gpts and len(gpts) >= 2:
                    route = [world_to_zone_norm(p[0], p[1], eff_zone_hash) for p in gpts[1:]]
                    if not route or route[-1] != corpse:
                        route.append(corpse)
                    used_nav3d_ghost_plan = True
                    rec['ghost_nav3d_plan'] = {
                        'ok': True,
                        'pts': len(gpts),
                        'max_slope_deg': gplan.get('max_slope_deg'),
                        'length_yd': gplan.get('length_yd'),
                    }
                else:
                    from .field_session import _find_graveyard_exit_3d_path
                    gy_meta = {}
                    gy_pts, gy_why = _find_graveyard_exit_3d_path(
                        xy(state),
                        corpse,
                        zone=eff_zone_hash,
                        nav=nav3d,
                        map_id=int(state.get('map_id', 0) or 0),
                        max_slope_deg=50.0,
                        meta_out=gy_meta,
                    )
                    if gy_pts:
                        route = list(gy_pts)
                        used_nav3d_ghost_plan = True
                        rec['ghost_nav3d_plan'] = dict(ok=True, mode='graveyard_exit_3d', **gy_meta)
                    else:
                        rec['ghost_nav3d_plan'] = dict(ok=False, reason=gy_why)
            except Exception:
                pass
            # Refresh fresh telemetry frame after 3D Detour planning before sending movement keys.
            try:
                state = (
                    runtime.wait_ready(timeout=10.0)
                    if hasattr(runtime, 'wait_ready')
                    else runtime.read(allow_ui_open=True)
                )
            except Exception:
                pass
        if not used_nav3d_ghost_plan:
            if waypoints:
                route.extend(trim_waypoints_from_position(waypoints, xy(state), xy_ratio=ghost_xy_ratio)
                             if direct_corpse_approach else waypoints)
            if direct_corpse_approach:
                route.append(corpse)
        # Ensure advancing fresh frames before ghost movement if upstream 3D connector/live_exit
        # planning aged out FrameGuard (0.7s max_age).
        _telem = getattr(runtime, 'telemetry', None)
        if hasattr(runtime, 'wait_ready') and (_telem is None or (hasattr(_telem, 'is_fresh') and not _telem.is_fresh())):
            try:
                state = runtime.wait_ready(timeout=10.0, allow_ui_open=True)
            except TypeError:
                try:
                    state = runtime.wait_ready(timeout=10.0)
                except Exception:
                    pass
            except Exception:
                pass
        ghost_arrival_r = (
            min(0.0045, max(0.00045, yards_to_norm_radius(6.0, eff_zone_hash)))
            if eff_zone_hash is not None
            else 0.00045
        )
        ok, walk_reason, state, leg_records = follow_waypoints(
            route,
            state,
            read=lambda: runtime.read(allow_ui_open=True),
            send=runtime.send_key,
            allowed=ghost_valid,
            stop_if=popup_present,
            arrival_radius=ghost_arrival_r,
            detour_strafe=ghost_detour_strafe,
            nav3d=nav3d,
            zone_hash=eff_zone_hash,
            ghost=True,
            xy_ratio=ghost_xy_ratio,
            total_timeout=ghost_timeout,
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        rec['legs'] = leg_records
        if not popup_present(state):
            rec.update(result='corpse_approach_' + walk_reason, final=state)
            return rec

    # Step 2: pre-align facing toward the open exit while still a safe ghost.
    use_west_river_exit = _should_use_duskwood_west_river_exit(
        state, expected_zone_hash, exit_heading_fn, in_bounds
    )
    if not inspect_only:
        if use_west_river_exit:
            runtime.phase('ghost_prealign_exit')
            face_out = (exit_heading_fn or duskwood_nw_escape_heading)(state)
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
        elif exit_waypoints:
            runtime.phase('ghost_prealign_exit')
            exit_route = trim_waypoints_from_position(exit_waypoints, xy(state), xy_ratio=ghost_xy_ratio)
            if exit_route:
                face_out = heading_to(xy(state), exit_route[0], ghost_xy_ratio)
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

    # Step 2.5: pre-revive safety guard (HR-028 / camping-mob wait & abort check).
    def _corpse_hostile_detected(st):
        if not isinstance(st, dict):
            return False
        if st.get('target_hostile') or st.get('hostile_nearby'):
            return True
        if int(st.get('attacker_count') or 0) > 0:
            return True
        if st.get('target_exists') and not st.get('target_dead'):
            react = st.get('target_reaction')
            if isinstance(react, (int, float)) and react <= 2:
                return True
        return False

    def _corpse_pair_dist_yd(a_xy, b_xy):
        if not (a_xy and b_xy and len(a_xy) >= 2 and len(b_xy) >= 2):
            return float('inf')
        ax, ay = float(a_xy[0]), float(a_xy[1])
        bx, by = float(b_xy[0]), float(b_xy[1])
        eff_zh = expected_zone_hash if expected_zone_hash is not None else state.get('zone_hash')
        if eff_zh is not None and 0.0 <= ax <= 1.0 and 0.0 <= ay <= 1.0 and 0.0 <= bx <= 1.0 and 0.0 <= by <= 1.0:
            try:
                from .constants import zone_norm_to_world
                aw = zone_norm_to_world(ax, ay, eff_zh)
                bw = zone_norm_to_world(bx, by, eff_zh)
                return math.hypot(aw[0] - bw[0], aw[1] - bw[1])
            except Exception:
                pass
        if abs(ax) > 1.0 or abs(ay) > 1.0 or abs(bx) > 1.0 or abs(by) > 1.0:
            return math.hypot(ax - bx, ay - by)
        return world_dist((ax, ay), (bx, by), ghost_xy_ratio) * 1000.0

    if not inspect_only:
        if pre_revive_abort_fn is not None:
            abort_reason = pre_revive_abort_fn(state)
            if abort_reason:
                reason_str = abort_reason if isinstance(abort_reason, str) else 'pre_revive_aborted'
                rec['pre_revive_guard'] = dict(aborted=True, reason=reason_str, waited_s=0.0)
                rec.update(result=reason_str, final=state)
                return rec
        same_spot_dist_yd = _corpse_pair_dist_yd(corpse, previous_corpse) if previous_corpse is not None else float('inf')
        same_spot_repeat = same_spot_dist_yd <= float(same_corpse_radius_yd)
        hostile_on_corpse = _corpse_hostile_detected(state)
        clear_wait_s = max(0.0, float(pre_revive_clear_wait_s or 0.0))
        if (same_spot_repeat or hostile_on_corpse) and clear_wait_s > 0.0:
            runtime.phase('pre_revive_clear_wait')
            wait_t0 = runtime.clock()
            wait_deadline = wait_t0 + clear_wait_s
            while runtime.running and runtime.clock() < wait_deadline:
                if pre_revive_abort_fn is not None:
                    abort_reason = pre_revive_abort_fn(state)
                    if abort_reason:
                        reason_str = abort_reason if isinstance(abort_reason, str) else 'pre_revive_aborted'
                        rec['pre_revive_guard'] = dict(
                            aborted=True,
                            reason=reason_str,
                            same_spot_repeat=same_spot_repeat,
                            hostile_detected=hostile_on_corpse,
                            waited_s=round(max(0.0, runtime.clock() - wait_t0), 2),
                        )
                        rec.update(result=reason_str, final=state)
                        return rec
                if not ghost_valid(state) or not popup_present(state):
                    break
                if not same_spot_repeat and not _corpse_hostile_detected(state):
                    break
                runtime.sleep(min(0.5, max(0.05, wait_deadline - runtime.clock())))
                state = runtime.read(allow_ui_open=True)
            waited_s = round(max(0.0, runtime.clock() - wait_t0), 2)
            rec['pre_revive_guard'] = dict(
                aborted=False,
                same_spot_repeat=same_spot_repeat,
                same_spot_dist_yd=(round(same_spot_dist_yd, 2) if math.isfinite(same_spot_dist_yd) else None),
                hostile_detected=hostile_on_corpse,
                hostile_cleared=not _corpse_hostile_detected(state),
                waited_s=waited_s,
            )
            if pre_revive_abort_fn is not None:
                abort_reason = pre_revive_abort_fn(state)
                if abort_reason:
                    reason_str = abort_reason if isinstance(abort_reason, str) else 'pre_revive_aborted'
                    rec['pre_revive_guard']['aborted'] = True
                    rec['pre_revive_guard']['reason'] = reason_str
                    rec.update(result=reason_str, final=state)
                    return rec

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
    gear_damaged, gear_detail = _detect_gear_damaged(state, baseline_max_health=expected_max_health)
    rec['gear_damaged'] = gear_damaged
    rec['gear_health_check'] = gear_detail

    # Step 4: immediate live exit with flee-only hotkey Frost Nova defense.
    ambush = AmbushResponse(clock=runtime.clock)
    nova = nova_tracker if nova_tracker is not None else NovaTracker((action_bar or ActionBarConfig()).nova_cooldown_s)
    blink = blink_tracker if blink_tracker is not None else BlinkTracker((action_bar or ActionBarConfig()).blink_cooldown_s)
    use_west_river_exit = _should_use_duskwood_west_river_exit(
        state, expected_zone_hash, exit_heading_fn, in_bounds
    )

    if use_west_river_exit:
        runtime.phase('live_corpse_exit_west_river')
        exit_deadline = runtime.clock() + exit_timeout
        shore_pushed = False
        while runtime.running and runtime.clock() < exit_deadline and not state['dead']:
            if state['combat']:
                esc = retreat_with_nova(
                    state,
                    read=lambda: runtime.read(allow_ui_open=True),
                    send=runtime.send_key,
                    running=lambda: runtime.running,
                    nova_tracker=nova,
                    blink_tracker=blink,
                    heading_fn=exit_heading_fn or duskwood_nw_escape_heading,
                    in_bounds=in_bounds,
                    allow_nova=True,
                    nova_require_close=False,
                    cleared_trail=cleared_trail,
                    action_bar=action_bar,
                    max_run_s=min(35.0, max(1.5, exit_deadline - runtime.clock())),
                    retreat_config=retreat_config,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                )
                ambush_out = dict(
                    state=esc['after'],
                    actions=['retreat'],
                    decision='flee_only_west_river_escape',
                    origin='live_corpse_exit',
                    escape=esc,
                )
                state = ambush_out['state']
                rec.setdefault('exit_ambushes', []).append(ambush_out)
                if state['dead']:
                    rec.update(result='died_on_live_exit', final=state)
                    return rec
                if state['combat']:
                    rec.update(result='exit_combat_unresolved', final=state)
                    return rec
                if esc.get('crossed_to_westfall') and esc.get('westfall_dry_land', False):
                    shore_pushed = True
                continue

            if state.get('zone_hash') == HASH_ZONE_WESTFALL:
                if not shore_pushed:
                    target_h = math.pi / 2
                    if abs(angle_error(target_h, state['facing'])) > 0.16:
                        turn_to(
                            target_h,
                            state,
                            read=lambda: runtime.read(allow_ui_open=True),
                            send=runtime.send_key,
                            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
                            tolerance=0.16,
                            timeout=2.0,
                            clock=runtime.clock,
                        )
                        state = runtime.read(allow_ui_open=True)
                    if state['dead']:
                        rec.update(result='died_on_live_exit', final=state)
                        return rec
                    if state['combat']:
                        continue
                    push_cap = min(12.0, max(0.2, exit_deadline - runtime.clock()))
                    push_started = runtime.clock()
                    dry_confirmed = is_westfall_river_dry_land(state)
                    with TimedKey(lambda down: runtime.send_key(VK_W, down), push_cap) as lease:
                        while not lease.expired.wait(0.05):
                            state = runtime.read(allow_ui_open=True)
                            if not runtime.running or state['dead'] or state['combat']:
                                break
                            if is_westfall_river_dry_land(state):
                                dry_confirmed = True
                            if dry_confirmed and (runtime.clock() - push_started) >= 2.5:
                                break
                    state = runtime.read(allow_ui_open=True)
                    if state['dead']:
                        rec.update(result='died_on_live_exit', final=state)
                        return rec
                    if state['combat']:
                        continue
                    rec['westfall_dry_land'] = bool(dry_confirmed or is_westfall_river_dry_land(state))
                    shore_pushed = True
                rec['west_river_crossed'] = True
                break

            target_h = (exit_heading_fn or duskwood_nw_escape_heading)(state)
            if abs(angle_error(target_h, state['facing'])) > 0.16:
                turn_to(
                    target_h,
                    state,
                    read=lambda: runtime.read(allow_ui_open=True),
                    send=runtime.send_key,
                    allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
                    tolerance=0.16,
                    timeout=2.0,
                    clock=runtime.clock,
                )
                state = runtime.read(allow_ui_open=True)
                if state['dead']:
                    rec.update(result='died_on_live_exit', final=state)
                    return rec
                if state['combat']:
                    continue
            step_s = min(1.5, max(0.2, exit_deadline - runtime.clock()))
            with TimedKey(lambda down: runtime.send_key(VK_W, down), step_s) as lease:
                while not lease.expired.wait(0.05):
                    state = runtime.read(allow_ui_open=True)
                    if (not runtime.running
                            or state['dead']
                            or state['combat']
                            or state.get('zone_hash') == HASH_ZONE_WESTFALL):
                        break
            state = runtime.read(allow_ui_open=True)
            if state['dead']:
                rec.update(result='died_on_live_exit', final=state)
                return rec
        if state.get('zone_hash') != HASH_ZONE_WESTFALL and not state['dead']:
            rec.update(result='live_exit_west_river_timeout', final=state)
            return rec
    elif exit_waypoints:
        runtime.phase('live_corpse_exit')
        exit_arrival_radius = 0.00095
        exit_safe_end = exit_waypoints[-1]
        at_safe_end = world_dist(xy(state), exit_safe_end, ghost_xy_ratio) <= exit_arrival_radius
        if at_safe_end:
            rec['post_revive_ice_barrier'] = dict(
                submitted=False,
                succeeded=bool(state.get('ice_barrier')),
                reason='at_safe_end',
            )
            exit_route = []
        else:
            bar = action_bar or ActionBarConfig()
            known_spells = state.get('known_spells') or ()
            if (not state.get('dead')
                    and bar.ice_barrier_key is not None
                    and bar.ice_barrier_spell in known_spells
                    and not state.get('ice_barrier')
                    and int(state.get('power') or 0) >= int(bar.ice_barrier_min_mana)
                    and not state.get('casting')
                    and not state.get('chat_open')
                    and not state.get('game_menu')):
                try:
                    barrier_res = ensure_ice_barrier(
                        state,
                        read=lambda: runtime.read(allow_ui_open=True),
                        send=runtime.send_key,
                        allowed=lambda s: runtime.running and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                        action_bar=bar,
                        allow_in_combat=True,
                        clock=runtime.clock,
                        sleep=runtime.sleep,
                    )
                except RuntimeError as exc:
                    barrier_res = dict(
                        submitted=False,
                        succeeded=False,
                        reason='error',
                        error=str(exc),
                        before=state,
                        after=state,
                    )
                rec['post_revive_ice_barrier'] = barrier_res
                state = barrier_res.get('after') or state
                if state.get('dead'):
                    rec.update(result='died_on_live_exit', final=state)
                    return rec
            else:
                rec['post_revive_ice_barrier'] = dict(
                    submitted=False,
                    succeeded=bool(state.get('ice_barrier')),
                    reason='already_active' if state.get('ice_barrier') else 'skipped',
                )
            exit_route = trim_waypoints_from_position(exit_waypoints, xy(state), xy_ratio=ghost_xy_ratio)
        exit_deadline = runtime.clock() + exit_timeout
        goal_idx = 0
        while goal_idx < len(exit_route) and runtime.running and runtime.clock() < exit_deadline and not state['dead']:
            goal = exit_route[goal_idx]
            reached_goal = False
            exited_past_end = False
            while runtime.running and runtime.clock() < exit_deadline and not state['dead']:
                if state['combat']:
                    live_exit_heading = (
                        _make_live_exit_heading_fn(
                            exit_route,
                            start_idx=goal_idx,
                            exit_heading_fn=exit_heading_fn,
                            xy_ratio=ghost_xy_ratio,
                        )
                        if (live_exit_segment_allowed or exit_route)
                        else (exit_heading_fn or (lambda s: heading_to(xy(s), goal, ghost_xy_ratio)))
                    )
                    if _should_flee_only(state, flee_only):
                        # Freshly resurrected / low-HP / unbuffed: fire instant Frost Nova
                        # and sprint along the verified multi-waypoint exit vector (or 3D escape_paths),
                        # turning smoothly into `exit_heading_fn` at the final waypoint.
                        esc = retreat_with_nova(
                            state,
                            read=lambda: runtime.read(allow_ui_open=True),
                            send=runtime.send_key,
                            running=lambda: runtime.running,
                            nova_tracker=nova,
                            blink_tracker=blink,
                            heading_fn=live_exit_heading,
                            in_bounds=in_bounds,
                            allow_nova=True,
                            nova_require_close=False,
                            cleared_trail=cleared_trail,
                            action_bar=action_bar,
                            max_run_s=min(55.0, max(10.0, exit_deadline - runtime.clock())),
                            retreat_config=retreat_config,
                            nav3d=nav3d,
                            retreat_goal_world=retreat_goal_world,
                            escape_paths=escape_paths,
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
                            attacker_count=getattr(runtime, 'attacker_count', None),
                            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
                            nova_tracker=nova,
                            blink_tracker=blink,
                            heading_fn=live_exit_heading,
                            in_bounds=in_bounds,
                            cleared_trail=cleared_trail,
                            action_bar=action_bar,
                            max_run_s=min(55.0, max(10.0, exit_deadline - runtime.clock())),
                            combat_config=combat_config,
                            retreat_config=retreat_config,
                            max_level_delta=(
                                combat_config.effective_ambush_level_delta()
                                if combat_config is not None
                                else None
                            ),
                            max_hp_cap=(
                                combat_config.counterattack_max_hp
                                if combat_config is not None
                                else None
                            ),
                            nav3d=nav3d,
                            retreat_goal_world=retreat_goal_world,
                            escape_paths=escape_paths,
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
                    if hasattr(live_exit_heading, 'handed_off_ref') and live_exit_heading.handed_off_ref[0]:
                        exited_past_end = True
                        break
                    if hasattr(live_exit_heading, 'cursor_ref') and live_exit_heading.cursor_ref[0] > goal_idx:
                        goal_idx = live_exit_heading.cursor_ref[0]
                        goal = exit_route[goal_idx]
                    continue

                if live_exit_segment_allowed and not live_exit_segment_allowed(xy(state), goal):
                    rec.update(result='live_exit_segment_unsafe', final=state)
                    return rec
                leg = walk_to_waypoint(
                    goal,
                    state,
                    read=lambda: runtime.read(allow_ui_open=True),
                    send=runtime.send_key,
                    allowed=lambda s: runtime.running and not s['dead'] and not s['chat_open'] and not s['game_menu'],
                    arrival_radius=0.00095,
                    heading_tolerance=0.14,
                    continuous_run=True,
                    steer_while_running=True,
                    steer_deadband_rad=0.175,
                    steer_stop_turn_rad=0.95,
                    stop_if=lambda s: bool(s['combat']),
                    detour_strafe=live_exit_segment_allowed is None,
                    xy_ratio=ghost_xy_ratio,
                    max_step_s=2.5,
                    timeout=max(1.0, exit_deadline - runtime.clock()),
                    ghost=False,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                )
                state = leg.state
                if state['combat']:
                    continue
                if leg.reached:
                    reached_goal = True
                    break
                rec.update(result='live_exit_' + leg.reason, final=state)
                return rec
            if state['dead']:
                rec.update(result='died_on_live_exit', final=state)
                return rec
            if exited_past_end:
                break
            if reached_goal:
                goal_idx += 1

    # Step 5: 32-second continuous quiet certification.
    if certify_seconds > 0:
        cert = rec['certification'] = certify_quiet_survival(
            runtime,
            required_s=certify_seconds,
            ambush_state=ambush,
            nova_tracker=nova,
            blink_tracker=blink,
            exit_heading_fn=exit_heading_fn,
            in_bounds=in_bounds,
            action_bar=action_bar,
            flee_only=flee_only,
            escape_paths=escape_paths,
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            retreat_config=retreat_config,
            combat_config=combat_config,
            cleared_trail=cleared_trail,
        )
        rec['final'] = cert['state']
        gear_damaged, gear_detail = _detect_gear_damaged(cert['state'], baseline_max_health=expected_max_health)
        rec['gear_damaged'] = rec['gear_damaged'] or gear_damaged
        rec['gear_health_check'] = gear_detail
        rec['result'] = 'revived_safe' if cert['passed'] else cert['reason']
        return rec

    rec.update(result='revived_unverified', final=state)
    return rec


def _transit_forward_goal_norm(pos, route, cur_idx, *, min_ahead_yd=28.0, xy_ratio=None, zone_hash=None):
    """Pick a forward lookahead waypoint along `route[cur_idx:]` at least `min_ahead_yd` ahead (HR-037).

    Avoids aiming at an ultra-close or laterally skewed immediate waypoint when fleeing danger
    during overland route transit; falls back to `route[-1]` (destination) when the remaining
    route is shorter than `min_ahead_yd`.
    """
    if not route:
        return tuple(pos)
    start = max(0, min(int(cur_idx), len(route) - 1))
    use_world_yd = bool(zone_hash in ZONE_WORLD_MAP_BOUNDS)
    eff_ratio = (
        xy_ratio
        if xy_ratio is not None
        else (zone_xy_ratio(zone_hash) if use_world_yd else ELWYNN_XY_RATIO)
    )
    if use_world_yd:
        px_w, py_w = zone_norm_to_world(float(pos[0]), float(pos[1]), zone_hash)
        for j in range(start, len(route)):
            wx, wy = zone_norm_to_world(float(route[j][0]), float(route[j][1]), zone_hash)
            if math.hypot(wx - px_w, wy - py_w) >= float(min_ahead_yd):
                return tuple(route[j])
    else:
        min_norm = yards_to_norm_radius(float(min_ahead_yd), zone_hash)
        for j in range(start, len(route)):
            if world_dist(pos, route[j], eff_ratio) >= min_norm:
                return tuple(route[j])
    return tuple(route[-1])


def _make_transit_forward_heading_fn(route, get_idx, *, xy_ratio=None, min_ahead_yd=28.0):
    """Build a dynamic forward-toward-destination heading callback along `route[get_idx():]` (HR-037)."""
    def _heading(cur_state):
        pos = xy(cur_state)
        zh = cur_state.get('zone_hash')
        eff_ratio = (
            xy_ratio
            if xy_ratio is not None
            else (zone_xy_ratio(zh) if zh in ZONE_WORLD_MAP_BOUNDS else ELWYNN_XY_RATIO)
        )
        fwd_wp = _transit_forward_goal_norm(
            pos,
            route,
            get_idx(),
            min_ahead_yd=min_ahead_yd,
            xy_ratio=eff_ratio,
            zone_hash=zh,
        )
        if world_dist(pos, fwd_wp, eff_ratio) <= 1e-6 and route:
            fwd_wp = tuple(route[-1])
        return heading_to(pos, fwd_wp, xy_ratio=eff_ratio)

    return _heading


def _resolve_transit_retreat_goal_world(
    cur_state,
    route,
    cur_idx,
    *,
    explicit_retreat_goal_world=None,
    min_ahead_yd=35.0,
    xy_ratio=None,
):
    """Resolve 3D world destination goal for HR-037 forward transit escape.

    Honors caller-supplied `explicit_retreat_goal_world`; otherwise maps the forward lookahead
    waypoint/destination along `route[cur_idx:]` into world coordinates when `zone_hash` is known.
    """
    if explicit_retreat_goal_world is not None:
        return explicit_retreat_goal_world
    zh = cur_state.get('zone_hash')
    if not route or zh not in ZONE_WORLD_MAP_BOUNDS:
        return None
    fwd_wp = _transit_forward_goal_norm(
        xy(cur_state),
        route,
        cur_idx,
        min_ahead_yd=min_ahead_yd,
        xy_ratio=xy_ratio,
        zone_hash=zh,
    )
    wx, wy = zone_norm_to_world(float(fwd_wp[0]), float(fwd_wp[1]), zh)
    return (wx, wy)


def walk_route_guarded(runtime, waypoints, *, action_bar=None, cast_armor=True,
                       arrival_radius=0.00095, timeout=120.0,
                       exit_heading_fn=None, in_bounds=None,
                       stop_if=None, snap_every=0,
                       max_stalls=3, detour_strafe=True, max_step_s=0.85,
                       trim_start=True, rest_after_ambush=True,
                       allow_water_transit=False,
                       nav3d=None, escape_paths=None,
                       retreat_goal_world=None, retreat_config=None,
                       combat_config=None,
                       lease_type=TimedKey, leg_guard=None, xy_ratio=None):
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

    if action_bar is not None:
        bar = action_bar
    else:
        from .constants import load_live_action_bar_config
        bar = load_live_action_bar_config()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)
    blink = BlinkTracker(bar.blink_cooldown_s)
    session_cooldowns = {
        'icy_veins': IcyVeinsTracker(bar.icy_veins_cooldown_s, duration_s=bar.icy_veins_duration_s),
    }
    evocation_tracker = EvocationTracker(bar.evocation_cooldown_s)
    out_of_combat_since = runtime.clock()

    def reset_ambush_if_peaceful(cur_state):
        nonlocal out_of_combat_since
        if cur_state['combat'] or cur_state['dead']:
            out_of_combat_since = None
            return
        session_cooldowns.pop('dense_mob_combat_kite_used', None)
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

    from .transit_guard import make_resilient_read, reanchor_transit_waypoint_monotonic

    resilient_reader = make_resilient_read(runtime)

    # HR-027: Step-0 combat self-defense BEFORE buffs, waypoint trimming, or walking.
    if state.get('combat') or is_under_attack(state):
        out_of_combat_since = None
        release_keys = getattr(runtime, 'release_all_keys', None)
        if callable(release_keys):
            release_keys()
        if float(state.get('speed') or 0.0) > 0.0:
            settle_end = runtime.clock() + 0.5
            while (
                runtime.running
                and not state['dead']
                and state['combat']
                and float(state.get('speed') or 0.0) > 0.0
                and runtime.clock() < settle_end
            ):
                runtime.sleep(0.03)
                state = resilient_reader()
        if state['dead']:
            rec.update(result='died_on_route', final=state)
            return rec
        if state.get('combat') and runtime.running:
            step0_route = list(waypoints) if waypoints else [xy(state)]
            step0_heading_fn = exit_heading_fn or _make_transit_forward_heading_fn(
                step0_route,
                lambda: 0,
                xy_ratio=xy_ratio,
            )
            step0_retreat_goal_world = _resolve_transit_retreat_goal_world(
                state,
                step0_route,
                0,
                explicit_retreat_goal_world=retreat_goal_world,
                xy_ratio=xy_ratio,
            )
            init_out = handle_ambush(
                state,
                'walk_route_guarded_step0',
                ambush_state=ambush,
                read=resilient_reader,
                send=runtime.send_key,
                running=lambda: runtime.running,
                multiple=runtime.multiple_attackers,
                attacker_count=getattr(runtime, 'attacker_count', None),
                recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
                enable_two_mob_kite=True,
                transit_forward_escape=True,
                nova_tracker=nova,
                blink_tracker=blink,
                session_cooldowns=session_cooldowns,
                heading_fn=step0_heading_fn,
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
                retreat_goal_world=step0_retreat_goal_world,
                escape_paths=escape_paths,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            state = init_out['state']
            rec['initial_combat_guard'] = init_out
            rec['ambushes'].append(init_out)
            if state['dead']:
                rec.update(result='died_on_route', final=state)
                return rec
            if state['combat']:
                rec.update(result='route_combat_unresolved', final=state)
                return rec
            reset_ambush_if_peaceful(state)
            ambush.fight_used = False
            ambush.retreat_used = False

    if cast_armor and not state['combat']:
        rec['armor'] = ensure_frost_armor(
            state,
            read=resilient_reader,
            send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
            action_bar=bar,
            clock=runtime.clock,
            sleep=runtime.sleep,
            lease_type=lease_type,
        )
        state = rec['armor']['after']
        # Wait out Frost Armor's 1.5s GCD before casting Arcane Intellect so F3 is never swallowed.
        if rec['armor'].get('cast') and not state['dead'] and not state['combat']:
            gcd_end = runtime.clock() + 1.65
            while runtime.running and runtime.clock() < gcd_end and not state['dead'] and not state['combat']:
                gcd_ms = int(state.get('gcd_remaining_ms') or 0)
                if gcd_ms <= 0 and (gcd_end - runtime.clock()) < 1.35:
                    break
                runtime.sleep(0.08)
                state = resilient_reader()
        # HR-102: align Arcane Intellect refresh with Frost Armor before guarded transit.
        if (
            not state['dead']
            and not state['combat']
            and getattr(bar, 'arcane_intellect_key', None) is not None
            and not state.get('arcane_intellect', True)
        ):
            rec['arcane_intellect'] = ensure_arcane_intellect(
                state,
                read=resilient_reader,
                send=runtime.send_key,
                allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
                action_bar=bar,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
            )
            state = rec['arcane_intellect']['after']

    route = (
        trim_waypoints_from_position(waypoints, xy(state), arrival_radius=arrival_radius)
        if trim_start else list(waypoints)
    )
    deadline = runtime.clock() + timeout
    runtime.phase('walk_route_guarded')

    idx = 0
    while idx < len(route):
        goal = route[idx]
        arrived = False
        advanced_to = None
        while runtime.running and runtime.clock() < deadline and not state['dead']:
            if stop_if is not None and stop_if(state):
                rec.update(result='stop_condition', final=state)
                return rec
            if state['combat']:
                out_of_combat_since = None
                # Explicitly release held movement keys and wait up to 0.5s for momentum
                # to settle to 0.0 before handle_ambush casts (prevents "Can't do that while moving").
                release_keys = getattr(runtime, 'release_all_keys', None)
                if callable(release_keys):
                    release_keys()
                if float(state.get('speed') or 0.0) > 0.0:
                    settle_end = runtime.clock() + 0.5
                    while (
                        runtime.running
                        and not state['dead']
                        and state['combat']
                        and float(state.get('speed') or 0.0) > 0.0
                        and runtime.clock() < settle_end
                    ):
                        runtime.sleep(0.03)
                        state = resilient_reader()
                if state['dead']:
                    rec.update(result='died_on_route', final=state)
                    return rec
                if not state['combat']:
                    reset_ambush_if_peaceful(state)
                    continue
                if not runtime.running:
                    break
                route_forward_heading_fn = exit_heading_fn or _make_transit_forward_heading_fn(
                    route,
                    lambda _i=idx: _i,
                    xy_ratio=xy_ratio,
                )
                eff_retreat_goal_world = _resolve_transit_retreat_goal_world(
                    state,
                    route,
                    idx,
                    explicit_retreat_goal_world=retreat_goal_world,
                    xy_ratio=xy_ratio,
                )
                out = handle_ambush(
                    state,
                    'walk_route_guarded',
                    ambush_state=ambush,
                    read=resilient_reader,
                    send=runtime.send_key,
                    running=lambda: runtime.running,
                    multiple=runtime.multiple_attackers,
                    attacker_count=getattr(runtime, 'attacker_count', None),
                    recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
                    enable_two_mob_kite=True,
                    transit_forward_escape=True,
                    nova_tracker=nova,
                    blink_tracker=blink,
                    session_cooldowns=session_cooldowns,
                    heading_fn=route_forward_heading_fn,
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
                    retreat_goal_world=eff_retreat_goal_world,
                    escape_paths=escape_paths,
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
                if (rest_after_ambush
                        and not (allow_water_transit and is_in_water(state))
                        and runtime.running and runtime.clock() < deadline):
                    # Post-ambush rest must actually reach the HP floor before walking on:
                    # a single 25s slice let Asf resume at 314/662 and die on ambush #5
                    # (2026-12-29 rebel-camp-nesingwary). Repeat bounded slices up to 150s.
                    rest_started = runtime.clock()
                    while True:
                        state = rest_until_ready(
                            runtime,
                            min_hp_pct=85,
                            min_mana=220,
                            evocation_tracker=evocation_tracker,
                            action_bar=bar,
                            timeout=min(25.0, max(1.0, deadline - runtime.clock())),
                        )
                        hp_ok = (state.get('health') or 0) >= 0.85 * max(1, state.get('max_health') or 1)
                        if (state['dead'] or state['combat'] or hp_ok or not runtime.running
                                or runtime.clock() - rest_started >= 150.0
                                or runtime.clock() >= deadline):
                            break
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
                if not state['combat'] and idx < len(route):
                    zh_cur = state.get('zone_hash')
                    eff_ratio = (
                        xy_ratio
                        if xy_ratio is not None
                        else (zone_xy_ratio(zh_cur) if zh_cur in ZONE_WORLD_MAP_BOUNDS else ELWYNN_XY_RATIO)
                    )
                    _cur_xy = xy(state)
                    _dist_cur_idx = world_dist(_cur_xy, route[idx], eff_ratio)
                    if zh_cur in ZONE_WORLD_MAP_BOUNDS:
                        _sw_cur = zone_norm_to_world(_cur_xy[0], _cur_xy[1], zh_cur)
                        _ew_cur = zone_norm_to_world(route[idx][0], route[idx][1], zh_cur)
                        _dist_cur_idx_yd = math.hypot(_ew_cur[0] - _sw_cur[0], _ew_cur[1] - _sw_cur[1])
                    else:
                        _dist_cur_idx_yd = _dist_cur_idx / max(1e-6, yards_to_norm_radius(1.0, zh_cur))
                    if _dist_cur_idx_yd > 25.0:
                        # Off-route after combat/escape: pick the TRUE nearest waypoint in a
                        # bounded window (prevents charging blindly across a canyon toward a far
                        # forward waypoint while avoiding full-route backtracking loops).
                        _lo = max(0, idx - 12)
                        _hi = min(len(route), idx + 26)
                        new_idx = min(
                            range(_lo, _hi),
                            key=lambda _i: world_dist(_cur_xy, route[_i], eff_ratio),
                        )
                        if new_idx != idx:
                            idx = new_idx
                            goal = route[idx]
                    else:
                        new_idx = reanchor_transit_waypoint_monotonic(
                            _cur_xy,
                            route,
                            idx,
                            lookahead=25,
                            dist_fn=lambda a, b: world_dist(a, b, eff_ratio),
                        )
                        if new_idx > idx:
                            idx = new_idx
                            goal = route[idx]
                    # 3D Detour lead-in back to the nearest waypoint if still off-route
                    # so we NEVER run straight back into a wall after Nova/Blink disengage.
                    if (
                        nav3d is not None
                        and zh_cur in ZONE_WORLD_MAP_BOUNDS
                        and world_dist(_cur_xy, route[idx], eff_ratio) > 0.0028
                    ):
                        try:
                            _sw = zone_norm_to_world(_cur_xy[0], _cur_xy[1], zh_cur)
                            _ew = zone_norm_to_world(route[idx][0], route[idx][1], zh_cur)
                            _mid_id = zone_map_id(zh_cur)
                            _det = nav3d.plan_path_world((*_sw, 0.0), (*_ew, 0.0), map_id=_mid_id)
                            _pts = _det.get('path') if isinstance(_det, dict) else None
                            if _pts and len(_pts) >= 2:
                                _rejoin = [world_to_zone_norm(p[0], p[1], zh_cur) for p in _pts[1:-1]]
                                if _rejoin:
                                    route[idx:idx] = _rejoin
                                    goal = route[idx]
                                    rec.setdefault('detour_rejoins', []).append({
                                        'from': list(_cur_xy),
                                        'to_idx': idx,
                                        'inserted_wps': len(_rejoin),
                                    })
                        except Exception:
                            pass
                continue

            reset_ambush_if_peaceful(state)
            strict_centerline = not detour_strafe
            leg = walk_to_waypoint(
                goal,
                state,
                read=resilient_reader,
                send=runtime.send_key,
                allowed=lambda s: (runtime.running and not s['dead'] and not s['chat_open'] and not s['game_menu']
                                   and (leg_guard is None or leg_guard(s, goal))),
                arrival_radius=arrival_radius,
                heading_tolerance=0.14,
                continuous_run=True,
                steer_while_running=True,
                steer_deadband_rad=0.175,
                steer_stop_turn_rad=1.05,
                stop_if=lambda s: bool(s['combat']) or (stop_if is not None and bool(stop_if(s))),
                max_stalls=max_stalls,
                detour_strafe=detour_strafe,
                downstream_goals=route[idx + 1:],
                nav3d=nav3d,
                zone_hash=state.get('zone_hash'),
                max_step_s=max(float(max_step_s), 15.0),
                timeout=max(1.0, deadline - runtime.clock()),
                ghost=False,
                clock=runtime.clock,
                sleep=runtime.sleep,
                lease_type=lease_type,
                **({'xy_ratio': xy_ratio} if xy_ratio is not None else {}),
            )
            state = leg.state
            rec['legs'].append(dict(
                goal=list(goal),
                reached=leg.reached,
                reason=leg.reason,
                pos=list(xy(state)),
                zone_hash=state.get('zone_hash'),
                subzone_hash=state.get('subzone_hash'),
                detours=list(leg.detours),
            ))
            if state['combat']:
                continue
            if stop_if is not None and stop_if(state):
                rec.update(result='stop_condition', final=state)
                return rec
            reset_ambush_if_peaceful(state)
            if leg.reason == 'stop_condition':
                # Combat can clear between the stop predicate and the final sample.
                # Resume this leg rather than treating that stop as arrival.
                continue
            if leg.reached:
                arrived = True
                if leg.reason == 'detour_advanced_to_downstream' and idx + 1 < len(route):
                    cur_xy = xy(state)
                    eff_ratio = xy_ratio if xy_ratio is not None else ELWYNN_XY_RATIO
                    best_j = min(
                        range(idx + 1, len(route)),
                        key=lambda j: world_dist(cur_xy, route[j], eff_ratio),
                    )
                    advanced_to = best_j
                if snap_every and ((idx + 1) % snap_every == 0):
                    runtime.io.capture(runtime.telemetry.capture, f'wp_{idx + 1:02d}.png')
                break
            rec.update(result='route_' + leg.reason, final=state)
            return rec
        if state['dead']:
            rec.update(result='died_on_route', final=state)
            return rec
        if not runtime.running or not arrived:
            rec.update(result='interrupted' if not runtime.running else 'route_timeout', final=state)
            return rec
        idx = advanced_to if advanced_to is not None else (idx + 1)

    rec.update(result='completed' if runtime.running else 'interrupted', final=state)
    return rec


def _read_fresh_for_safety(runtime, *, allow_ui_open=True, timeout=2.0, active_fn=None,
                           max_capture_retries=3):
    """Read a fresh world frame, retrying transient advancing-frame or strip-occlusion hiccups."""
    is_active = active_fn or (lambda: not runtime.handed_off and runtime.command != 'stop')
    deadline = runtime.clock() + timeout
    nudged = False
    capture_failures = 0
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
            if msg == 'capture interrupted':
                capture_failures += 1
                if capture_failures > max_capture_retries:
                    raise
                if not nudged and runtime.telemetry.display_check()['ready']:
                    nudged = True
                    runtime.input_backend.move_mouse_rel(0, -60)
                    runtime.sleep(0.08)
                    continue
                runtime.sleep(0.08)
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return runtime.read(allow_ui_open=allow_ui_open)


def _heading_fn_for_attempt(escape_heading_fn, attempt, *, prev_heading=None, max_turn=math.pi / 2):
    """Bind retry `attempt` to escape heading functions while capping turns <= 90 deg from `prev_heading`."""
    if escape_heading_fn is None:
        if prev_heading is None:
            return None
        return lambda _s: prev_heading % math.tau
    try:
        sig = inspect.signature(escape_heading_fn)
    except (TypeError, ValueError):
        sig = None
    params = sig.parameters if sig is not None else {}
    if 'attempt' in params:
        if 'prev_heading' in params and prev_heading is not None:
            base_fn = lambda s: escape_heading_fn(s, attempt=attempt, prev_heading=prev_heading)
        else:
            base_fn = lambda s: escape_heading_fn(s, attempt=attempt)
    elif attempt <= 0:
        base_fn = escape_heading_fn
    else:
        # Bounded safe offsets (max +-45 deg from base, max <= 71 deg step between consecutive attempts).
        offsets = (0.0, 0.45, -0.45, 0.78, -0.78)
        delta = offsets[attempt % len(offsets)]

        def base_fn(s):
            base = escape_heading_fn(s)
            return None if base is None else (base + delta) % math.tau

    if prev_heading is None or max_turn is None:
        return base_fn

    def clamped_fn(s):
        h = base_fn(s)
        return clamp_escape_heading(h, prev_heading, max_turn=max_turn)

    return clamped_fn


def _confirm_out_of_combat(runtime, state, *, required_frames=3, timeout=1.5, active_fn=None):
    """Require consecutive advancing fresh frames with `combat=False` and `dead=False`."""
    is_active = active_fn or (lambda: not runtime.handed_off and runtime.command != 'stop')
    if state['dead'] or state['combat']:
        return False, state
    confirmed = [state]
    if required_frames <= 1:
        return True, state
    deadline = runtime.clock() + timeout
    while is_active() and len(confirmed) < required_frames and runtime.clock() < deadline:
        try:
            nxt = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=0.6, active_fn=is_active)
        except (RuntimeError, ValueError):
            runtime.sleep(0.04)
            continue
        state = nxt
        if state['dead'] or state['combat']:
            return False, state
        if frames_advance(confirmed[-1], state):
            confirmed.append(state)
        runtime.sleep(0.04)
    return (len(confirmed) >= required_frames and not state['dead'] and not state['combat']), state


def _close_game_menu(runtime, *, active, strip_nudge, can_act=None):
    """Close WoW's GameMenu reliably without pressing Esc or occluding the telemetry strip.

    Primary path clicks `MainMenuMicroButton` (`SCREEN_MAIN_MENU_BUTTON = (1285, 1055)`,
    400px clear of the 7px telemetry strip at rows 650..686), which toggles `GameMenuFrame`
    closed in WoW 3.3.5a. Only if `game_menu` remains True does it fall back to
    `GameMenuButtonContinue` (`SCREEN_MENU_RETURN_BUTTON = (960, 650)`), immediately
    retracting the cursor upward after every click or failure to keep telemetry clear.
    """
    is_alive = can_act or (lambda: not runtime.handed_off and runtime.command != 'stop')
    try:
        cur = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_alive)
    except (RuntimeError, ValueError):
        return runtime.latest
    if cur is not None and not cur.get('game_menu'):
        return cur

    def _wait_menu_closed(wait_s=1.2):
        end = runtime.clock() + wait_s
        while is_alive() and runtime.clock() < end:
            try:
                st = runtime.read(allow_ui_open=True)
            except (RuntimeError, ValueError):
                runtime.sleep(0.04)
                continue
            if not st.get('game_menu'):
                return st
            runtime.sleep(0.04)
        return None

    # Primary: toggle GameMenu closed via MainMenuMicroButton (far away from rows 650..686).
    main_hash = name_hash('MainMenuMicroButton')
    main_res = aim_and_click(
        screen_to_raw_ui(*SCREEN_MAIN_MENU_BUTTON),
        read=lambda: _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.2, active_fn=is_alive),
        move_rel=runtime.move_mouse_rel,
        click=lambda: runtime.click_mouse('left'),
        active=active,
        focus_check=lambda s: s.get('mouse_focus_hash') == main_hash,
        strip_nudge=strip_nudge,
        budget=2.2,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    if main_res.ok:
        closed = _wait_menu_closed(1.2)
        if closed is not None:
            return closed

    latest = runtime.latest
    if latest is not None and not latest.get('game_menu'):
        return latest

    # Fallback: GameMenuButtonContinue (sits over telemetry rows 650..686 -> ALWAYS retract upward).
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
    else:
        closed = _wait_menu_closed(1.2)
        if closed is not None:
            return closed
        if runtime.telemetry.display_check()['ready']:
            runtime.move_mouse_rel(0, -65, require_fresh=False)
    return runtime.latest


def _drain_combat_first(runtime, *, ambush_state, nova_tracker, action_bar,
                        escape_heading_fn, escape_bounds_fn, origin,
                        blink_tracker=None, session_cooldowns=None,
                        max_rounds=3, budget_s=None, confirm_clear_frames=2,
                        attempt_offset=0, max_read_failures=3,
                        prev_escape_heading=None, max_turn_rad=math.pi / 2,
                        flee_only=False, cleared_trail=None,
                        combat_config=None, retreat_config=None,
                        recently_killed_guids=None,
                        nav3d=None, retreat_goal_world=None,
                        escape_paths=None,
                        active_fn=None, lease_type=TimedKey):
    """Counterattack-first combat drain: never abandon an active wilderness fight."""
    is_active = active_fn or (lambda: not runtime.handed_off and runtime.command != 'stop')
    if action_bar is not None:
        bar = action_bar
    else:
        from .constants import load_live_action_bar_config
        bar = load_live_action_bar_config()
    ambushes = []
    state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.0, active_fn=is_active)
    deadline = (runtime.clock() + budget_s) if budget_s is not None else None
    consecutive_read_errors = 0
    active_escape_heading = prev_escape_heading

    def active_input():
        return is_active() and runtime.can_send_input()

    def strip_nudge(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    for round_idx in range(max_rounds):
        if not is_active() or state['dead']:
            break
        if deadline is not None and runtime.clock() >= deadline:
            break
        if not state['combat']:
            cleared, state = _confirm_out_of_combat(
                runtime,
                state,
                required_frames=confirm_clear_frames,
                active_fn=is_active,
            )
            if cleared or state['dead']:
                break
            if not state['combat']:
                runtime.sleep(0.08)
                continue
        if state.get('game_menu'):
            _close_game_menu(runtime, active=active_input, strip_nudge=strip_nudge, can_act=is_active)
            state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active)
            if state['dead'] or not state['combat']:
                cleared, state = _confirm_out_of_combat(
                    runtime,
                    state,
                    required_frames=confirm_clear_frames,
                    active_fn=is_active,
                )
                if cleared or state['dead']:
                    break
                if not state['combat']:
                    runtime.sleep(0.08)
                    continue

        before_xp = state.get('xp', 0)
        before_lvl = state.get('level', 0)
        before_max = state.get('xp_max', 0)
        before_target_guid = state.get('target_guid', ZERO_GUID)
        before_attacker_guid = state.get('attacker_guid', ZERO_GUID)
        eff_killed_guids = (
            recently_killed_guids
            if recently_killed_guids is not None
            else getattr(runtime, 'recently_killed_guids', None)
        )
        eff_attacker_count = getattr(runtime, 'attacker_count', None)
        eff_enable_two_mob_kite = (
            bool(combat_config.enable_two_mob_kite)
            if combat_config is not None
            else True
        )
        round_attempt = attempt_offset + round_idx
        round_heading_fn = _heading_fn_for_attempt(
            escape_heading_fn,
            round_attempt,
            prev_heading=active_escape_heading,
            max_turn=max_turn_rad,
        )
        round_run_s = min(35.0, max(1.5, deadline - runtime.clock())) if deadline is not None else 35.0
        runtime.phase(f'{origin}_ambush_defense')
        try:
            if _should_flee_only(state, flee_only):
                esc = retreat_with_nova(
                    state,
                    read=lambda: _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active),
                    send=runtime.send_key,
                    running=is_active,
                    nova_tracker=nova_tracker,
                    blink_tracker=blink_tracker,
                    session_cooldowns=session_cooldowns,
                    heading_fn=round_heading_fn,
                    in_bounds=escape_bounds_fn,
                    allow_nova=True,
                    nova_require_close=False,
                    prev_escape_heading=active_escape_heading,
                    max_turn_rad=max_turn_rad,
                    cleared_trail=cleared_trail,
                    action_bar=bar,
                    max_run_s=round_run_s,
                    retreat_config=retreat_config,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
                out = dict(
                    state=esc['after'],
                    actions=['retreat'],
                    decision='flee_only_escape',
                    origin=f'{origin}_round_{round_attempt + 1}',
                    retreat=esc,
                )
            else:
                out = handle_ambush(
                    state,
                    f'{origin}_round_{round_attempt + 1}',
                    ambush_state=ambush_state,
                    read=lambda: _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active),
                    send=runtime.send_key,
                    running=is_active,
                    multiple=runtime.multiple_attackers,
                    attacker_count=eff_attacker_count,
                    enable_two_mob_kite=eff_enable_two_mob_kite,
                    combat_config=combat_config,
                    retreat_config=retreat_config,
                    recently_killed_guids=eff_killed_guids,
                    max_level_delta=(
                        combat_config.effective_ambush_level_delta()
                        if combat_config is not None
                        else None
                    ),
                    max_hp_cap=(
                        combat_config.counterattack_max_hp
                        if combat_config is not None
                        else None
                    ),
                    nova_tracker=nova_tracker,
                    blink_tracker=blink_tracker,
                    session_cooldowns=session_cooldowns,
                    heading_fn=round_heading_fn,
                    in_bounds=escape_bounds_fn,
                    action_bar=bar,
                    max_run_s=round_run_s,
                    prev_escape_heading=active_escape_heading,
                    max_turn_rad=max_turn_rad,
                    cleared_trail=cleared_trail,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
            consecutive_read_errors = 0
        except (RuntimeError, ValueError) as exc:
            consecutive_read_errors += 1
            ambushes.append(dict(
                origin=f'{origin}_round_{round_attempt + 1}',
                actions=[],
                decision='transient_read_error',
                error=str(exc),
                xp_gain=0,
                state=runtime.latest or state,
            ))
            if consecutive_read_errors > max_read_failures:
                raise
            runtime.sleep(0.15)
            state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.5, active_fn=is_active)
            ambush_state.fight_used = False
            ambush_state.retreat_used = False
            continue

        state = out['state']
        ret_info = out.get('retreat')
        if ret_info is not None:
            if ret_info.get('stalled'):
                # Real physical obstacle ahead: allow wider detour on the next round.
                active_escape_heading = None
            elif ret_info.get('final_heading') is not None:
                active_escape_heading = ret_info['final_heading']
            elif ret_info.get('target_heading') is not None:
                active_escape_heading = ret_info['target_heading']
        if state.get('level', 0) == before_lvl:
            xp_gain = max(0, state.get('xp', 0) - before_xp)
        else:
            xp_gain = max(0, before_max - before_xp + state.get('xp', 0))
        out['xp_gain'] = xp_gain
        fight_obj = out.get('fight')
        fight_outcome = getattr(fight_obj, 'outcome', None) if fight_obj is not None else None
        killed_in_round = bool(
            xp_gain > 0
            or state.get('target_dead')
            or fight_outcome in ('two_mob_primary_killed', 'three_add_primary_killed', 'multi_harvest_kill')
        )
        if killed_in_round and hasattr(runtime, 'remove_attacker'):
            killed_guid = (
                (getattr(fight_obj, 'guid', None) if fight_obj is not None else None)
                or (before_target_guid if before_target_guid != ZERO_GUID else None)
                or (before_attacker_guid if before_attacker_guid != ZERO_GUID else None)
                or state.get('target_guid')
            )
            if killed_guid and killed_guid != ZERO_GUID:
                runtime.remove_attacker(killed_guid)
        if hasattr(runtime, 'record_live_metrics'):
            _rec_sk = (getattr(fight_obj, 'skill_stats', None) or {}) if fight_obj is not None else {}
            _rec_retreated = bool(ret_info or any('retreat' in str(a) for a in (out.get('actions') or ())))
            runtime.record_live_metrics(
                fights=(1 if fight_obj is not None else 0),
                retreats=(1 if _rec_retreated else 0),
                wand_finisher_attempts=int(_rec_sk.get('wand_finisher_attempts', 0) or 0),
                wand_finisher_kills=int(_rec_sk.get('wand_finisher_kills', 0) or 0),
            )
        if xp_gain > 0:
            if hasattr(runtime, 'record_gain'):
                runtime.record_gain(xp_gain, guid=state.get('attacker_guid'), after=state)
            else:
                runtime.last_gain = dict(at=time.time(), xp=xp_gain, guid=state.get('attacker_guid'))
        ambushes.append(out)
        if state['dead']:
            if session_cooldowns is not None:
                session_cooldowns.pop('dense_mob_combat_kite_used', None)
            break
        if not state['combat']:
            cleared, state = _confirm_out_of_combat(
                runtime,
                state,
                required_frames=confirm_clear_frames,
                active_fn=is_active,
            )
            if cleared:
                ambush_state.observe_clear(state)
                if session_cooldowns is not None:
                    session_cooldowns.pop('dense_mob_combat_kite_used', None)
                if hasattr(runtime, 'clear_attackers'):
                    runtime.clear_attackers()
                active_escape_heading = None
                break
            if state['dead']:
                if session_cooldowns is not None:
                    session_cooldowns.pop('dense_mob_combat_kite_used', None)
                break
        # If combat continues after one AmbushResponse cycle, re-read fresh frame before next round.
        runtime.sleep(0.15)
        try:
            state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_active)
        except (RuntimeError, ValueError):
            consecutive_read_errors += 1
            if consecutive_read_errors > max_read_failures:
                raise
            continue
        if not state['combat']:
            cleared, state = _confirm_out_of_combat(
                runtime,
                state,
                required_frames=confirm_clear_frames,
                active_fn=is_active,
            )
            if cleared:
                ambush_state.observe_clear(state)
                if session_cooldowns is not None:
                    session_cooldowns.pop('dense_mob_combat_kite_used', None)
                if hasattr(runtime, 'clear_attackers'):
                    runtime.clear_attackers()
                active_escape_heading = None
                break
            if state['dead']:
                if session_cooldowns is not None:
                    session_cooldowns.pop('dense_mob_combat_kite_used', None)
                break
        # Allow a fresh defense cycle if combat persists or a new add engaged.
        ambush_state.fight_used = False
        ambush_state.retreat_used = False

    return state, ambushes


def logout_via_menu(runtime, *, selection_reference, allow_open_menu=False,
                    confirm_timeout=32.0, defend_on_combat=True,
                    action_bar=None,
                    escape_heading_fn=eastvale_safe_escape_heading,
                    escape_bounds_fn=eastvale_safe_escape_bounds,
                    flee_only=False,
                    cleared_trail=None,
                    combat_config=None,
                    retreat_config=None,
                    recently_killed_guids=None,
                    nav3d=None,
                    retreat_goal_world=None,
                    escape_paths=None,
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
    if action_bar is not None:
        bar = action_bar
    else:
        from .constants import load_live_action_bar_config
        bar = load_live_action_bar_config()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)

    def can_act():
        return not runtime.handed_off and runtime.command != 'stop'

    def active():
        return can_act() and runtime.can_send_input()

    def strip_nudge(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    attempt = 0

    def _defend_and_rest(origin_tag, cur_state=None):
        """Close GameMenu first, counterattack/drain combat, then rest if HP < 60%."""
        st_now = cur_state or runtime.latest
        if st_now is None or st_now.get('game_menu'):
            _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
        after_fight, fought = _drain_combat_first(
            runtime,
            ambush_state=ambush,
            nova_tracker=nova,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            origin=origin_tag,
            flee_only=flee_only,
            cleared_trail=cleared_trail,
            combat_config=combat_config,
            retreat_config=retreat_config,
            recently_killed_guids=recently_killed_guids,
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            active_fn=can_act,
            lease_type=lease_type,
        )
        rec['ambushes'].extend(fought)
        if after_fight['dead'] or after_fight['combat']:
            return after_fight, False

        # Post-combat low HP (< 60%): rest / eat bread before attempting to log out again.
        max_hp = after_fight.get('max_health') or 0
        if (can_act()
                and not after_fight['dead']
                and not after_fight['combat']
                and max_hp > 0
                and after_fight.get('health', 0) * 100 < 60 * max_hp):
            rec['post_combat_rested'] = True
            for _rest_round in range(2):
                if not can_act() or after_fight['dead'] or after_fight['combat']:
                    break
                max_hp = after_fight.get('max_health') or 0
                if max_hp <= 0 or after_fight.get('health', 0) * 100 >= 60 * max_hp:
                    break
                if after_fight.get('game_menu'):
                    _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                runtime.phase('logout_post_combat_rest')
                target_hp = int(max_hp * 0.68)
                has_tel = bool(after_fight.get('consumables_telemetry'))
                try:
                    if has_tel and not after_fight.get('has_food'):
                        if bar.conjure_food_key is not None and after_fight.get('power', 0) >= 60 and hasattr(runtime, 'tap_key'):
                            if runtime.running:
                                after_fight = rest_until_ready(
                                    runtime,
                                    min_hp_pct=68,
                                    min_mana=0,
                                    target_mana_pct=0,
                                    eat_when_sitting_hp_pct=68,
                                    use_consumables=True,
                                    auto_conjure=True,
                                    action_bar=bar,
                                    timeout=14.0,
                                )
                            else:
                                runtime.tap_key(bar.conjure_food_key)
                                cast_end = runtime.clock() + 3.4
                                saw_cast = False
                                while can_act() and runtime.clock() < cast_end:
                                    runtime.sleep(0.10)
                                    after_fight = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=can_act)
                                    if after_fight['dead'] or after_fight['combat']:
                                        break
                                    if after_fight.get('casting'):
                                        saw_cast = True
                                    elif saw_cast:
                                        break
                                if (not after_fight['dead'] and not after_fight['combat']
                                        and bar.food_key is not None):
                                    runtime.tap_key(bar.food_key)
                                    eat_end = runtime.clock() + 12.0
                                    while can_act() and runtime.clock() < eat_end:
                                        runtime.sleep(0.25)
                                        after_fight = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=can_act)
                                        if after_fight['dead'] or after_fight['combat'] or after_fight.get('health', 0) >= target_hp:
                                            break
                        else:
                            wait_end = runtime.clock() + 10.0
                            while can_act() and runtime.clock() < wait_end:
                                runtime.sleep(0.25)
                                after_fight = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=can_act)
                                if after_fight['dead'] or after_fight['combat'] or after_fight.get('health', 0) >= target_hp:
                                    break
                    elif bar.food_key is not None and hasattr(runtime, 'tap_key'):
                        runtime.tap_key(bar.food_key)
                        eat_end = runtime.clock() + 12.0
                        while can_act() and runtime.clock() < eat_end:
                            runtime.sleep(0.25)
                            after_fight = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=can_act)
                            if after_fight['dead'] or after_fight['combat'] or after_fight.get('health', 0) >= target_hp:
                                break
                    else:
                        wait_end = runtime.clock() + 10.0
                        while can_act() and runtime.clock() < wait_end:
                            runtime.sleep(0.25)
                            after_fight = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=can_act)
                            if after_fight['dead'] or after_fight['combat'] or after_fight.get('health', 0) >= target_hp:
                                break
                except (RuntimeError, ValueError):
                    break
                if after_fight['dead']:
                    return after_fight, False
                if after_fight['combat']:
                    after_fight, fought2 = _drain_combat_first(
                        runtime,
                        ambush_state=ambush,
                        nova_tracker=nova,
                        action_bar=bar,
                        escape_heading_fn=escape_heading_fn,
                        escape_bounds_fn=escape_bounds_fn,
                        origin=f'{origin_tag}_rest_ambush',
                        flee_only=flee_only,
                        cleared_trail=cleared_trail,
                        combat_config=combat_config,
                        retreat_config=retreat_config,
                        recently_killed_guids=recently_killed_guids,
                        nav3d=nav3d,
                        retreat_goal_world=retreat_goal_world,
                        escape_paths=escape_paths,
                        active_fn=can_act,
                        lease_type=lease_type,
                    )
                    rec['ambushes'].extend(fought2)
                    if after_fight['dead'] or after_fight['combat']:
                        return after_fight, False
                    continue
                break
        runtime.phase('safe_menu_logout')
        return after_fight, True

    def quiet(s):
        return bool(
            can_act()
            and s.get('player_guid') == expected_guid
            and (allow_open_menu or attempt > 0 or not s.get('game_menu'))
            and not is_in_water(s)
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
                if probe_state.get('game_menu'):
                    _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                rec['result'] = 'quiet_precondition'
                rec['last_world_frame'] = probe_state
                return rec
            probe_state, ok_continue = _defend_and_rest('logout_preflight', probe_state)
            if not ok_continue:
                rec['result'] = 'logout_interrupted_by_combat_or_death'
                rec['last_world_frame'] = probe_state
                return rec

        # Strictly prohibit clicking menu logout while in water (avoids logout_click_cursor_unresponsive)
        # and auto-swim due East onto Duskwood east dry land if west-river escape left us in river/Westfall.
        need_east_return = (
            escape_bounds_fn is duskwood_nw_escape_bounds
            and needs_duskwood_east_bank_return(probe_state)
        )
        if is_in_water(probe_state) or need_east_return:
            if probe_state.get('game_menu'):
                _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                probe_state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.0, active_fn=can_act)
            if need_east_return or probe_state.get('zone_hash') in (HASH_ZONE_DUSKWOOD, HASH_ZONE_WESTFALL):
                rr = swim_to_duskwood_east_bank(
                    runtime,
                    probe_state,
                    budget_s=28.0,
                    allow_ui_open=True,
                    active_fn=can_act,
                    lease_type=lease_type,
                )
                rec['river_return'] = {k: v for k, v in rr.items() if k != 'after'}
                probe_state = rr['after']
                if probe_state.get('dead'):
                    rec['result'] = 'logout_blocked_player_dead'
                    rec['last_world_frame'] = probe_state
                    return rec
                if probe_state.get('combat'):
                    if not defend_on_combat:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = probe_state
                        return rec
                    probe_state, ok_continue = _defend_and_rest('logout_river_return', probe_state)
                    if not ok_continue:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = probe_state
                        return rec
                    continue
            if is_in_water(probe_state):
                rec['result'] = 'logout_blocked_in_water'
                rec['last_world_frame'] = probe_state
                return rec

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
                after_fight, ok_continue = _defend_and_rest('logout_quiet_wait', latest)
                if not ok_continue:
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    rec['last_world_frame'] = after_fight
                    return rec
                continue
            if latest is not None:
                rec['last_world_frame'] = latest
            return rec

        state = frames[-1]

        # Step 1: open game menu via MainMenuMicroButton if not already open.
        chat_logout_submitted = False
        ui_errors_before_logout = state.get('ui_errors', 0) or 0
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
                if latest and latest.get('dead'):
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    rec['last_world_frame'] = latest
                    return rec
                if latest and latest.get('combat'):
                    if not defend_on_combat:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = latest
                        return rec
                    after_fight, ok_continue = _defend_and_rest('logout_menu_aim', latest)
                    if not ok_continue:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = after_fight
                        return rec
                    continue
                if menu_res.reason in ('frame_timeout_during_aim', 'focus_lost_before_click', 'inactive') and attempt < max_combat_retries:
                    runtime.sleep(0.18)
                    continue
                # Fallback to `/logout` chat command when MainMenuMicroButton loses focus / exhausts aim budget.
                if (menu_res.reason in ('budget_exhausted', 'step_budget_exhausted', 'focus_mismatch_at_target')
                        and hasattr(runtime, 'type_text')
                        and hasattr(runtime, 'tap_key')):
                    from .town import send_chat_command
                    ui_errors_before_logout = (latest.get('ui_errors', 0) or 0) if latest else (state.get('ui_errors', 0) or 0)
                    try:
                        if getattr(runtime, 'running', False):
                            chat_res = send_chat_command(runtime, '/logout')
                        else:
                            chat_res = send_chat_command(runtime, '/logout', active_fn=can_act)
                    except (RuntimeError, ValueError) as exc:
                        chat_res = dict(ok=False, reason=f'chat_error:{exc}', state=runtime.latest)
                    rec['logout_fallback'] = 'chat_logout'
                    rec['menu_button_error'] = 'menu_button_' + menu_res.reason
                    rec['chat_logout'] = {k: v for k, v in chat_res.items() if k != 'state'}
                    chat_st = chat_res.get('state') or runtime.latest
                    if chat_st and chat_st.get('dead'):
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = chat_st
                        return rec
                    if chat_res.get('reason') == 'interrupted_by_combat' or (chat_st and chat_st.get('combat')):
                        if not defend_on_combat:
                            rec['result'] = 'logout_interrupted_by_combat_or_death'
                            rec['last_world_frame'] = chat_st
                            return rec
                        after_fight, ok_continue = _defend_and_rest('logout_chat_fallback_ambush', chat_st)
                        if not ok_continue:
                            rec['result'] = 'logout_interrupted_by_combat_or_death'
                            rec['last_world_frame'] = after_fight
                            return rec
                        continue
                    if chat_res.get('ok'):
                        chat_logout_submitted = True
                        if chat_st is not None:
                            state = chat_st
                if not chat_logout_submitted:
                    rec['result'] = 'menu_button_' + menu_res.reason
                    if latest is not None:
                        rec['last_world_frame'] = latest
                    return rec

            if not chat_logout_submitted:
                open_deadline = runtime.clock() + 3.0
                opened = None
                interrupted_combat = False
                open_read_errors = 0
                while can_act() and runtime.clock() < open_deadline:
                    try:
                        cand = runtime.read(allow_ui_open=True)
                        open_read_errors = 0
                    except (RuntimeError, ValueError) as exc:
                        rec['last_read_error'] = str(exc)
                        if str(exc) == 'waiting for advancing game frames':
                            runtime.sleep(0.04)
                            continue
                        open_read_errors += 1
                        if open_read_errors <= 3:
                            if str(exc) == 'capture interrupted' and runtime.telemetry.display_check()['ready']:
                                strip_nudge(0, -60)
                            runtime.sleep(0.08)
                            continue
                        rec['result'] = 'menu_open_read_error'
                        if runtime.latest is not None:
                            rec['last_world_frame'] = runtime.latest
                        return rec
                    if cand.get('dead'):
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = cand
                        return rec
                    if cand.get('combat'):
                        interrupted_combat = True
                        rec['last_world_frame'] = cand
                        break
                    if cand.get('game_menu'):
                        opened = cand
                        break
                    runtime.sleep(0.05)

                if interrupted_combat:
                    if not defend_on_combat:
                        if rec.get('last_world_frame', {}).get('game_menu'):
                            _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        return rec
                    after_fight, ok_continue = _defend_and_rest('logout_menu_open', rec.get('last_world_frame'))
                    if not ok_continue:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = after_fight
                        return rec
                    continue

                if opened is None:
                    rec['result'] = 'menu_open_unconfirmed'
                    if runtime.latest is not None:
                        rec['last_world_frame'] = runtime.latest
                    return rec
                state = opened

        # Step 2: locate Logout button on current frame image, aim via servo, verify focus, click once.
        if not chat_logout_submitted:
            img = runtime.last_image
            runtime.io.capture(lambda: img, 'logout_menu.png')
            logout_screen = find_logout_button(img) if (img is not None and game_menu_open(img)) else None
            if logout_screen is None:
                latest = runtime.latest
                if defend_on_combat and latest and latest.get('combat') and not latest.get('dead'):
                    after_fight, ok_continue = _defend_and_rest('logout_menu_missing', latest)
                    if not ok_continue:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = after_fight
                        return rec
                    continue
                rec['result'] = 'logout_button_not_detected'
                if latest is not None:
                    rec['last_world_frame'] = latest
                return rec

            ui_errors_before_logout = state.get('ui_errors', 0) or 0
            logout_hash = name_hash('GameMenuButtonLogout')
            click_res = aim_and_click(
                screen_to_raw_ui(*logout_screen),
                read=lambda: runtime.read(allow_ui_open=True),
                move_rel=runtime.move_mouse_rel,
                click=lambda: runtime.click_mouse('left'),
                active=active,
                focus_check=lambda s: (
                    s.get('mouse_focus_hash') == logout_hash
                    and not s.get('combat')
                    and not s.get('dead')
                    and (s.get('ui_errors', 0) or 0) <= ui_errors_before_logout
                ),
                strip_nudge=strip_nudge,
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            if not click_res.ok:
                latest = runtime.latest
                if latest and latest.get('dead'):
                    rec['result'] = 'logout_interrupted_by_combat_or_death'
                    rec['last_world_frame'] = latest
                    return rec
                ui_err_bumped = bool(latest and (latest.get('ui_errors', 0) or 0) > ui_errors_before_logout)
                if latest and (latest.get('combat') or ui_err_bumped):
                    if ui_err_bumped:
                        rec['logout_ui_error'] = True
                    if not defend_on_combat:
                        _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = latest
                        return rec
                    after_fight, ok_continue = _defend_and_rest('logout_click_ambush', latest)
                    if not ok_continue:
                        rec['result'] = 'logout_interrupted_by_combat_or_death'
                        rec['last_world_frame'] = after_fight
                        return rec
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
                if latest is not None:
                    rec['last_world_frame'] = latest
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
                ui_err_bumped = (state.get('ui_errors', 0) or 0) > ui_errors_before_logout
                if state['combat'] or ui_err_bumped:
                    if ui_err_bumped:
                        rec['logout_ui_error'] = True
                    countdown_ambushed = True
                    break
            runtime.sleep(0.18)

        if countdown_ambushed:
            if not defend_on_combat:
                if state.get('game_menu'):
                    _close_game_menu(runtime, active=active, strip_nudge=strip_nudge, can_act=can_act)
                rec['result'] = 'logout_interrupted_by_combat_or_death'
                return rec
            after_fight, ok_continue = _defend_and_rest('logout_countdown', state)
            if not ok_continue:
                rec['result'] = 'logout_interrupted_by_combat_or_death'
                rec['last_world_frame'] = after_fight
                return rec
            continue

        return rec

    return rec


def guard_standby(runtime, *, duration_s=None, action_bar=None,
                  escape_heading_fn=eastvale_safe_escape_heading,
                  escape_bounds_fn=eastvale_safe_escape_bounds,
                  logout_on_exit=True, selection_reference=None,
                  enable_loot=True, auto_loot=False,
                  cleared_trail=None, nova_tracker=None, blink_tracker=None,
                  combat_config=None, retreat_config=None,
                  recently_killed_guids=None,
                  nav3d=None, retreat_goal_world=None,
                  escape_paths=None,
                  guard_on_stop=False,
                  poll_s=0.10, lease_type=TimedKey):
    """Active wilderness guardian: never leave the character idle and undefended.

    Continuously monitors live frames. If an ambush occurs in the wilderness,
    counterattacks FIRST (`handle_ambush` -> Fireball + Fire Blast, falling back
    to hotkey Frost Nova + escape only on multi-add / <30% HP / high-level mob),
    loots on kill, rests back to healthy, and resumes guarding. Responds to HTTP
    `POST /logout` or `duration_s` expiry with ambush-guarded `logout_via_menu`.
    When `guard_on_stop=True` (entered via `ensure_safe_finish(..., after='guard')`
    after a graceful `/stop`), remains on active defensive counterattack standby
    until `duration_s` elapses, `/logout`, `/force_stop`, or handoff.
    """
    if action_bar is not None:
        bar = action_bar
    else:
        from .constants import load_live_action_bar_config
        bar = load_live_action_bar_config()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = nova_tracker if nova_tracker is not None else NovaTracker(bar.nova_cooldown_s)
    blink = blink_tracker if blink_tracker is not None else BlinkTracker(bar.blink_cooldown_s)
    started = runtime.clock()
    deadline = (started + duration_s) if duration_s is not None else None
    rec = dict(result='running', ambushes=[], gains=[], armor=None, logout=None)

    def guard_active():
        if runtime.handed_off or runtime.command == 'force_stop':
            return False
        if not guard_on_stop and runtime.command == 'stop':
            return False
        return True

    def combat_active():
        return not runtime.handed_off and runtime.command != 'force_stop'

    state = runtime.wait_ready(allow_ui_open=True, running=guard_active)
    if state['dead']:
        rec.update(result='player_dead', final=state)
        return rec

    if not state['combat']:
        rec['armor'] = ensure_frost_armor(
            state,
            read=runtime.read,
            send=runtime.send_key,
            allowed=lambda s: guard_active() and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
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
        if runtime.command in ('logout', 'force_stop') or runtime.handed_off:
            break
        state = _read_fresh_for_safety(
            runtime,
            allow_ui_open=True,
            timeout=2.0,
            active_fn=combat_active,
        )
        if state['dead']:
            rec.update(result='player_dead', final=state)
            return rec

        if state['combat']:
            after_fight, fought = _drain_combat_first(
                runtime,
                ambush_state=ambush,
                nova_tracker=nova,
                blink_tracker=blink,
                action_bar=bar,
                escape_heading_fn=escape_heading_fn,
                escape_bounds_fn=escape_bounds_fn,
                origin='guard_standby',
                cleared_trail=cleared_trail,
                combat_config=combat_config,
                retreat_config=retreat_config,
                recently_killed_guids=recently_killed_guids,
                nav3d=nav3d,
                retreat_goal_world=retreat_goal_world,
                escape_paths=escape_paths,
                active_fn=combat_active,
                lease_type=lease_type,
            )
            rec['ambushes'].extend(fought)
            state = after_fight
            for item in fought:
                if item.get('xp_gain', 0) > 0:
                    entry = dict(xp=item['xp_gain'], at_mono=runtime.clock(), origin=item.get('origin'))
                    guid = state.get('attacker_guid')
                    if enable_loot and guid and not state['combat'] and not state['dead'] and guard_active():
                        loot_rec = loot_corpse_by_guid(runtime, guid, auto_loot=auto_loot)
                        entry['loot'] = loot_rec.get('result')
                        state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5)
                    rec['gains'].append(entry)
            if state['dead']:
                rec.update(result='player_dead', final=state)
                return rec
            if not state['combat'] and (runtime.command == 'run' or guard_on_stop):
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
        if not guard_active():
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
            cleared_trail=cleared_trail,
            combat_config=combat_config,
            retreat_config=retreat_config,
            recently_killed_guids=recently_killed_guids,
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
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
                       combat_drain_budget_s=90.0,
                       max_drain_cycles=6,
                       confirm_clear_frames=3,
                       flee_only=False,
                       cleared_trail=None,
                       nova_tracker=None,
                       blink_tracker=None,
                       combat_config=None,
                       retreat_config=None,
                       recently_killed_guids=None,
                       nav3d=None,
                       retreat_goal_world=None,
                       escape_paths=None,
                       lease_type=TimedKey):
    """Mandatory post-task safety net: drain active combat FIRST, then logout or guard.

    Ensures no open-world CLI command can ever exit (on success, early boundary stop,
    or exception) leaving the character in combat or standing undefended in the field.
    If combat persists past an initial defense cycle while the player is still alive,
    keeps actively switching safe escape headings, firing Frost Nova as cooldown opens,
    or finishing killable single targets until consecutive fresh out-of-combat frames
    or confirmed death are observed (bounded by `combat_drain_budget_s`).
    """
    if action_bar is not None:
        bar = action_bar
    else:
        from .constants import load_live_action_bar_config
        bar = load_live_action_bar_config()
    if runtime.command == 'logout':
        after = 'logout'
    rec = dict(after=after, result='init', ambushes=[], escape_cycles=[], logout=None, guard=None)

    def is_active():
        return not runtime.handed_off and runtime.command not in ('stop', 'force_stop')

    def is_drain_active():
        return not runtime.handed_off and runtime.command != 'force_stop'

    from .owner import has_active_or_pending_combat

    if runtime.handed_off or runtime.command == 'force_stop':
        rec['result'] = 'skipped_stopped_or_handed_off'
        return rec
    if runtime.command == 'stop':
        latest_chk = runtime.latest
        # HR-005: NEVER skip safety drain/guard on graceful `/stop` when:
        #   1) in combat, under attack, or mid-opener cast (`casting=True` on live hostile target), OR
        #   2) caller requested `after == 'guard'` (post-stop counterattack defense must stay live!).
        if after != 'guard' and not has_active_or_pending_combat(latest_chk):
            rec['result'] = 'skipped_stopped_or_handed_off'
            return rec

    try:
        state = _read_fresh_for_safety(
            runtime,
            allow_ui_open=True,
            timeout=3.0,
            active_fn=is_drain_active,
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

    ambush = AmbushResponse(clock=runtime.clock)
    nova = nova_tracker if nova_tracker is not None else NovaTracker(bar.nova_cooldown_s)
    blink = blink_tracker if blink_tracker is not None else BlinkTracker(bar.blink_cooldown_s)
    session_cooldowns = {
        'icy_veins': IcyVeinsTracker(bar.icy_veins_cooldown_s, duration_s=bar.icy_veins_duration_s),
    }
    drain_deadline = runtime.clock() + combat_drain_budget_s
    attempt_cursor = 0

    def drain_until_safe(cur_state):
        nonlocal attempt_cursor
        cycle = 0
        prev_escape_heading = None
        while is_drain_active() and not cur_state['dead'] and cur_state['combat'] and runtime.clock() < drain_deadline:
            if cycle >= max_drain_cycles:
                break
            remaining = max(1.0, drain_deadline - runtime.clock())
            try:
                cur_state, fought = _drain_combat_first(
                    runtime,
                    ambush_state=ambush,
                    nova_tracker=nova,
                    blink_tracker=blink,
                    session_cooldowns=session_cooldowns,
                    action_bar=bar,
                    escape_heading_fn=escape_heading_fn,
                    escape_bounds_fn=escape_bounds_fn,
                    origin='safe_finish',
                    max_rounds=3,
                    budget_s=remaining,
                    confirm_clear_frames=confirm_clear_frames,
                    attempt_offset=attempt_cursor,
                    prev_escape_heading=prev_escape_heading,
                    flee_only=flee_only,
                    cleared_trail=cleared_trail,
                    combat_config=combat_config,
                    retreat_config=retreat_config,
                    recently_killed_guids=recently_killed_guids,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    active_fn=is_drain_active,
                    lease_type=lease_type,
                )
            except (RuntimeError, ValueError) as exc:
                rec['read_error'] = str(exc)
                latest = runtime.latest or cur_state
                if latest and latest.get('dead'):
                    return latest, 'player_dead'
                return latest, 'telemetry_unavailable'

            rec['ambushes'].extend(fought)
            for item in reversed(fought):
                ret_info = item.get('retreat')
                if ret_info is not None:
                    if ret_info.get('stalled'):
                        prev_escape_heading = None
                    elif ret_info.get('final_heading') is not None:
                        prev_escape_heading = ret_info['final_heading']
                    elif ret_info.get('target_heading') is not None:
                        prev_escape_heading = ret_info['target_heading']
                    break
            attempt_cursor += max(1, len(fought))
            cycle += 1

            if cur_state['dead']:
                return cur_state, 'player_dead'
            if not cur_state['combat']:
                cleared, cur_state = _confirm_out_of_combat(
                    runtime,
                    cur_state,
                    required_frames=confirm_clear_frames,
                    active_fn=is_drain_active,
                )
                if cur_state['dead']:
                    return cur_state, 'player_dead'
                if cleared:
                    prev_escape_heading = None
                    return cur_state, 'cleared'
                if not cur_state['combat']:
                    runtime.sleep(0.10)
                    continue

            # Still alive and in combat: NEVER abandon control! Actively continue escape
            # heading (clamped <= 90 deg from prev_escape_heading unless physically stalled),
            # trigger Frost Nova if CD opened, and keep pulling disengage distance.
            if not is_drain_active() or runtime.clock() >= drain_deadline:
                break
            ambush.fight_used = False
            ambush.retreat_used = False
            alt_heading = _heading_fn_for_attempt(
                escape_heading_fn,
                attempt_cursor,
                prev_heading=prev_escape_heading,
            )
            attempt_cursor += 1
            run_s = min(18.0, max(1.5, drain_deadline - runtime.clock()))
            runtime.phase('safe_finish_persistent_escape')
            try:
                esc = retreat_with_nova(
                    cur_state,
                    read=lambda: _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.0, active_fn=is_drain_active),
                    send=runtime.send_key,
                    running=is_drain_active,
                    nova_tracker=nova,
                    blink_tracker=blink,
                    session_cooldowns=session_cooldowns,
                    heading_fn=alt_heading,
                    in_bounds=escape_bounds_fn,
                    allow_nova=True,
                    nova_require_close=not _should_flee_only(cur_state, flee_only),
                    prev_escape_heading=prev_escape_heading,
                    cleared_trail=cleared_trail,
                    action_bar=bar,
                    max_run_s=run_s,
                    retreat_config=retreat_config,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                    lease_type=lease_type,
                )
            except (RuntimeError, ValueError) as exc:
                rec['read_error'] = str(exc)
                runtime.sleep(0.15)
                try:
                    cur_state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.5, active_fn=is_drain_active)
                except (RuntimeError, ValueError):
                    return runtime.latest or cur_state, 'telemetry_unavailable'
                continue

            cur_state = esc['after']
            if esc.get('stalled'):
                prev_escape_heading = None
            elif esc.get('final_heading') is not None:
                prev_escape_heading = esc['final_heading']
            elif esc.get('target_heading') is not None:
                prev_escape_heading = esc['target_heading']
            rec['escape_cycles'].append(dict(
                cycle=cycle,
                attempt=attempt_cursor,
                target_heading=esc.get('target_heading'),
                final_heading=esc.get('final_heading'),
                heading_clamped_from=esc.get('heading_clamped_from'),
                boundary_slides=esc.get('boundary_slides', []),
                combat_exit_passed=esc.get('combat_exit_passed', False),
                boundary_stop=bool(esc.get('boundary_stop')),
                nova_succeeded=bool((esc.get('nova') or {}).get('succeeded') or (esc.get('moving_nova') or {}).get('succeeded')),
                blink_count=esc.get('blink_count', 0),
                hp_after=cur_state.get('health'),
                combat_after=cur_state.get('combat'),
                dead_after=cur_state.get('dead'),
                pos=list(xy(cur_state)),
            ))
            if cur_state['dead']:
                return cur_state, 'player_dead'
            if not cur_state['combat']:
                cleared, cur_state = _confirm_out_of_combat(
                    runtime,
                    cur_state,
                    required_frames=confirm_clear_frames,
                    active_fn=is_drain_active,
                )
                if cur_state['dead']:
                    return cur_state, 'player_dead'
                if cleared:
                    prev_escape_heading = None
                    return cur_state, 'cleared'
                if not cur_state['combat']:
                    runtime.sleep(0.10)
                    continue
            runtime.sleep(0.15)

        if cur_state['dead']:
            return cur_state, 'player_dead'
        if not cur_state['combat']:
            cleared, cur_state = _confirm_out_of_combat(
                runtime,
                cur_state,
                required_frames=confirm_clear_frames,
                active_fn=is_drain_active,
            )
            if cur_state['dead']:
                return cur_state, 'player_dead'
            if cleared:
                return cur_state, 'cleared'
        if not is_drain_active():
            return cur_state, 'stopped_during_combat_drain'
        return cur_state, 'combat_unresolved_timeout'

    # Step 0.5 (HR-005): If an opening cast/projectile is in flight (`casting=True` on a live hostile
    # target or `target_attacking_player`), wait up to 3.2s for projectile impact so we never exit
    # right before the Frostbolt lands and aggros the mob!
    if (not state['combat'] and not state['dead']
            and is_drain_active()
            and has_active_or_pending_combat(state)):
        pull_grace_end = runtime.clock() + 3.2
        init_hp = int(state.get('health', 0) or 0)
        while is_drain_active() and runtime.clock() < pull_grace_end:
            runtime.sleep(0.15)
            try:
                state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=1.5, active_fn=is_drain_active)
            except (RuntimeError, ValueError):
                break
            if state['dead']:
                rec.update(result='player_dead', final=state)
                return rec
            if state['combat'] or int(state.get('health', 0) or 0) < init_hp:
                break

    # Step 1 (ALWAYS): never exit while alive in combat — actively drain until out of combat or dead!
    if state['combat']:
        state, status = drain_until_safe(state)
        if status != 'cleared':
            rec.update(result=status, final=state)
            return rec
        if runtime.command == 'stop' and after != 'guard':
            rec.update(result='stopped_after_combat_drain', final=state)
            return rec
    elif runtime.command == 'stop' and after != 'guard':
        rec.update(result='skipped_stopped_or_handed_off', final=state)
        return rec

    # Step 1.25: If Duskwood NW west-river escape left us in the West River (x < 0.095)
    # or across in Westfall (zone_hash != 16437), or anywhere in water, swim due East
    # back onto Duskwood east dry land (x >= 0.100, zone_hash == 16437) BEFORE eating or
    # opening the logout menu!
    for _rr_round in range(2):
        need_east = (
            escape_bounds_fn is duskwood_nw_escape_bounds
            and needs_duskwood_east_bank_return(state)
        )
        if (not is_active() or state['dead'] or state['combat']
                or (not need_east and not is_in_water(state))):
            break
        if need_east or state.get('zone_hash') in (HASH_ZONE_DUSKWOOD, HASH_ZONE_WESTFALL):
            rr = swim_to_duskwood_east_bank(
                runtime,
                state,
                budget_s=28.0,
                allow_ui_open=True,
                active_fn=is_active,
                lease_type=lease_type,
            )
            rec['river_return'] = {k: v for k, v in rr.items() if k != 'after'}
            state = rr['after']
            if state['dead']:
                rec.update(result='player_dead', final=state)
                return rec
            if state['combat']:
                state, status = drain_until_safe(state)
                if status != 'cleared':
                    rec.update(result=status, final=state)
                    return rec
                continue
        break

    # Step 1.5: avoid standing still for 10s menu-logout at critically low HP (<60%).
    # Retry up to 3 bounded rounds if combat interrupts eating; when `has_food` is False,
    # conjure food and eat via bounded `rest_until_ready` instead of logging out at low HP.
    max_pre_logout_eat_rounds = 3
    eat_round = 0
    while (after == 'logout'
            and is_active()
            and eat_round < max_pre_logout_eat_rounds
            and not state['dead']
            and not state['combat']
            and bar.food_key is not None
            and state.get('consumables_telemetry')
            and (state.get('has_food') or (bar.conjure_food_key is not None and state.get('power', 0) >= 60))
            and state.get('max_health', 0) > 0
            and state.get('health', 0) < int(state['max_health'] * 0.60)):
        eat_round += 1
        runtime.phase('safe_finish_pre_logout_eat')
        target_hp = int(state['max_health'] * 0.68)
        interrupted_by_combat = False
        try:
            if not state.get('has_food'):
                if not is_active():
                    break
                state = rest_until_ready(
                    runtime,
                    min_hp_pct=68,
                    min_mana=0,
                    target_mana_pct=0,
                    eat_when_sitting_hp_pct=68,
                    use_consumables=True,
                    auto_conjure=True,
                    action_bar=bar,
                    timeout=16.0,
                )
                if state['dead']:
                    rec.update(result='player_dead', final=state)
                    return rec
                if state['combat']:
                    interrupted_by_combat = True
                    state, status = drain_until_safe(state)
                    if status != 'cleared':
                        rec.update(result=status, final=state)
                        return rec
            else:
                runtime.tap_key(bar.food_key)
                eat_end = runtime.clock() + 12.0
                while is_active() and runtime.clock() < eat_end:
                    runtime.sleep(0.25)
                    state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.0, active_fn=is_active)
                    if state['dead']:
                        rec.update(result='player_dead', final=state)
                        return rec
                    if state['combat']:
                        interrupted_by_combat = True
                        state, status = drain_until_safe(state)
                        if status != 'cleared':
                            rec.update(result=status, final=state)
                            return rec
                        break
                    if state.get('health', 0) >= target_hp:
                        break
        except (RuntimeError, ValueError):
            break
        if state['dead']:
            rec.update(result='player_dead', final=state)
            return rec
        if not interrupted_by_combat:
            break

    # Step 2: transition cleanly to logout or active guard_standby.
    if after == 'logout':
        if selection_reference is None:
            rec.update(result='missing_selection_reference', final=state)
            return rec
        max_logout_combat_retries = 3
        combat_drain_retries = 0
        read_error_retries = 0
        max_read_error_retries = 2
        while True:
            try:
                logout_out = logout_via_menu(
                    runtime,
                    selection_reference=selection_reference,
                    allow_open_menu=True,
                    defend_on_combat=True,
                    action_bar=bar,
                    escape_heading_fn=escape_heading_fn,
                    escape_bounds_fn=escape_bounds_fn,
                    flee_only=flee_only,
                    cleared_trail=cleared_trail,
                    combat_config=combat_config,
                    retreat_config=retreat_config,
                    recently_killed_guids=recently_killed_guids,
                    nav3d=nav3d,
                    retreat_goal_world=retreat_goal_world,
                    escape_paths=escape_paths,
                    lease_type=lease_type,
                )
            except (RuntimeError, ValueError) as exc:
                rec['read_error'] = str(exc)
                if selection_reference is not None and runtime.telemetry.display_check()['ready']:
                    check_img = runtime.telemetry.capture()
                    if selection_screen_matches(check_img, selection_reference):
                        runtime.io.capture(lambda: check_img, 'logged_out.png')
                        rec['logout'] = dict(result='character_selection_confirmed', recovered_from_error=str(exc))
                        rec.update(result='character_selection_confirmed', final=runtime.latest or state)
                        return rec
                read_error_retries += 1
                if read_error_retries > max_read_error_retries or not is_active():
                    rec.update(result='telemetry_unavailable', final=runtime.latest or state)
                    return rec
                runtime.sleep(0.15)
                try:
                    state = _read_fresh_for_safety(runtime, allow_ui_open=True, timeout=2.5, active_fn=is_active)
                except (RuntimeError, ValueError):
                    continue
                if state['dead']:
                    rec.update(result='player_dead', final=state)
                    return rec
                if state['combat'] and runtime.clock() < drain_deadline and combat_drain_retries < max_logout_combat_retries:
                    combat_drain_retries += 1
                    state, status = drain_until_safe(state)
                    if status != 'cleared':
                        rec.update(result=status, final=state)
                        return rec
                continue

            read_error_retries = 0
            rec['logout'] = logout_out
            rec['result'] = logout_out['result']
            last_frame = logout_out.get('last_world_frame') or runtime.latest or state
            rec['final'] = last_frame
            if rec['result'] == 'character_selection_confirmed':
                return rec
            if last_frame and last_frame.get('dead'):
                rec['result'] = 'player_dead'
                return rec
            if (is_active()
                    and last_frame
                    and not last_frame.get('dead')
                    and last_frame.get('combat')
                    and runtime.clock() < drain_deadline
                    and combat_drain_retries < max_logout_combat_retries):
                combat_drain_retries += 1
                state, status = drain_until_safe(last_frame)
                if status != 'cleared':
                    rec.update(result=status, final=state)
                    return rec
                # Always retry a final logout after combat clears (even after the 3rd drain).
                continue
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
            cleared_trail=cleared_trail,
            nova_tracker=nova,
            blink_tracker=blink,
            combat_config=combat_config,
            retreat_config=retreat_config,
            recently_killed_guids=recently_killed_guids,
            nav3d=nav3d,
            retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths,
            guard_on_stop=(runtime.command == 'stop'),
            lease_type=lease_type,
        )
        rec['result'] = rec['guard']['result']
        rec['final'] = rec['guard'].get('final', runtime.latest)
        return rec

    rec.update(result='drained_no_logout', final=state)
    return rec


def is_under_attack(state, prev_hp=None):
    """True when live telemetry shows active combat, an attacker, or unexpected HP loss (HR-005)."""
    if not state or state.get('dead'):
        return False
    if state.get('combat') or state.get('target_attacking_player'):
        return True
    if prev_hp is not None and state.get('health', 0) < prev_hp:
        return True
    return False


def guarded_wait(runtime, duration_s, *, stop_if=None, poll_interval_s=0.20,
                 defend_on_combat=True, action_bar=None,
                 escape_heading_fn=eastvale_safe_escape_heading,
                 escape_bounds_fn=eastvale_safe_escape_bounds,
                 max_level_delta=None,
                 allow_ui_open=True, ignore_read_errors=False,
                 lease_type=TimedKey):
    """Combat-guarded wait replacing blind `time.sleep()` during any non-combat activity (HR-005).

    Polls live telemetry every `poll_interval_s` and IMMEDIATELY invokes `handle_ambush`
    whenever `combat`, `target_attacking_player`, or unexpected HP drop occurs.
    """
    bar = action_bar or ActionBarConfig()
    is_active = lambda: bool(getattr(runtime, 'running', True))
    rec = dict(
        ok=True,
        reason='elapsed',
        interrupted_by_combat=False,
        ambushes=[],
        state=getattr(runtime, 'latest', None),
    )
    end_t = runtime.clock() + max(0.0, float(duration_s))
    prev_hp = None
    last_state = rec['state']

    while is_active():
        try:
            st = runtime.read(allow_ui_open=allow_ui_open)
            last_state = st
            rec['state'] = st
        except (RuntimeError, ValueError) as exc:
            if not ignore_read_errors:
                rec.update(ok=False, reason='read_error', error=str(exc))
                return rec
            if runtime.clock() >= end_t:
                break
            runtime.sleep(poll_interval_s)
            continue

        if st.get('dead'):
            rec.update(ok=False, reason='player_dead', state=st)
            return rec

        if stop_if is not None and stop_if(st):
            rec.update(ok=True, reason='stop_condition', state=st)
            return rec

        if defend_on_combat and is_under_attack(st, prev_hp=prev_hp):
            runtime.phase('guarded_wait_counterattack')
            amb_kwargs = dict(
                action_bar=bar,
                escape_heading_fn=escape_heading_fn,
                escape_bounds_fn=escape_bounds_fn,
                lease_type=lease_type,
            )
            if max_level_delta is not None:
                amb_kwargs['max_level_delta'] = max_level_delta
            amb = handle_ambush(runtime, st, **amb_kwargs)
            rec['ambushes'].append(amb)
            after_st = amb.get('state') or getattr(runtime, 'latest', None) or st
            rec['state'] = after_st
            rec['interrupted_by_combat'] = True
            if after_st.get('dead'):
                rec.update(ok=False, reason='player_dead_in_ambush')
            else:
                rec.update(ok=False, reason='interrupted_by_ambush')
            return rec

        prev_hp = st.get('health')
        if runtime.clock() >= end_t:
            break
        runtime.sleep(min(poll_interval_s, max(0.01, end_t - runtime.clock())))

    if not is_active():
        rec.update(ok=False, reason='stopped', state=last_state)
    return rec


def cast_hearthstone_guarded(runtime, *, arrived_fn, max_attempts=3,
                             cast_wait_s=13.0, load_wait_s=25.0,
                             cast_start_timeout_s=3.5,
                             poll_interval_s=0.20, action_bar=None,
                             escape_heading_fn=eastvale_safe_escape_heading,
                             escape_bounds_fn=eastvale_safe_escape_bounds,
                             max_level_delta=None,
                             send_hearth_fn=None, lease_type=TimedKey):
    """Cast Hearthstone with continuous combat-guard counterattack & automatic retry (HR-005).

    Never blindly sleeps during the 10s Hearthstone cast:
      1. Before casting, clears any active combat via `handle_ambush` / `ensure_safe_finish`.
      2. Captures `send_hearth_fn(runtime)` result in `rec['send_attempts']` and
         `runtime.report['hearth_attempts']` (+ `runtime.persist(force=True)`). When
         `send_hearth_fn` returns `{'ok': False, 'reason': ...}`, skips the 38s cast+load
         sleep, failing fast on non-transient reasons (e.g. `hearthstone_not_found_in_bags`)
         or pausing 0.5s before retrying transient errors.
      3. During the cast and post-cast load window, runs `guarded_wait(..., defend_on_combat=True)`
         so any attack immediately triggers counterattack/defense instead of dying mid-cast.
         Within the first `cast_start_timeout_s` (~3.5s) after a successful send, if `casting`
         never becomes True, `cast_started` never increments, and `zone_hash` does not change
         (e.g. Hearthstone is on cooldown), fails fast with `hearth_on_cooldown_or_cast_not_started`.
      4. Once an ambush is cleared, automatically re-casts Hearthstone (up to `max_attempts`).
    """
    from .town import send_chat_command

    bar = action_bar or ActionBarConfig()
    is_active = lambda: bool(getattr(runtime, 'running', True))
    rec = dict(
        ok=False,
        reason='init',
        attempts=0,
        ambushes=[],
        send_attempts=[],
        state=getattr(runtime, 'latest', None),
    )

    def _persist_hearth_attempt(entry):
        rec['send_attempts'].append(entry)
        rt_rep = getattr(runtime, 'report', None)
        if isinstance(rt_rep, dict):
            rt_rep.setdefault('hearth_attempts', []).append(dict(entry))
            persist_fn = getattr(runtime, 'persist', None)
            if callable(persist_fn):
                try:
                    persist_fn(force=True)
                except Exception:
                    pass

    def _is_non_transient_send_failure(reason_text):
        r = str(reason_text or '').strip().lower()
        if r in (
            'hearthstone_not_found_in_bags',
            'hearthstone_bag_bar_coord_unavailable',
            'hearth_player_dead',
        ):
            return True
        return ('not_found' in r) or ('cooldown' in r)

    st = runtime.read(allow_ui_open=True)
    rec['state'] = st
    if st.get('dead'):
        rec['reason'] = 'player_dead'
        return rec
    if arrived_fn(st):
        rec.update(ok=True, reason='already_arrived', state=st)
        return rec

    last_send_fail_reason = None
    eff_cast_start_timeout_s = max(0.0, min(float(cast_start_timeout_s), float(cast_wait_s)))
    eff_max_attempts = max(1, int(max_attempts))

    for attempt in range(1, eff_max_attempts + 1):
        if not is_active():
            rec['reason'] = 'stopped'
            return rec
        st = runtime.read(allow_ui_open=True)
        rec['state'] = st
        if st.get('dead'):
            rec['reason'] = 'player_dead'
            return rec
        if arrived_fn(st):
            rec.update(ok=True, reason='arrived', state=st)
            return rec

        # Clear any pre-existing combat before casting Hearthstone.
        if is_under_attack(st):
            runtime.phase('hearth_pre_combat_defend')
            amb_kwargs = dict(
                action_bar=bar,
                escape_heading_fn=escape_heading_fn,
                escape_bounds_fn=escape_bounds_fn,
                lease_type=lease_type,
            )
            if max_level_delta is not None:
                amb_kwargs['max_level_delta'] = max_level_delta
            amb = handle_ambush(runtime, st, **amb_kwargs)
            rec['ambushes'].append(amb)
            st = amb.get('state') or getattr(runtime, 'latest', None) or st
            rec['state'] = st
            if st.get('dead'):
                rec['reason'] = 'player_dead_before_cast'
                return rec
            if st.get('combat'):
                fin = ensure_safe_finish(
                    runtime,
                    after='none',
                    action_bar=bar,
                    escape_heading_fn=escape_heading_fn,
                    escape_bounds_fn=escape_bounds_fn,
                    lease_type=lease_type,
                )
                st = fin.get('final') or getattr(runtime, 'latest', None) or st
                rec['state'] = st
                if st.get('dead'):
                    rec['reason'] = 'player_dead_before_cast'
                    return rec

        rec['attempts'] = attempt
        runtime.phase('hearth_cast_guarded')
        pre_cast_started = st.get('cast_started')
        pre_zone_hash = st.get('zone_hash')

        try:
            if send_hearth_fn is not None:
                send_res = send_hearth_fn(runtime)
            else:
                send_res = send_chat_command(runtime, '/use Hearthstone', chunk_size=64, wait_after_s=0.35)
        except Exception as exc:
            send_res = {
                'ok': False,
                'reason': f'hearth_send_exception:{type(exc).__name__}',
                'error': str(exc),
            }

        send_ok = not (isinstance(send_res, dict) and send_res.get('ok') is False)
        send_reason = (
            str(send_res.get('reason') or ('sent' if send_ok else 'hearth_send_failed'))
            if isinstance(send_res, dict)
            else 'sent'
        )
        attempt_entry = dict(
            attempt=attempt,
            ok=bool(send_ok),
            reason=send_reason,
            at=round(float(runtime.clock()), 3),
        )
        if isinstance(send_res, dict):
            for k in ('bag', 'slot', 'button', 'error'):
                if k in send_res and send_res[k] is not None:
                    attempt_entry[k] = send_res[k]
        _persist_hearth_attempt(attempt_entry)

        if not send_ok:
            last_send_fail_reason = send_reason
            if _is_non_transient_send_failure(send_reason):
                rec['reason'] = send_reason
                return rec
            if attempt < eff_max_attempts and is_active():
                runtime.sleep(0.5)
                continue
            rec['reason'] = send_reason
            return rec

        # Guarded 10s Hearthstone channel + immediate loading screen transition.
        # Within the first ~3.5s, confirm the cast actually started (casting=True,
        # cast_started incremented, or zone_hash changed); otherwise fail fast
        # (e.g. Hearthstone on cooldown) instead of sleeping 38s x 3.
        cast_phase_start = float(runtime.clock())
        cast_confirmed = [False]
        cast_start_failed = [False]

        def _cast_stop_if(cur_st):
            if not isinstance(cur_st, dict):
                return False
            if arrived_fn(cur_st):
                cast_confirmed[0] = True
                return True
            if cur_st.get('casting'):
                cast_confirmed[0] = True
                return False
            if (
                pre_cast_started is not None
                and cur_st.get('cast_started') is not None
                and int(cur_st['cast_started']) > int(pre_cast_started)
            ):
                cast_confirmed[0] = True
                return False
            if (
                pre_zone_hash is not None
                and cur_st.get('zone_hash') is not None
                and cur_st.get('zone_hash') != pre_zone_hash
            ):
                cast_confirmed[0] = True
                return False
            if (
                not cast_confirmed[0]
                and eff_cast_start_timeout_s > 0.0
                and (float(runtime.clock()) - cast_phase_start) >= eff_cast_start_timeout_s
            ):
                cast_start_failed[0] = True
                return True
            return False

        w_cast = guarded_wait(
            runtime,
            cast_wait_s,
            stop_if=_cast_stop_if,
            poll_interval_s=poll_interval_s,
            defend_on_combat=True,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            max_level_delta=max_level_delta,
            allow_ui_open=True,
            ignore_read_errors=True,
            lease_type=lease_type,
        )
        rec['ambushes'].extend(w_cast.get('ambushes') or [])
        if w_cast.get('state') is not None:
            rec['state'] = w_cast['state']
        if rec['state'] and arrived_fn(rec['state']):
            rec.update(ok=True, reason='arrived')
            return rec
        if cast_start_failed[0]:
            cd_reason = 'hearth_on_cooldown_or_cast_not_started'
            _persist_hearth_attempt(dict(
                attempt=attempt,
                ok=False,
                reason=cd_reason,
                phase='cast_start_check',
                elapsed_s=round(float(runtime.clock()) - cast_phase_start, 3),
                at=round(float(runtime.clock()), 3),
            ))
            rec['reason'] = cd_reason
            return rec
        if w_cast.get('reason') == 'stop_condition':
            rec.update(ok=True, reason='arrived')
            return rec
        if w_cast.get('reason') in ('player_dead', 'player_dead_in_ambush'):
            rec['reason'] = w_cast['reason']
            return rec
        if w_cast.get('interrupted_by_combat'):
            # Threat handled by handle_ambush; loop around and re-cast Hearthstone cleanly!
            continue

        # Post-cast loading screen wait (still combat-guarded once world frames resume).
        w_load = guarded_wait(
            runtime,
            load_wait_s,
            stop_if=arrived_fn,
            poll_interval_s=0.35,
            defend_on_combat=True,
            action_bar=bar,
            escape_heading_fn=escape_heading_fn,
            escape_bounds_fn=escape_bounds_fn,
            max_level_delta=max_level_delta,
            allow_ui_open=True,
            ignore_read_errors=True,
            lease_type=lease_type,
        )
        rec['ambushes'].extend(w_load.get('ambushes') or [])
        if w_load.get('state') is not None:
            rec['state'] = w_load['state']
        if rec['state'] and arrived_fn(rec['state']):
            rec.update(ok=True, reason='arrived')
            return rec
        if w_load.get('reason') in ('player_dead', 'player_dead_in_ambush'):
            rec['reason'] = w_load['reason']
            return rec

    rec['reason'] = last_send_fail_reason or 'hearth_not_arrived'
    return rec
