"""Comprehensive offline unit & regression tests for the `wowclient` API package.

Includes deterministic replays of real live incidents:
  - 2026-12-01: Out-of-bounds internal cursor `(8192, -5596)` during `Resurrect now?` accept.
  - 2026-11-27 / 11-28: `UNIT_SPELLCAST_FAILED` arriving before `UI_ERROR_MESSAGE` (`error_5`).
  - 2026-11-29: Half-HP post-resurrection ambush defense using hotkey Frost Nova (`4`).
  - 2026-11-28: Non-Esc UI menu logout (`MainMenuMicroButton` -> `GameMenuButtonLogout`).
"""
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from client_ambush_response import AmbushResponse
from client_frame_guard import FrameGuard
from client_live_state import name_hash

import wowclient
from wowclient import (
    ActionBarConfig,
    ClientRuntime,
    EASTVALE_GRASS_TO_WEST_EXIT,
    EASTVALE_GY_TO_GRASS_WAYPOINTS,
    NovaTracker,
    OPPOSITE_THEN_SIDES,
    OwnerIO,
    PatrolConfig,
    TargetPolicy,
    TelemetryReader,
    accept_corpse_popup_servo,
    aim_and_click,
    aim_ui_point,
    cast_instant_hotkey,
    cast_spell_guarded,
    classify_world_state,
    engage_single_target,
    heading_to,
    is_cursor_in_bounds,
    is_eligible_target,
    logout_via_menu,
    loot_corpse_by_guid,
    recover_corpse_and_revive,
    reset_cursor_to_viewport,
    retreat_with_nova,
    run_patrol,
    screen_to_raw_ui,
    trim_waypoints_from_position,
    walk_to_waypoint,
)
from wowclient.constants import (
    EVENT_CAST_FAILED,
    EVENT_CAST_START,
    EVENT_CAST_SUCCEEDED,
    EVENT_UI_ERROR,
    HASH_EMPTY,
    HASH_GRAY_FOREST_WOLF,
    HASH_STATIC_POPUP_BUTTON1,
    HASH_WILD_TURKEY,
    HASH_ZONE_ELWYNN_FOREST,
    PLAYER_GUID_PROBEHUMAN,
    REASON_FACING,
    SPELL_FIREBALL,
    SPELL_FROST_NOVA,
    VK_1,
    VK_4,
    VK_7,
    VK_ESCAPE,
    VK_F1,
    VK_F2,
    VK_F3,
    VK_F4,
    VK_F5,
    VK_F6,
    VK_TAB,
    VK_W,
    ZERO_GUID,
)
from wowclient.targeting import tab_or_macro_select


class InstantLease:
    """Deterministic TimedKey drop-in for fast, zero-wall-sleep offline tests."""

    def __init__(self, send, seconds, press=True):
        self.send = send
        self.seconds = seconds
        self.press = press
        self._polls = 0
        self.expired = self

    def is_set(self):
        return self._polls >= 2

    def wait(self, _timeout=0.0):
        self._polls += 1
        return self._polls >= 2

    def __enter__(self):
        if self.press:
            self.send(True)
        return self

    def __exit__(self, *_exc):
        self.send(False)


def make_state(seq=1, **overrides):
    base = dict(
        protocol=19,
        sequence=seq,
        game_ms=seq * 100,
        player_guid=PLAYER_GUID_PROBEHUMAN,
        health=217,
        max_health=217,
        power=495,
        combat=False,
        dead=False,
        speed=0.0,
        casting=False,
        chat_open=False,
        game_menu=False,
        loot_shown=False,
        pos_x=0.723,
        pos_y=0.684,
        facing=1.0,
        corpse_x=0.0,
        corpse_y=0.0,
        corpse_exists=False,
        zone_hash=HASH_ZONE_ELWYNN_FOREST,
        subzone_hash=HASH_EMPTY,
        map_id=0,
        level=12,
        xp=6569,
        xp_max=9800,
        money=98319,
        bag_items=29,
        spell_learned=True,
        known_spells=[116, 120, 122, 133, 168],
        target_guid=ZERO_GUID,
        target_exists=False,
        target_attackable=False,
        target_dead=False,
        target_class=0,
        target_level=0,
        target_health=0,
        target_max_health=0,
        target_name_hash=HASH_EMPTY,
        spell_range=2,
        event_serial=0,
        cast_started=0,
        cast_succeeded=0,
        cast_failed=0,
        ui_errors=0,
        last_error_reason=0,
        events=[],
        ui_cursor_x=680,
        ui_cursor_y=400,
        ui_width=1500,
        ui_height=843,
        mouse_focus_hash=HASH_EMPTY,
        mouseover_guid=ZERO_GUID,
        mouseover_exists=False,
        mouseover_dead=False,
        cursor_name_hash=HASH_EMPTY,
        attacker_guid=ZERO_GUID,
        attacker_at=0,
        attacker_serial=0,
        target_attacking_player=False,
        corpse_popup_state=0,
        corpse_popup_x=0,
        corpse_popup_y=0,
        corpse_popup_focused=False,
    )
    base.update(overrides)
    return base


class FakeCursorWorld:
    """Simulates WoW 3.3.5a internal cursor physics including out-of-bounds recovery & non-unit gain."""

    def __init__(self, *, start_xy=(8192, -5596), target_xy=(683, 603),
                 gain=(2.5, -4.0), hit_radius=12.0, focus_field='corpse_popup_focused',
                 focus_hash=None):
        self.x, self.y = float(start_xy[0]), float(start_xy[1])
        self.tx, self.ty = float(target_xy[0]), float(target_xy[1])
        self.gx, self.gy = gain
        self.hit_radius = hit_radius
        self.focus_field = focus_field
        self.focus_hash = focus_hash
        self.seq = 100
        self.now = 0.0
        self.moves = []
        self.clicks = 0

    def move_rel(self, dx, dy):
        self.moves.append((dx, dy))
        if abs(dx) >= 1000 or abs(dy) >= 1000:
            # Simulates verified 11-07 corner reset to (0, 768).
            self.x = max(0.0, min(1365.0, self.x + dx * 6.0))
            self.y = max(0.0, min(768.0, self.y - dy * 6.0))
        else:
            self.x = max(0.0, min(1365.0, self.x + dx * self.gx))
            self.y = max(0.0, min(768.0, self.y + dy * self.gy))

    def read(self, extra=None):
        self.seq += 1
        self.now += 0.1
        hit = abs(self.x - self.tx) <= self.hit_radius and abs(self.y - self.ty) <= self.hit_radius
        st = make_state(
            seq=self.seq,
            ui_cursor_x=int(round(self.x)),
            ui_cursor_y=int(round(self.y)),
            corpse_popup_state=2,
            corpse_popup_x=int(round(self.tx)),
            corpse_popup_y=int(round(self.ty)),
            corpse_popup_focused=bool(hit) if self.focus_field == 'corpse_popup_focused' else False,
            mouse_focus_hash=(self.focus_hash if (hit and self.focus_hash) else HASH_EMPTY),
        )
        if extra:
            st.update(extra)
        return st

    def click(self):
        self.clicks += 1


class TelemetryAndOwnerTests(unittest.TestCase):
    def test_classify_world_state_separates_ghost_from_unreleased_body(self):
        self.assertEqual(classify_world_state(None), 'no_telemetry')
        self.assertEqual(
            classify_world_state(make_state(dead=True, health=1, corpse_exists=True)),
            'ghost_with_corpse',
        )
        self.assertEqual(
            classify_world_state(make_state(dead=True, health=0, corpse_exists=False)),
            'dead_unreleased',
        )
        self.assertEqual(classify_world_state(make_state(combat=True)), 'alive_in_combat')
        self.assertEqual(classify_world_state(make_state(speed=7.0)), 'alive_moving')
        self.assertEqual(classify_world_state(make_state()), 'alive_idle')

    def test_owner_io_isolates_permission_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            def failing_replace(_src, _dst):
                raise PermissionError('file locked by watcher')

            io = OwnerIO(tmp, replace=failing_replace)
            self.assertFalse(io.write('report.json', {'ok': True}))
            self.assertEqual(len(io.errors), 1)
            self.assertIn('PermissionError', io.errors[0]['error'])

    def test_telemetry_reader_gates_display_identity_and_advancing_frames(self):
        now = [0.0]
        seq = [10]
        ready = [True]
        guid = [PLAYER_GUID_PROBEHUMAN]
        failures = []
        img = Image.new('RGB', (16, 16), (20, 30, 40))

        def decode_fake(_im):
            return make_state(seq=seq[0], player_guid=guid[0])

        reader = TelemetryReader(
            capture=lambda: img,
            display_check=lambda: dict(ready=ready[0]),
            decode_fn=decode_fake,
            frame_guard=FrameGuard(),
            clock=lambda: now[0],
            on_failure=lambda n, meta, *_a: failures.append((n, meta['error'])),
        )
        # First frame seeds FrameGuard recovery -> raises waiting until second advancing frame.
        with self.assertRaisesRegex(RuntimeError, 'waiting for advancing game frames'):
            reader.read()
        seq[0] += 1
        now[0] += 0.1
        st = reader.read()
        self.assertEqual(st['sequence'], 11)
        self.assertTrue(reader.is_fresh())

        # Occluded display interrupts freshness and triggers failure callback.
        ready[0] = False
        with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
            reader.read()
        self.assertFalse(reader.is_fresh())
        self.assertEqual(len(failures), 1)

        # Wrong character identity is rejected.
        ready[0] = True
        guid[0] = '0x0000000000000099'
        with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
            reader.read()

    def test_runtime_releases_keys_and_tracks_attackers(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [10.0]
            seq = [1]
            keys = []
            img = Image.new('RGB', (16, 16), (10, 20, 30))

            class FakeBackend:
                def send_key(self, vk, down):
                    keys.append((vk, down))

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.1
                return make_state(
                    seq=seq[0],
                    combat=True,
                    attacker_guid='0xWOLF_A',
                    attacker_serial=1,
                    attacker_at=seq[0] * 100,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='test_run',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda s: None,
            ) as rt:
                # Prime 2 frames for FrameGuard
                with self.assertRaises(RuntimeError):
                    rt.read()
                st = rt.read()
                self.assertEqual(st['attacker_guid'], '0xWOLF_A')
                self.assertFalse(rt.multiple_attackers(st, '0xWOLF_A'))
                self.assertTrue(rt.multiple_attackers(st, '0xWOLF_B'))
                rt.send_key(VK_W, True)
            # Closing runtime must release all movement keys.
            self.assertIn((VK_W, False), keys)


class CursorServoTests(unittest.TestCase):
    def test_screen_to_raw_ui_matches_v19_corpse_popup_probe(self):
        rx, ry = screen_to_raw_ui(960, 232, 1920, 1080)
        self.assertAlmostEqual(rx, 682.67, places=1)
        self.assertAlmostEqual(ry, 603.02, places=1)

    def test_replay_1201_oob_cursor_8192_minus5596_recovers_and_clicks_once(self):
        world = FakeCursorWorld(
            start_xy=(8192, -5596),
            target_xy=(683, 603),
            gain=(2.4, -3.8),
            hit_radius=12.0,
        )
        self.assertFalse(is_cursor_in_bounds(make_state(ui_cursor_x=8192, ui_cursor_y=-5596)))
        res = aim_and_click(
            (683, 603),
            read=world.read,
            move_rel=world.move_rel,
            click=world.click,
            active=lambda: True,
            focus_check=lambda s: bool(s['corpse_popup_focused']),
            clock=lambda: world.now,
            sleep=lambda s: None,
        )
        self.assertTrue(res.ok, res.reason)
        self.assertTrue(res.clicked)
        self.assertEqual(world.clicks, 1)
        self.assertTrue(is_cursor_in_bounds(res.state))
        self.assertTrue(res.state['corpse_popup_focused'])

    def test_replay_1118_high_gain_accelerated_virtual_display(self):
        """Replay 11-18 live virtual-display gain (x~11.7, y~-53.1) from (8192, -17060) without bottom clamp."""
        pos = [8192.0, -17060.0]
        tx, ty = 683.0, 603.0
        seq = [200]
        now = [0.0]
        overshoots = []

        def move_rel(dx, dy):
            # Realistic 11-07/11-18 behavior: negative clamps cleanly at (0, 768);
            # positive relative moves scale strongly (Windows acceleration) and can fly OOB.
            if dx <= -1000:
                pos[0] = 0.0
            else:
                gx = 11.69 if abs(dx) >= 4 else 5.0
                pos[0] = max(0.0, pos[0] + dx * gx)
            if dy <= -1000:
                pos[1] = 768.0
            else:
                gy = -53.13 if abs(dy) >= 4 else -14.0
                pos[1] = min(768.0, pos[1] + dy * gy)
            if pos[0] > 1369 or pos[1] < -2:
                overshoots.append(tuple(pos))

        def read():
            seq[0] += 1
            now[0] += 0.1
            hit = abs(pos[0] - tx) <= 50.0 and abs(pos[1] - ty) <= 16.0
            return make_state(
                seq=seq[0],
                ui_cursor_x=int(round(pos[0])),
                ui_cursor_y=int(round(pos[1])),
                corpse_popup_state=2,
                corpse_popup_x=683,
                corpse_popup_y=603,
                corpse_popup_focused=hit,
                mouse_focus_hash=HASH_STATIC_POPUP_BUTTON1 if hit else HASH_EMPTY,
            )

        clicked = [0]
        res = aim_and_click(
            (683, 603),
            read=read,
            move_rel=move_rel,
            click=lambda: clicked.__setitem__(0, clicked[0] + 1),
            active=lambda: True,
            focus_check=lambda s: bool(s['corpse_popup_focused']),
            clock=lambda: now[0],
            sleep=lambda s: None,
        )
        self.assertTrue(res.ok, f'failed: {res.reason}, trace={res.trace}')
        self.assertTrue(res.clicked)
        self.assertEqual(clicked[0], 1)
        self.assertEqual(overshoots, [], f'probe should stay inside viewport, got {overshoots}')

    def test_cursor_occluding_telemetry_strip_nudges_off_and_recovers(self):
        """Replay 12-01 logout gauntlet covering 7px telemetry strip at y~265."""
        world = FakeCursorWorld(start_xy=(700, 200), target_xy=(683, 360), gain=(1.5, -1.5), hit_radius=12.0)
        nudges = []
        strip_hit = [False]

        def read_with_strip():
            # Simulate gauntlet covering the 7px telemetry strip around y=260..275 once.
            if not strip_hit[0] and 250 <= world.y <= 285:
                strip_hit[0] = True
                raise RuntimeError('capture interrupted')
            return world.read()

        def strip_nudge(dx, dy):
            nudges.append((dx, dy))
            world.move_rel(dx, dy)

        res = aim_and_click(
            (683, 360),
            read=read_with_strip,
            move_rel=world.move_rel,
            click=world.click,
            active=lambda: True,
            focus_check=lambda s: bool(s['corpse_popup_focused']),
            strip_nudge=strip_nudge,
            clock=lambda: world.now,
            sleep=lambda s: None,
        )
        self.assertTrue(res.ok, res.reason)
        self.assertTrue(res.clicked)
        self.assertEqual(world.clicks, 1)

    def test_drag_ui_to_ui_hops_over_telemetry_strip_without_landing_on_it(self):
        from wowclient.cursor import drag_ui_to_ui

        world = FakeCursorWorld(start_xy=(47, 485), target_xy=(470, 26), gain=(2.0, -2.0), hit_radius=14.0)
        strip_landings = []
        buttons = []

        def move_rel(dx, dy):
            world.move_rel(dx, dy)
            if 240 <= world.y <= 315:
                strip_landings.append(world.y)

        def mouse_btn(btn, down):
            buttons.append((btn, down, round(world.x), round(world.y)))

        def read_drag():
            st = world.read()
            at_start = abs(world.x - 47) <= 14 and abs(world.y - 485) <= 14
            at_end = abs(world.x - 470) <= 14 and abs(world.y - 26) <= 14
            st['mouse_focus_hash'] = 60692 if at_start else (54230 if at_end else HASH_EMPTY)
            return st

        res = drag_ui_to_ui(
            (47, 485),
            (470, 26),
            read=read_drag,
            move_rel=move_rel,
            mouse_button=mouse_btn,
            active=lambda: True,
            start_focus_check=lambda s: s['mouse_focus_hash'] == 60692,
            end_focus_check=lambda s: s['mouse_focus_hash'] == 54230,
            clock=lambda: world.now,
            sleep=lambda s: None,
        )
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(strip_landings, [], f'cursor should hop over strip band, landed at {strip_landings}')
        self.assertEqual(buttons[0][0:2], ('left', True))
        self.assertEqual(buttons[-1][0:2], ('left', False))

    def test_inspect_only_never_clicks(self):
        world = FakeCursorWorld(start_xy=(100, 100), target_xy=(683, 603), gain=(1.5, -1.5))
        res = aim_and_click(
            (683, 603),
            read=world.read,
            move_rel=world.move_rel,
            click=world.click,
            active=lambda: True,
            focus_check=lambda s: bool(s['corpse_popup_focused']),
            inspect=True,
            clock=lambda: world.now,
            sleep=lambda s: None,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, 'ready_inspect_only')
        self.assertFalse(res.clicked)
        self.assertEqual(world.clicks, 0)

    def test_unresponsive_cursor_fails_safely_without_clicking(self):
        seq = [1]
        now = [0.0]
        clicks = []

        def read_stuck():
            seq[0] += 1
            now[0] += 0.1
            return make_state(seq=seq[0], ui_cursor_x=100, ui_cursor_y=100, corpse_popup_focused=False)

        res = aim_and_click(
            (683, 603),
            read=read_stuck,
            move_rel=lambda _dx, _dy: None,
            click=lambda: clicks.append(1),
            active=lambda: True,
            focus_check=lambda s: bool(s['corpse_popup_focused']),
            clock=lambda: now[0],
            sleep=lambda s: None,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, 'cursor_unresponsive')
        self.assertEqual(clicks, [])


class NavigationTests(unittest.TestCase):
    def test_ironforge_street_leg_rejects_shortcut_over_grate(self):
        from wowclient.constants import HASH_ZONE_IRONFORGE
        from wowclient.navigation import ironforge_street_leg_avoids_nw_grate

        state = make_state(map_id=0, zone_hash=HASH_ZONE_IRONFORGE, pos_x=.21, pos_y=.40)
        self.assertFalse(ironforge_street_leg_avoids_nw_grate(state, (.26, .40)))
        self.assertFalse(ironforge_street_leg_avoids_nw_grate(state, (.225, .40)))
        self.assertTrue(ironforge_street_leg_avoids_nw_grate(state, (.21, .34)))
        self.assertTrue(ironforge_street_leg_avoids_nw_grate(
            dict(state, pos_x=.24816, pos_y=.34205), (.26, .34)))
        self.assertFalse(ironforge_street_leg_avoids_nw_grate(
            dict(state, zone_hash=0), (.21, .34)))
        self.assertFalse(ironforge_street_leg_avoids_nw_grate(state, (.26,)))

    def test_heading_and_trim_waypoints(self):
        # Walking directly East (+x) has WoW facing ~3*pi/2 (4.712 rad).
        self.assertAlmostEqual(heading_to((0.5, 0.5), (0.6, 0.5)), 1.5 * math.pi, places=4)
        # Walking directly North (-y) has WoW facing 0.
        self.assertAlmostEqual(heading_to((0.5, 0.5), (0.5, 0.4)), 0.0, places=4)
        # Resuming past waypoint 2 trims prefix cleanly.
        trimmed = trim_waypoints_from_position(EASTVALE_GY_TO_GRASS_WAYPOINTS, (0.695, 0.702))
        self.assertEqual(trimmed[0], (0.710, 0.698))

    def test_walk_stops_immediately_when_corpse_popup_appears(self):
        seq = [1]
        now = [0.0]
        keys = []

        def read():
            seq[0] += 1
            now[0] += 0.1
            return make_state(
                seq=seq[0],
                dead=True,
                health=1,
                corpse_exists=True,
                corpse_popup_state=2 if seq[0] >= 3 else 0,
                pos_x=0.7234,
                pos_y=0.6897,
                facing=heading_to((0.7234, 0.6897), (0.7239, 0.6886)),
            )

        res = walk_to_waypoint(
            (0.7239, 0.6886),
            read(),
            read=read,
            send=lambda vk, down: keys.append((vk, down)),
            allowed=lambda s: s['dead'],
            stop_if=lambda s: s['corpse_popup_state'] in (1, 2),
            ghost=True,
            clock=lambda: now[0],
            sleep=lambda s: None,
            lease_type=InstantLease,
        )
        self.assertTrue(res.reached)
        self.assertEqual(res.reason, 'stop_condition')


class CombatTests(unittest.TestCase):
    def test_replay_1127_1128_spell_failed_waits_for_trailing_error_5(self):
        """Regression test: UNIT_SPELLCAST_FAILED arriving 1 tick before UI_ERROR_MESSAGE."""
        now = [0.0]
        before = make_state(
            seq=10,
            target_guid='0xWOLF1',
            target_exists=True,
            target_attackable=True,
            target_level=7,
            target_class=1,
            target_health=137,
            target_max_health=137,
            spell_range=1,
            event_serial=10,
            ui_errors=4,
            last_error_reason=0,
        )
        # Frame 1 after keypress: only UNIT_SPELLCAST_FAILED arrived (reason=0)
        f_failed = dict(
            before,
            sequence=11,
            game_ms=1100,
            event_serial=11,
            cast_failed=1,
            events=[dict(serial=11, kind=EVENT_CAST_FAILED, spell=SPELL_FIREBALL, at=1100, reason=0)],
        )
        # Frame 2 (100ms later): UI_ERROR_MESSAGE arrives with reason=5 (facing!)
        f_error5 = dict(
            f_failed,
            sequence=12,
            game_ms=1200,
            event_serial=12,
            ui_errors=5,
            last_error_reason=REASON_FACING,
            events=[
                dict(serial=11, kind=EVENT_CAST_FAILED, spell=SPELL_FIREBALL, at=1100, reason=0),
                dict(serial=12, kind=EVENT_UI_ERROR, spell=0, at=1200, reason=REASON_FACING),
            ],
        )
        frames = iter([before, f_failed, f_error5])
        last = [before]

        def read():
            last[0] = next(frames, last[0])
            return last[0]

        def sleep(dt):
            now[0] += dt

        keys = []
        result, _ = cast_spell_guarded(
            VK_1,
            SPELL_FIREBALL,
            '0xWOLF1',
            read=read,
            send=lambda vk, down: keys.append((vk, down)),
            can_cast=lambda _s: True,
            error_grace_s=0.22,
            clock=lambda: now[0],
            sleep=sleep,
            lease_type=InstantLease,
        )
        self.assertEqual(result, 'error_5')
        self.assertEqual(keys, [(VK_1, True), (VK_1, False)])

    def test_genuine_spell_failed_without_ui_error_still_returns_after_grace(self):
        now = [0.0]
        before = make_state(
            seq=10,
            target_guid='0xWOLF1',
            target_exists=True,
            target_attackable=True,
            spell_range=1,
            event_serial=10,
        )
        f_failed = dict(
            before,
            sequence=11,
            game_ms=1100,
            event_serial=11,
            cast_failed=1,
            events=[dict(serial=11, kind=EVENT_CAST_FAILED, spell=SPELL_FIREBALL, at=1100, reason=0)],
        )
        frames = iter([before, f_failed])
        last = [before]

        def read():
            last[0] = next(frames, last[0])
            return last[0]

        def sleep(dt):
            now[0] += dt

        result, _ = cast_spell_guarded(
            VK_1,
            SPELL_FIREBALL,
            '0xWOLF1',
            read=read,
            send=lambda _vk, _down: None,
            can_cast=lambda _s: True,
            error_grace_s=0.15,
            clock=lambda: now[0],
            sleep=sleep,
            lease_type=InstantLease,
        )
        self.assertEqual(result, 'spell_failed')

    def test_hotkey_frost_nova_never_uses_chat_and_respects_cooldown(self):
        now = [100.0]
        keys = []
        before = make_state(seq=1, combat=True, power=200, event_serial=5)
        after = make_state(
            seq=2,
            combat=True,
            power=145,
            event_serial=6,
            events=[dict(serial=6, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=200, reason=0)],
        )
        seq_iter = iter([before, after])
        tracker = NovaTracker(cooldown_s=25.0)
        # Explicit unbound ActionBarConfig(frost_nova_key=None) must NOT press any key.
        unbound = wowclient.try_hotkey_nova(
            before,
            read=lambda: before,
            send=lambda vk, down: keys.append((vk, down)),
            allowed=lambda _s: True,
            tracker=tracker,
            action_bar=ActionBarConfig(frost_nova_key=None),
            clock=lambda: now[0],
            sleep=lambda _s: None,
            lease_type=InstantLease,
        )
        self.assertFalse(unbound['submitted'])
        self.assertEqual(unbound['reason'], 'hotkey_unbound')
        self.assertEqual(keys, [])

        bound_bar = ActionBarConfig(frost_nova_key=VK_7)
        res = wowclient.try_hotkey_nova(
            before,
            read=lambda: next(seq_iter, after),
            send=lambda vk, down: keys.append((vk, down)),
            allowed=lambda _s: True,
            tracker=tracker,
            action_bar=bound_bar,
            clock=lambda: now[0],
            sleep=lambda _s: None,
            lease_type=InstantLease,
        )
        self.assertTrue(res['succeeded'])
        self.assertEqual(keys, [(VK_7, True), (VK_7, False)])
        # Second call inside 25s cooldown must not press any key.
        now[0] += 5.0
        res2 = wowclient.try_hotkey_nova(
            after,
            read=lambda: after,
            send=lambda vk, down: keys.append((vk, down)),
            allowed=lambda _s: True,
            tracker=tracker,
            action_bar=bound_bar,
            clock=lambda: now[0],
            sleep=lambda _s: None,
            lease_type=InstantLease,
        )
        self.assertFalse(res2['submitted'])
        self.assertEqual(res2['reason'], 'not_ready')

    def test_retreat_with_nova_fires_hotkey_4_then_turns_and_certifies_disengage(self):
        now = [0.0]
        seq = [10]
        keys = []
        facing = [0.0]
        combat = [True]
        nova_cast = [False]
        ev_serial = [10]

        def send(vk, down):
            keys.append((vk, down))
            if vk == VK_7 and down:
                nova_cast[0] = True
                ev_serial[0] += 1
            if vk in (0x25, 0x27) and not down:
                facing[0] = math.pi
            if vk == VK_W and down:
                combat[0] = False

        def read():
            seq[0] += 1
            now[0] += 0.8
            evs = [dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=seq[0] * 100, reason=0)] if nova_cast[0] else []
            return make_state(
                seq=seq[0],
                combat=combat[0],
                facing=facing[0],
                speed=0.0,
                event_serial=ev_serial[0],
                events=evs,
            )

        rec = retreat_with_nova(
            read(),
            read=read,
            send=send,
            running=lambda: True,
            allow_nova=True,
            nova_require_close=False,
            action_bar=ActionBarConfig(frost_nova_key=VK_7),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertTrue(rec['nova']['succeeded'])
        self.assertTrue(rec['combat_exit_passed'])
        # Frost Nova (VK_7) fired before W escape!
        vk_order = [vk for vk, down in keys if down]
        self.assertEqual(vk_order[0], VK_7)
        self.assertIn(VK_W, vk_order)

    def test_mixed_fireball_and_fire_blast_handles_20yd_range_and_finishes(self):
        from wowclient.constants import REASON_RANGE, VK_8

        now = [0.0]
        seq = [1]
        ev_serial = [10]
        cast_succ = [0]
        target_hp = [137]
        xp = [6751]
        combat = [True]
        events = []
        keys = []
        fireballs_cast = [0]

        def send(vk, down):
            if not down:
                return
            keys.append(vk)
            ev_serial[0] += 1
            if vk == VK_F6:
                fireballs_cast[0] += 1
                now[0] += 2.5
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=seq[0] * 100, reason=0))
                target_hp[0] = max(20, target_hp[0] - 40)
            elif vk == VK_8:
                if fireballs_cast[0] < 2:
                    # Still >20 yards away after first Fireball -> out of range, do NOT burn 8.5s CD
                    events.append(dict(serial=ev_serial[0], kind=EVENT_UI_ERROR, spell=0, at=seq[0] * 100, reason=REASON_RANGE))
                else:
                    # Closed to <=20 yards after second Fireball -> instant Fire Blast kills mob!
                    cast_succ[0] += 1
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=0, at=seq[0] * 100, reason=0))
                    target_hp[0] = 0
                    combat[0] = False
                    xp[0] += 60

        def read():
            seq[0] += 1
            now[0] += 0.35
            dead_t = target_hp[0] <= 0
            return make_state(
                seq=seq[0],
                combat=combat[0],
                target_guid='0xWOLF_MIX',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_health=target_hp[0],
                target_max_health=137,
                target_attacking_player=combat[0],
                spell_range=1,
                power=400,
                xp=xp[0],
                cast_succeeded=cast_succ[0],
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        res = engage_single_target(
            read(),
            '0xWOLF_MIX',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=ActionBarConfig(
                fire_blast_key=VK_8,
                fire_blast_after_fireballs=1,
                fire_blast_weave_enabled=True,
                fire_blast_weave_require_close=False,
            ),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.xp_gain, 60)
        self.assertIn(VK_F6, keys)
        self.assertIn(VK_8, keys)
        fb_records = [c for c in res.casts if c.get('spell') == 'fire_blast']
        self.assertTrue(any(c['result'] == 'out_of_range' for c in fb_records))
        self.assertTrue(any(c['result'] == 'succeeded' for c in fb_records))

    def test_fire_blast_ignores_inflight_fireball_133_hit_and_out_of_range(self):
        from wowclient.combat import try_hotkey_fire_blast
        from wowclient.constants import REASON_RANGE, SPELL_FIRE_BLAST, VK_8

        now = [0.0]
        before = make_state(
            seq=10,
            combat=True,
            target_guid='0xMOB_13',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_health=273,
            target_max_health=273,
            spell_range=1,
            power=400,
            cast_succeeded=1,
            event_serial=10,
            event_kind=EVENT_CAST_START,
            event_spell=SPELL_FIREBALL,
            events=[dict(serial=10, kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=100, reason=0)],
        )
        # Poll 1: in-flight Fireball (133) lands and emits trailing 133 cast_succeeded + HP drop.
        # Poll 2: Fire Blast (8) actually returns REASON_RANGE (>20yd).
        frames = [
            make_state(
                seq=11,
                combat=True,
                target_guid='0xMOB_13',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_health=205,
                target_max_health=273,
                spell_range=1,
                power=400,
                cast_succeeded=2,
                event_serial=11,
                event_kind=EVENT_CAST_SUCCEEDED,
                event_spell=SPELL_FIREBALL,
                events=[
                    dict(serial=10, kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=100, reason=0),
                    dict(serial=11, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=110, reason=0),
                ],
            ),
            make_state(
                seq=12,
                combat=True,
                target_guid='0xMOB_13',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_health=205,
                target_max_health=273,
                spell_range=1,
                power=400,
                cast_succeeded=2,
                event_serial=12,
                event_kind=EVENT_UI_ERROR,
                event_spell=0,
                events=[
                    dict(serial=11, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=110, reason=0),
                    dict(serial=12, kind=EVENT_UI_ERROR, spell=0, at=120, reason=REASON_RANGE),
                ],
            ),
        ]
        idx = [0]

        def read():
            st = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return st

        res, after = try_hotkey_fire_blast(
            before,
            '0xMOB_13',
            read=read,
            send=lambda _vk, _down: None,
            can_cast=lambda _s: True,
            action_bar=ActionBarConfig(fire_blast_key=VK_8, fire_blast_spell=SPELL_FIRE_BLAST),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res, 'out_of_range')
        self.assertEqual(after['event_serial'], 12)

    def test_fire_blast_ignores_inflight_fireball_133_drop_and_confirms_2136(self):
        from wowclient.combat import try_hotkey_fire_blast
        from wowclient.constants import SPELL_FIRE_BLAST, VK_8

        now = [0.0]
        before = make_state(
            seq=20,
            combat=True,
            target_guid='0xMOB_13',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_health=273,
            target_max_health=273,
            spell_range=1,
            power=400,
            cast_succeeded=1,
            event_serial=20,
            event_kind=EVENT_CAST_SUCCEEDED,
            event_spell=SPELL_FIREBALL,
            events=[dict(serial=20, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=200, reason=0)],
        )
        # Poll 1: in-flight Fireball (133) drops target HP while Fire Blast (2136) has not arrived yet.
        # Poll 2: real Fire Blast event (spell=2136) arrives and confirms success.
        frames = [
            make_state(
                seq=21,
                combat=True,
                target_guid='0xMOB_13',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_health=201,
                target_max_health=273,
                spell_range=1,
                power=400,
                cast_succeeded=1,
                event_serial=20,
                event_kind=EVENT_CAST_SUCCEEDED,
                event_spell=SPELL_FIREBALL,
                events=[dict(serial=20, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=200, reason=0)],
            ),
            make_state(
                seq=22,
                combat=True,
                target_guid='0xMOB_13',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_health=135,
                target_max_health=273,
                spell_range=1,
                power=354,
                cast_succeeded=2,
                event_serial=21,
                event_kind=EVENT_CAST_SUCCEEDED,
                event_spell=SPELL_FIRE_BLAST,
                events=[
                    dict(serial=20, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=200, reason=0),
                    dict(serial=21, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=220, reason=0),
                ],
            ),
        ]
        idx = [0]

        def read():
            st = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return st

        res, after = try_hotkey_fire_blast(
            before,
            '0xMOB_13',
            read=read,
            send=lambda _vk, _down: None,
            can_cast=lambda _s: True,
            action_bar=ActionBarConfig(fire_blast_key=VK_8, fire_blast_spell=SPELL_FIRE_BLAST),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res, 'succeeded')
        self.assertEqual(after['event_spell'], SPELL_FIRE_BLAST)
        self.assertEqual(idx[0], 2)

    def test_fire_blast_inflight_fireball_kill_returns_target_gone(self):
        from wowclient.combat import try_hotkey_fire_blast
        from wowclient.constants import SPELL_FIRE_BLAST, VK_8

        now = [0.0]
        before = make_state(
            seq=30,
            combat=True,
            target_guid='0xMOB_LOW',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_health=45,
            target_max_health=273,
            spell_range=1,
            power=400,
            cast_succeeded=2,
            event_serial=30,
            event_kind=EVENT_CAST_SUCCEEDED,
            event_spell=SPELL_FIREBALL,
            events=[dict(serial=30, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=300, reason=0)],
        )
        dead_frame = make_state(
            seq=31,
            combat=False,
            target_guid='0xMOB_LOW',
            target_exists=True,
            target_attackable=False,
            target_dead=True,
            target_health=0,
            target_max_health=273,
            spell_range=1,
            power=400,
            cast_succeeded=2,
            event_serial=30,
            event_kind=EVENT_CAST_SUCCEEDED,
            event_spell=SPELL_FIREBALL,
            events=[dict(serial=30, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIREBALL, at=300, reason=0)],
        )
        res, after = try_hotkey_fire_blast(
            before,
            '0xMOB_LOW',
            read=lambda: dead_frame,
            send=lambda _vk, _down: None,
            can_cast=lambda _s: True,
            action_bar=ActionBarConfig(fire_blast_key=VK_8, fire_blast_spell=SPELL_FIRE_BLAST),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res, 'target_gone')
        self.assertTrue(after['target_dead'])

    def test_engage_single_target_turns_180_first_and_earns_xp(self):
        now = [0.0]
        seq = [1]
        facing = [0.0]
        ev_serial = [10]
        ui_errors = [0]
        target_hp = [137]
        xp = [6569]
        combat = [True]
        events = []

        def send(vk, down):
            if vk == VK_F6 and down:
                ev_serial[0] += 1
                if abs(facing[0] - math.pi) > 0.3:
                    # Target is behind the player -> emit error_5
                    ui_errors[0] += 1
                    events.append(dict(serial=ev_serial[0], kind=EVENT_UI_ERROR, spell=0, at=seq[0] * 100, reason=REASON_FACING))
                else:
                    # After 180 deg turn, Fireball starts and kills wolf!
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=seq[0] * 100, reason=0))
                    target_hp[0] = 0
                    combat[0] = False
                    xp[0] += 52
            elif vk in (0x25, 0x27) and not down:
                facing[0] = math.pi

        def read():
            seq[0] += 1
            now[0] += 0.1
            dead_t = target_hp[0] <= 0
            return make_state(
                seq=seq[0],
                facing=facing[0],
                combat=combat[0],
                xp=xp[0],
                target_guid='0xWOLF_BACK',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_class=1,
                target_level=8,
                target_health=target_hp[0],
                target_max_health=137,
                target_attacking_player=combat[0],
                spell_range=1,
                attacker_guid='0xWOLF_BACK',
                attacker_serial=1,
                attacker_at=seq[0] * 100,
                event_serial=ev_serial[0],
                ui_errors=ui_errors[0],
                last_error_reason=REASON_FACING if ui_errors[0] else 0,
                events=list(events[-4:]),
            )

        res = engage_single_target(
            read(),
            '0xWOLF_BACK',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            facing_offsets=OPPOSITE_THEN_SIDES,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.xp_gain, 52)
        self.assertEqual([t['degrees'] for t in res.facing_turns], [180])

    def test_engage_retreats_strictly_below_30_percent_unless_execute_finish(self):
        # 64 / 217 = 29.49% < 30% -> must refuse cast and report low_health_or_budget.
        low = make_state(
            seq=1,
            health=64,
            max_health=217,
            combat=True,
            target_guid='0xWOLF2',
            target_exists=True,
            target_attackable=True,
            target_class=1,
            target_level=8,
            target_health=120,
            target_max_health=137,
            spell_range=1,
            attacker_guid='0xWOLF2',
            attacker_serial=1,
            attacker_at=100,
        )
        res = engage_single_target(
            low,
            '0xWOLF2',
            read=lambda: low,
            send=lambda _vk, _d: self.fail('must not cast at <30% HP without execute finish'),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            lease_type=InstantLease,
        )
        self.assertEqual(res.outcome, 'low_health_or_budget')


class RecoveryTests(unittest.TestCase):
    def test_replay_1201_current_stuck_ghost_revives_without_walking(self):
        """Replays exact 12-01 state: Ghost at (.72346,.68966), popup already open, cursor at (8192,-5596)."""
        with tempfile.TemporaryDirectory() as tmp:
            world = FakeCursorWorld(start_xy=(8192, -5596), target_xy=(683, 603), gain=(2.0, -3.5))
            alive = [False]
            alive_first_seq = [None]
            img = Image.new('RGB', (16, 16), (30, 30, 30))
            keys = []

            class FakeBackend:
                def send_key(self, vk, down):
                    keys.append((vk, down))

                def move_mouse_rel(self, dx, dy):
                    world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        world.click()
                        alive[0] = True
                        alive_first_seq[0] = world.seq + 1

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                if not alive[0]:
                    return world.read(dict(
                        dead=True,
                        health=1,
                        corpse_exists=True,
                        corpse_x=0.7238727397573815,
                        corpse_y=0.6886243991760128,
                        pos_x=0.7234607461661707,
                        pos_y=0.6896620126649882,
                        facing=1.057,
                    ))
                world.seq += 1
                # First live frame simulates a 1.0s WoW ghost->alive render hitch
                # (tripping FrameGuard temporarily), then smooth 0.5s ticks.
                if world.seq == alive_first_seq[0]:
                    world.now += 1.0
                else:
                    world.now += 0.5
                return make_state(
                    seq=world.seq,
                    dead=False,
                    health=217,
                    max_health=217,
                    corpse_exists=False,
                    combat=False,
                    speed=0.0,
                    pos_x=0.7234,
                    pos_y=0.6897,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: world.now,
            )
            with ClientRuntime(
                run_name='recover_1201',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: world.now,
                sleep=lambda s: None,
            ) as rt:
                rec = recover_corpse_and_revive(
                    rt,
                    waypoints=EASTVALE_GY_TO_GRASS_WAYPOINTS,
                    exit_waypoints=(),  # Test popup shortcut + servo accept + certification directly
                    certify_seconds=8.0,
                )
            self.assertEqual(rec['result'], 'revived_safe', rec)
            self.assertEqual(rec['legs'], [])  # Popup already open -> zero wasted walking into tree!
            self.assertEqual(world.clicks, 1)
            self.assertTrue(rec['certification']['passed'])

    def test_logout_via_menu_never_presses_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            keys = []
            menu_open = [False]
            logged_out = [False]
            menu_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_btn_screen = (960, 574)
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(*logout_btn_screen),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            # Build a fake menu image with 6 red button rows so game_menu_open/find_logout_button detect it.
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for x in range(880, 1040):
                    for dy in range(-5, 6):
                        px[x, row_y + dy] = (180, 20, 20)

            class FakeBackend:
                def send_key(self, vk, down):
                    keys.append((vk, down))

                def move_mouse_rel(self, dx, dy):
                    (logout_world if menu_open[0] else menu_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if not menu_open[0]:
                            menu_open[0] = True
                        else:
                            logged_out[0] = True

                def modifier_held(self):
                    return False

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent on character selection')
                w = logout_world if menu_open[0] else menu_world
                st = w.read(dict(game_menu=menu_open[0]))
                now[0] = w.now
                return st

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='logout_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda s: None,
            ) as rt:
                rec = logout_via_menu(rt, selection_reference=ref_img)
            self.assertEqual(rec['result'], 'character_selection_confirmed', rec)
            self.assertNotIn(VK_ESCAPE, [vk for vk, _ in keys])

    def test_accept_corpse_popup_waits_out_countdown_state_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = FakeCursorWorld(start_xy=(683, 603), target_xy=(683, 603), gain=(1.0, -1.0))
            countdown_reads = [0]
            alive = [False]
            img = Image.new('RGB', (16, 16), (20, 20, 20))

            class FakeBackend:
                def send_key(self, _vk, _down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        world.click()
                        alive[0] = True

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                if alive[0]:
                    world.seq += 1
                    world.now += 0.1
                    return make_state(seq=world.seq, dead=False, health=108, corpse_exists=False)
                countdown_reads[0] += 1
                popup_state = 1 if countdown_reads[0] <= 4 else 2
                return world.read(dict(
                    dead=True,
                    health=1,
                    corpse_exists=True,
                    corpse_x=0.72,
                    corpse_y=0.69,
                    corpse_popup_state=popup_state,
                    corpse_popup_focused=(popup_state == 2),
                ))

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: world.now,
            )
            with ClientRuntime(
                run_name='countdown_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: world.now,
                sleep=lambda _s: None,
            ) as rt:
                # Prime FrameGuard with 2 advancing frames.
                with self.assertRaises(RuntimeError):
                    rt.read(allow_ui_open=True)
                rt.read(allow_ui_open=True)
                rec = accept_corpse_popup_servo(rt, countdown_timeout=10.0)
            self.assertEqual(rec['result'], 'resurrected', rec)
            self.assertEqual(world.clicks, 1)

    def test_control_server_status_and_commands(self):
        import json
        import urllib.request
        from wowclient.owner import ControlServer

        state = {'cmd': 'run'}

        def set_cmd(c):
            state['cmd'] = c
            return c

        srv = ControlServer(lambda: {'phase': 'ok', 'command': state['cmd']}, set_cmd, port=0)
        try:
            port = srv.server.server_address[1]
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/status', timeout=2) as r:
                body = json.load(r)
            self.assertEqual(body['command'], 'run')
            req = urllib.request.Request(f'http://127.0.0.1:{port}/pause', method='POST')
            with urllib.request.urlopen(req, timeout=2) as r:
                self.assertEqual(r.status, 202)
            self.assertEqual(state['cmd'], 'pause')
        finally:
            srv.close()


class TargetingAndLootTests(unittest.TestCase):
    def test_target_policy_rejects_wild_turkey_and_accepts_wolf(self):
        policy = TargetPolicy()
        turkey = make_state(
            target_guid='0xF130008034001234',
            target_exists=True,
            target_attackable=True,
            target_class=1,
            target_level=1,
            target_health=15,
            target_max_health=15,
            target_name_hash=HASH_WILD_TURKEY,
            spell_range=1,
        )
        wolf = make_state(
            target_guid='0xF13000020D004411',
            target_exists=True,
            target_attackable=True,
            target_class=1,
            target_level=8,
            target_health=156,
            target_max_health=156,
            target_name_hash=HASH_GRAY_FOREST_WOLF,
            spell_range=1,
        )
        self.assertFalse(is_eligible_target(turkey, policy))
        self.assertTrue(is_eligible_target(wolf, policy))
        self.assertFalse(is_eligible_target(wolf, policy, blacklist={'0xF13000020D004411': 999.0}, now=10.0))

    def test_tab_or_macro_select_switches_cleanly(self):
        sent = []
        bar = ActionBarConfig(target_macro_key=VK_7)
        mode1 = tab_or_macro_select(
            lambda vk, d: sent.append((vk, d)), make_state(),
            action_bar=bar, prefer_macro=True, sleep=lambda _s: None, lease_type=InstantLease,
        )
        mode2 = tab_or_macro_select(
            lambda vk, d: sent.append((vk, d)), make_state(),
            action_bar=bar, prefer_macro=False, sleep=lambda _s: None, lease_type=InstantLease,
        )
        self.assertEqual(mode1, 'macro')
        self.assertEqual(mode2, 'tab')
        self.assertEqual([vk for vk, d in sent if d], [VK_7, VK_TAB])

    def test_loot_corpse_by_guid_uses_servo_and_verifies_dead_guid(self):
        with tempfile.TemporaryDirectory() as tmp:
            target_pt = (960, 665)
            corpse_guid = '0xF13000020D0B3394'
            world = FakeCursorWorld(start_xy=(200, 200), target_xy=screen_to_raw_ui(*target_pt), gain=(1.5, -1.5))
            bag_items = [29]
            clicks = []
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class FakeBackend:
                def send_key(self, vk, down):
                    clicks.append(('key', vk, down))

                def move_mouse_rel(self, dx, dy):
                    world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    clicks.append(('mouse', btn, down))
                    if btn == 'right' and not down:
                        bag_items[0] += 1

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                st = world.read()
                tx, ty = screen_to_raw_ui(*target_pt)
                hovered = abs(world.x - tx) <= 18 and abs(world.y - ty) <= 18
                st.update(
                    bag_items=bag_items[0],
                    mouseover_guid=corpse_guid if hovered else ZERO_GUID,
                    mouseover_exists=hovered,
                    mouseover_dead=hovered,
                )
                return st

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: world.now,
            )
            with ClientRuntime(
                run_name='loot_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: world.now,
                sleep=lambda s: None,
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                rec = loot_corpse_by_guid(rt, corpse_guid, candidate_points=(target_pt,), auto_loot=False)
            self.assertEqual(rec['result'], 'success_receipt')
            self.assertEqual(rec['bag_delta'], 1)
            self.assertIn(('key', 0x10, True), clicks)
            self.assertIn(('mouse', 'right', True), clicks)

    def test_patrol_respects_bounds_and_time_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class FakeBackend:
                def send_key(self, _vk, _down):
                    pass

                def move_mouse_rel(self, _dx, _dy):
                    pass

                def mouse_button(self, _btn, _down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.5
                return make_state(seq=seq[0], pos_x=0.722, pos_y=0.684, facing=0.0)

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='patrol_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(time_budget_s=1.0)
                res = run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertIn(res['result'], ('time_budget_complete', 'turn_unconfirmed', 'patrol_no_progress'))

    def test_initial_ghost_frame_does_not_count_as_new_death(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            img = Image.new('RGB', (16, 16), (10, 10, 10))
            dead_flags = [True, True, True, False, True]

            class NoopBackend:
                def send_key(self, *_a): pass
                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_fake(_im):
                idx = min(seq[0] - 10, len(dead_flags) - 1)
                seq[0] += 1
                now[0] += 0.1
                return make_state(seq=seq[0], dead=dead_flags[idx], health=1 if dead_flags[idx] else 200)

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='death_count_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=NoopBackend(),
                clock=lambda: now[0],
                sleep=lambda s: None,
            ) as rt:
                # Starting already dead must NOT increment deaths
                st = rt.wait_ready(allow_ui_open=True)
                self.assertTrue(st['dead'])
                self.assertEqual(rt.deaths, 0)
                # Revive -> alive
                st = rt.read(allow_ui_open=True)
                self.assertFalse(st['dead'])
                self.assertEqual(rt.deaths, 0)
                # Genuine new death -> increments to 1
                st = rt.read(allow_ui_open=True)
                self.assertTrue(st['dead'])
                self.assertEqual(rt.deaths, 1)

    def test_ensure_frost_armor_casts_hotkey_3_when_missing(self):
        keys = []
        seq = [1]
        now = [0.0]
        cast_done = [False]

        def send(vk, down):
            keys.append((vk, down))
            if vk == VK_F2 and not down:
                cast_done[0] = True

        def read():
            seq[0] += 1
            now[0] += 0.05
            if cast_done[0]:
                return make_state(
                    seq=seq[0],
                    frost_armor=True,
                    event_serial=5,
                    events=[dict(serial=5, kind=EVENT_CAST_SUCCEEDED, spell=168, at=seq[0] * 100, reason=0)],
                )
            return make_state(seq=seq[0], frost_armor=False, event_serial=4)

        rec = wowclient.ensure_frost_armor(
            make_state(seq=1, frost_armor=False, event_serial=4),
            read=read,
            send=send,
            allowed=lambda _s: True,
            clock=lambda: now[0],
            sleep=lambda s: None,
            lease_type=InstantLease,
        )
        self.assertTrue(rec['submitted'])
        self.assertTrue(rec['succeeded'])
        self.assertIn((VK_F2, True), keys)

    def test_eastvale_safe_escape_covers_wide_patrol_without_premature_boundary_stop(self):
        from wowclient.navigation import eastvale_safe_escape_bounds, eastvale_safe_escape_heading

        # West wing, Eastvale square, post-escape dry grass, and east dry lane are all inside bounds.
        for x, y in ((0.6885, 0.7155), (0.690, 0.704), (0.722, 0.684), (0.740, 0.6775)):
            st = make_state(pos_x=x, pos_y=y)
            self.assertTrue(eastvale_safe_escape_bounds(st), (x, y))
            self.assertIsNotNone(eastvale_safe_escape_heading(st), (x, y))
        # Eastern edge of Tower of Azora subzone label (18920) on open dry meadow is allowed;
        # unrelated subzones (e.g. Logging Camp interior 20706) or far west are still rejected.
        self.assertTrue(eastvale_safe_escape_bounds(make_state(pos_x=0.6914, pos_y=0.7028, subzone_hash=18920)))
        self.assertFalse(eastvale_safe_escape_bounds(make_state(pos_x=0.690, pos_y=0.704, subzone_hash=20706)))
        self.assertFalse(eastvale_safe_escape_bounds(make_state(pos_x=0.640, pos_y=0.716)))

    def test_patrol_returns_to_field_when_slightly_outside_and_rejects_far_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            pos = [0.6885, 0.7155]
            facing = [0.0]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class MovingBackend:
                def send_key(self, vk, down):
                    if vk == VK_W and not down:
                        # Step northeast back into EASTVALE_WIDE_BOX.
                        pos[0] = 0.691
                        pos[1] = 0.705
                    elif vk in (0x25, 0x27) and not down:
                        facing[0] = wowclient.heading_to((pos[0], pos[1]), (0.690, 0.704))

                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.25
                return make_state(seq=seq[0], pos_x=pos[0], pos_y=pos[1], facing=facing[0])

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='patrol_return_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=MovingBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cfg = PatrolConfig(
                    waypoints=wowclient.EASTVALE_WIDE_LOOP,
                    bounds_box=(0.6840, 0.7310, 0.6750, 0.7090),
                    time_budget_s=2.0,
                )
                res = run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertNotEqual(res['result'], 'outside_patrol_bounds')
            self.assertTrue(any(lg.get('kind') == 'return_to_field' for lg in res['legs']))

            # Far outside (> return_to_field_radius) still aborts cleanly.
            pos[:] = [0.55, 0.75]
            with ClientRuntime(
                run_name='patrol_far_test',
                run_dir=Path(tmp) / 'run2',
                telemetry=tel,
                input_backend=MovingBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                res_far = run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertEqual(res_far['result'], 'outside_patrol_bounds')

    def test_engage_retries_trailing_gcd_error_3_instead_of_aborting(self):
        from wowclient.constants import REASON_NOT_READY

        now = [0.0]
        seq = [1]
        ev_serial = [10]
        ui_errors = [0]
        target_hp = [137]
        xp = [6751]
        combat = [True]
        events = []
        fireball_presses = [0]

        def send(vk, down):
            if vk == VK_F6 and down:
                fireball_presses[0] += 1
                ev_serial[0] += 1
                if fireball_presses[0] == 1:
                    ui_errors[0] += 1
                    events.append(dict(serial=ev_serial[0], kind=EVENT_UI_ERROR, spell=0, at=seq[0] * 100, reason=REASON_NOT_READY))
                else:
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=seq[0] * 100, reason=0))
                    target_hp[0] = 0
                    combat[0] = False
                    xp[0] += 78

        def read():
            seq[0] += 1
            now[0] += 0.1
            dead_t = target_hp[0] <= 0
            return make_state(
                seq=seq[0],
                combat=combat[0],
                target_guid='0xWOLF_GCD',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_health=target_hp[0],
                target_max_health=137,
                target_attacking_player=combat[0],
                spell_range=1,
                power=400,
                xp=xp[0],
                event_serial=ev_serial[0],
                ui_errors=ui_errors[0],
                last_error_reason=REASON_NOT_READY if ui_errors[0] else 0,
                events=events[-4:],
            )

        res = engage_single_target(
            read(),
            '0xWOLF_GCD',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=ActionBarConfig(fire_blast_key=None),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.xp_gain, 78)
        self.assertEqual(fireball_presses[0], 2)


class WildernessGuardianAndSafeFinishTests(unittest.TestCase):
    def test_wilderness_ambush_counterattacks_low_level_and_195hp_bear_before_retreat(self):
        from wowclient.combat import wilderness_counterattack_target

        # L6 wolf (105 HP) and L9 Young Forest Bear (195 HP) MUST be counterattacked first!
        wolf6 = make_state(level=12, combat=True, target_exists=True, target_attackable=True,
                           target_class=1, target_level=6, target_health=105, target_max_health=105, spell_range=1)
        bear9 = make_state(level=12, combat=True, target_exists=True, target_attackable=True,
                           target_class=1, target_level=9, target_health=195, target_max_health=195, spell_range=1)
        elite = make_state(level=12, combat=True, target_exists=True, target_attackable=True,
                           target_class=2, target_level=9, target_health=180, target_max_health=180, spell_range=1)
        high_lvl = make_state(level=12, combat=True, target_exists=True, target_attackable=True,
                              target_class=1, target_level=15, target_health=200, target_max_health=200, spell_range=1)
        plus2_lvl = make_state(level=12, combat=True, target_exists=True, target_attackable=True,
                               target_class=1, target_level=14, target_health=200, target_max_health=200, spell_range=1)
        self.assertTrue(wilderness_counterattack_target(wolf6))
        self.assertTrue(wilderness_counterattack_target(bear9))
        self.assertTrue(wilderness_counterattack_target(plus2_lvl))
        self.assertFalse(wilderness_counterattack_target(plus2_lvl, max_level_delta=1))
        self.assertFalse(wilderness_counterattack_target(elite))
        self.assertFalse(wilderness_counterattack_target(high_lvl))

    def test_wilderness_ambush_from_behind_turns_180_to_acquire_and_counterattack(self):
        now = [0.0]
        seq = [1]
        ev_serial = [10]
        facing = [0.0]
        combat = [True]
        target_guid = [ZERO_GUID]
        target_hp = [156]
        xp = [7479]
        events = []
        keys = []

        def send(vk, down):
            keys.append((vk, down))
            if vk in (0x25, 0x27) and not down:
                facing[0] = math.pi  # Turned 180 deg to face rear ambusher
            elif vk == VK_TAB and down:
                # Front cone has nothing; only after turning 180 deg does Tab select the rear ambusher.
                if abs(facing[0] - math.pi) < 0.4:
                    target_guid[0] = '0xREAR_WOLF'
            elif vk == VK_F6 and down and target_guid[0] == '0xREAR_WOLF':
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=seq[0] * 100, reason=0))
                target_hp[0] = 0
                combat[0] = False
                xp[0] += 104

        def read():
            seq[0] += 1
            now[0] += 0.12
            has_t = target_guid[0] != ZERO_GUID and target_hp[0] > 0
            return make_state(
                seq=seq[0],
                facing=facing[0],
                combat=combat[0],
                xp=xp[0],
                target_guid=target_guid[0] if has_t else ZERO_GUID,
                target_exists=has_t,
                target_attackable=has_t,
                target_dead=target_hp[0] <= 0 and target_guid[0] != ZERO_GUID,
                target_class=1 if has_t else 0,
                target_level=8 if has_t else 0,
                target_health=target_hp[0] if has_t else 0,
                target_max_health=156 if has_t else 0,
                target_attacking_player=has_t and combat[0],
                spell_range=1 if has_t else 2,
                attacker_guid='0xREAR_WOLF',
                attacker_serial=1,
                attacker_at=seq[0] * 100,
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        ambush = AmbushResponse(clock=lambda: now[0])
        out = wowclient.handle_ambush(
            read(),
            'test_rear_ambush',
            ambush_state=ambush,
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=ActionBarConfig(fire_blast_key=None),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(out['actions'], ['fight'])
        self.assertEqual(out['decision'], 'attacker_bound_after_180')
        self.assertFalse(out['state']['combat'])
        self.assertEqual(out['state']['xp'], 7583)

    def test_logout_via_menu_ambushed_during_countdown_counterattacks_and_retries_logout(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            keys = []
            menu_open = [False]
            logged_out = [False]
            countdown_reads = [0]
            ambush_triggered = [False]
            combat = [False]
            target_hp = [137]
            xp = [7479]
            ev_serial = [10]
            events = []

            menu_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_btn_screen = (960, 574)
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(*logout_btn_screen),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for x in range(880, 1040):
                    for dy in range(-5, 6):
                        px[x, row_y + dy] = (180, 20, 20)

            class FakeBackend:
                def send_key(self, vk, down):
                    keys.append((vk, down))
                    if vk == VK_F6 and down and combat[0]:
                        ev_serial[0] += 1
                        events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=logout_world.seq * 100, reason=0))
                        target_hp[0] = 0
                        combat[0] = False
                        xp[0] += 78

                def move_mouse_rel(self, dx, dy):
                    (logout_world if menu_open[0] else menu_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if not menu_open[0]:
                            menu_open[0] = True
                        else:
                            menu_open[0] = False
                            if not ambush_triggered[0]:
                                # First logout click triggers wilderness ambush during countdown!
                                ambush_triggered[0] = True
                                combat[0] = True
                                countdown_reads[0] = 1
                            else:
                                # Second logout click after killing ambusher succeeds!
                                logged_out[0] = True

                def modifier_held(self):
                    return False

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent on character selection')
                w = logout_world if menu_open[0] else menu_world
                extra = dict(
                    game_menu=menu_open[0],
                    combat=combat[0],
                    xp=xp[0],
                    event_serial=ev_serial[0],
                    events=events[-4:],
                )
                if combat[0]:
                    extra.update(
                        target_guid='0xCOUNTDOWN_WOLF',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=7,
                        target_health=target_hp[0],
                        target_max_health=137,
                        target_attacking_player=True,
                        spell_range=1,
                        attacker_guid='0xCOUNTDOWN_WOLF',
                        attacker_serial=1,
                        attacker_at=(w.seq + 1) * 100,
                    )
                st = w.read(extra)
                now[0] = w.now
                return st

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='logout_ambush_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rec = logout_via_menu(
                    rt,
                    selection_reference=ref_img,
                    defend_on_combat=True,
                    action_bar=ActionBarConfig(fire_blast_key=None),
                    lease_type=InstantLease,
                )
            self.assertEqual(rec['result'], 'character_selection_confirmed', rec)
            self.assertEqual(len(rec['ambushes']), 1)
            self.assertEqual(rec['ambushes'][0]['actions'], ['fight'])
            self.assertEqual(rec['ambushes'][0]['xp_gain'], 78)
            self.assertNotIn(VK_ESCAPE, [vk for vk, _ in keys])

    def test_ensure_safe_finish_drains_combat_and_logs_out_even_after_early_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            combat = [True]
            menu_open = [False]
            logged_out = [False]
            xp = [7479]
            ev_serial = [5]
            events = []
            menu_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(960, 574),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for x in range(880, 1040):
                    for dy in range(-5, 6):
                        px[x, row_y + dy] = (180, 20, 20)

            class FakeBackend:
                def send_key(self, vk, down):
                    if vk == VK_F6 and down and combat[0]:
                        ev_serial[0] += 1
                        events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=menu_world.seq * 100, reason=0))
                        combat[0] = False
                        xp[0] += 90

                def move_mouse_rel(self, dx, dy):
                    (logout_world if menu_open[0] else menu_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if not menu_open[0]:
                            menu_open[0] = True
                        else:
                            logged_out[0] = True

                def modifier_held(self):
                    return False

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent')
                w = logout_world if menu_open[0] else menu_world
                extra = dict(game_menu=menu_open[0], combat=combat[0], xp=xp[0], event_serial=ev_serial[0], events=events[-4:])
                if combat[0]:
                    extra.update(
                        target_guid='0xABORT_ADD',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=8,
                        target_health=150,
                        target_max_health=150,
                        target_attacking_player=True,
                        spell_range=1,
                        attacker_guid='0xABORT_ADD',
                        attacker_serial=1,
                        attacker_at=(w.seq + 1) * 100,
                    )
                st = w.read(extra)
                now[0] = w.now
                return st

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='safe_finish_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                fin = wowclient.ensure_safe_finish(
                    rt,
                    after='logout',
                    selection_reference=ref_img,
                    action_bar=ActionBarConfig(fire_blast_key=None),
                    lease_type=InstantLease,
                )
            self.assertEqual(fin['result'], 'character_selection_confirmed', fin)
            self.assertEqual(len(fin['ambushes']), 1)
            self.assertEqual(fin['ambushes'][0]['actions'], ['fight'])
            self.assertEqual(fin['ambushes'][0]['xp_gain'], 90)

    def test_guard_standby_counterattacks_wilderness_ambush_and_logs_out_on_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            reads = [0]
            combat = [False]
            ambushed_once = [False]
            menu_open = [False]
            logged_out = [False]
            xp = [7479]
            ev_serial = [5]
            events = []
            menu_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(960, 574),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for x in range(880, 1040):
                    for dy in range(-5, 6):
                        px[x, row_y + dy] = (180, 20, 20)

            class FakeBackend:
                def send_key(self, vk, down):
                    if vk == VK_F6 and down and combat[0]:
                        ev_serial[0] += 1
                        events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=menu_world.seq * 100, reason=0))
                        combat[0] = False
                        xp[0] += 104

                def move_mouse_rel(self, dx, dy):
                    (logout_world if menu_open[0] else menu_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if not menu_open[0]:
                            menu_open[0] = True
                        else:
                            logged_out[0] = True

                def modifier_held(self):
                    return False

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent')
                reads[0] += 1
                if reads[0] == 5 and not ambushed_once[0]:
                    ambushed_once[0] = True
                    combat[0] = True
                w = logout_world if menu_open[0] else menu_world
                extra = dict(
                    frost_armor=True,
                    game_menu=menu_open[0],
                    combat=combat[0],
                    xp=xp[0],
                    event_serial=ev_serial[0],
                    events=events[-4:],
                )
                if combat[0]:
                    extra.update(
                        target_guid='0xGUARD_WOLF',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=8,
                        target_health=156,
                        target_max_health=156,
                        target_attacking_player=True,
                        spell_range=1,
                        attacker_guid='0xGUARD_WOLF',
                        attacker_serial=1,
                        attacker_at=(w.seq + 1) * 100,
                    )
                st = w.read(extra)
                now[0] = w.now
                return st

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='guard_standby_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rec = wowclient.guard_standby(
                    rt,
                    duration_s=1.2,
                    action_bar=ActionBarConfig(fire_blast_key=None),
                    logout_on_exit=True,
                    selection_reference=ref_img,
                    enable_loot=False,
                    poll_s=0.05,
                    lease_type=InstantLease,
                )
            self.assertEqual(rec['result'], 'character_selection_confirmed', rec)
            self.assertEqual(len(rec['ambushes']), 1)
            self.assertEqual(rec['ambushes'][0]['actions'], ['fight'])
            self.assertEqual(rec['gains'][0]['xp'], 104)

    def test_cli_default_after_is_logout_and_guard_subcommand_parses(self):
        from wowclient.cli import build_parser

        parser = build_parser()
        args_patrol = parser.parse_args(['patrol', '--enter-first', '--budget', '90'])
        self.assertEqual(args_patrol.after, 'logout')
        self.assertTrue(args_patrol.enter_first)
        args_guard = parser.parse_args(['guard', '--enter-first', '--seconds', '30'])
        self.assertEqual(args_guard.command, 'guard')
        self.assertEqual(args_guard.after, 'logout')
        self.assertTrue(args_guard.enter_first)

    def test_eastvale_grind_loop_inside_bounds_and_stop_at_level_records_milestone(self):
        from wowclient.navigation import eastvale_safe_escape_bounds
        from wowclient.patrol import EASTVALE_GRIND_BOX, EASTVALE_GRIND_LOOP, make_box_bounds

        in_grind = make_box_bounds(EASTVALE_GRIND_BOX)
        for pt in EASTVALE_GRIND_LOOP:
            st = make_state(pos_x=pt[0], pos_y=pt[1])
            self.assertTrue(in_grind(st), pt)
            self.assertTrue(eastvale_safe_escape_bounds(st), pt)

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            reads = [0]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class NoopBackend:
                def send_key(self, *_a): pass
                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_fake(_im):
                seq[0] += 1
                reads[0] += 1
                now[0] += 0.2
                # Hit level 13 on the 4th frame!
                lvl = 13 if reads[0] >= 4 else 12
                return make_state(seq=seq[0], level=lvl, xp=25 if lvl == 13 else 9750,
                                  pos_x=0.722, pos_y=0.684, frost_armor=True)

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='level13_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=NoopBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cfg = PatrolConfig(
                    waypoints=EASTVALE_GRIND_LOOP,
                    bounds_box=EASTVALE_GRIND_BOX,
                    time_budget_s=10.0,
                    stop_at_level=13,
                )
                res = run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertEqual(res['result'], 'target_level_reached')
            self.assertEqual(len(res['level_up_milestones']), 1)
            self.assertEqual(res['level_up_milestones'][0]['level'], 13)

    def test_default_loot_screen_points_never_sit_inside_telemetry_strip_band(self):
        from wowclient.cursor import TELEMETRY_STRIP_AVOID_Y
        from wowclient.targeting import DEFAULT_LOOT_SCREEN_POINTS

        lo, hi = TELEMETRY_STRIP_AVOID_Y
        for sx, sy in DEFAULT_LOOT_SCREEN_POINTS:
            _, ry = screen_to_raw_ui(sx, sy)
            self.assertFalse(lo <= ry <= hi, f'loot point {(sx, sy)} -> raw_y={ry:.1f} sits inside strip band {(lo, hi)}')

    def test_eastvale_to_goldshire_route_and_cli_parsing(self):
        from wowclient.cli import build_parser
        from wowclient.navigation import EASTVALE_TO_GOLDSHIRE_WAYPOINTS, elwynn_open_road_bounds
        from wowclient.patrol import EASTVALE_GRIND_LOOP

        # Grind loop returns along verified dry lane (.746,.67702 -> .736,.67780 -> .72815,.69235).
        self.assertIn((0.74600, 0.67702), EASTVALE_GRIND_LOOP)
        self.assertIn((0.73600, 0.67780), EASTVALE_GRIND_LOOP)
        self.assertLess(EASTVALE_GRIND_LOOP.index((0.74600, 0.67702)), EASTVALE_GRIND_LOOP.index((0.73600, 0.67780)))

        # Eastvale -> Goldshire route starts in Eastvale meadow, includes 11-20 fence bypass, ends in Goldshire.
        self.assertEqual(EASTVALE_TO_GOLDSHIRE_WAYPOINTS[0], (0.710, 0.698))
        self.assertIn((0.634, 0.728), EASTVALE_TO_GOLDSHIRE_WAYPOINTS)
        self.assertIn((0.628, 0.729), EASTVALE_TO_GOLDSHIRE_WAYPOINTS)
        self.assertEqual(EASTVALE_TO_GOLDSHIRE_WAYPOINTS[-1], (0.448, 0.635))
        # Elwynn open road bounds allows any subzone inside Elwynn Forest, rejects other zones.
        self.assertTrue(elwynn_open_road_bounds(make_state(pos_x=0.450, pos_y=0.650, subzone_hash=12345)))
        self.assertFalse(elwynn_open_road_bounds(make_state(pos_x=0.450, pos_y=0.650, zone_hash=99999)))

        args = build_parser().parse_args(['walk', '--enter-first', '--route', 'eastvale-goldshire', '--timeout', '600'])
        self.assertEqual(args.route, 'eastvale-goldshire')
        self.assertEqual(args.after, 'logout')
        self.assertTrue(args.enter_first)

    def test_engage_single_target_holds_briefly_when_pulled_mob_closes_range(self):
        guid = '0xF13000078205C8F0'
        seq = [1]
        now = [0.0]
        step = [0]
        casts_sent = []

        def send(vk, down):
            if down:
                casts_sent.append(vk)

        def read():
            seq[0] += 1
            step[0] += 1
            now[0] += 0.1
            # Step 1-2: opening Fireball in range; Step 3-5: mob briefly out of range while closing;
            # Step 6+: mob back in range and killed.
            if step[0] <= 2:
                return make_state(
                    seq=seq[0], combat=False, target_guid=guid, target_exists=True,
                    target_attackable=True, target_health=137, target_max_health=137,
                    spell_range=1, event_serial=1,
                    events=[dict(serial=1, kind=1, spell=133, at=seq[0] * 100, reason=0)],
                )
            if step[0] <= 5:
                return make_state(
                    seq=seq[0], combat=True, target_guid=guid, target_exists=True,
                    target_attackable=True, target_health=90, target_max_health=137,
                    spell_range=0, event_serial=2,
                    events=[dict(serial=2, kind=2, spell=133, at=seq[0] * 100, reason=0)],
                )
            return make_state(
                seq=seq[0], combat=False, target_guid=ZERO_GUID, target_exists=False,
                target_attackable=False, target_health=0, target_max_health=0,
                spell_range=2, xp=8480, event_serial=3,
            )

        start = make_state(
            seq=1, combat=False, target_guid=guid, target_exists=True,
            target_attackable=True, target_health=137, target_max_health=137,
            spell_range=1, xp=8440,
        )
        res = wowclient.engage_single_target(
            start,
            guid,
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=ActionBarConfig(fire_blast_key=None),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.outcome, 'out_of_combat', res)
        self.assertEqual(res.xp_gain, 40)

    def test_town_scan_points_avoid_telemetry_strip_and_cli_parses_town_actions(self):
        from wowclient.cli import build_parser
        from wowclient.cursor import TELEMETRY_STRIP_AVOID_Y, uiparent_to_raw_ui
        from wowclient.town import (
            KURRAN_SCAN_POINTS,
            UIPARENT_GOSSIP_BTN_1,
            UIPARENT_GOSSIP_BTN_2,
            UIPARENT_GOSSIP_BTN_3,
            UIPARENT_MERCHANT_CLOSE,
            UIPARENT_MERCHANT_REPAIR_ALL,
            UIPARENT_TRAINER_CLOSE,
            UIPARENT_TRAINER_SKILL_1,
            UIPARENT_TRAINER_SKILL_2,
            UIPARENT_TRAINER_SKILL_3,
            UIPARENT_TRAINER_TRAIN_BTN,
            ZALDIMAR_SCAN_POINTS,
        )

        lo, hi = TELEMETRY_STRIP_AVOID_Y
        for pt in (*KURRAN_SCAN_POINTS, *ZALDIMAR_SCAN_POINTS):
            _, ry = screen_to_raw_ui(*pt)
            self.assertFalse(lo <= ry <= hi, f'world scan point {pt} -> raw_y={ry:.1f} inside strip {(lo, hi)}')

        # Verify dynamic uiScale scaling keeps Gossip/Trainer/Merchant targets outside the physical strip band (282..318)
        # except RepairAll (whose top-half 496 sits at raw_y=316.1 / screen y=635, above strip y=664..672).
        state_091 = {'ui_height': 843}
        for pt in (
            UIPARENT_MERCHANT_CLOSE,
            UIPARENT_GOSSIP_BTN_1,
            UIPARENT_GOSSIP_BTN_2,
            UIPARENT_GOSSIP_BTN_3,
            UIPARENT_TRAINER_SKILL_1,
            UIPARENT_TRAINER_SKILL_2,
            UIPARENT_TRAINER_SKILL_3,
            UIPARENT_TRAINER_TRAIN_BTN,
            UIPARENT_TRAINER_CLOSE,
        ):
            _, ry = uiparent_to_raw_ui(*pt, state_091)
            self.assertFalse(lo <= ry <= hi, f'uiScale=0.91 point {pt} -> raw_y={ry:.1f} inside strip {(lo, hi)}')

        # Verify uiScale invariance: UIPARENT_GOSSIP_BTN_2 (101, 301) maps to live screen (130, 385) at ui_height=843.
        rx, ry = uiparent_to_raw_ui(*UIPARENT_GOSSIP_BTN_2, state_091)
        sx, sy = rx * 1080.0 / 768.0, 1080.0 - ry * 1080.0 / 768.0
        self.assertAlmostEqual(sx, 129.4, delta=1.5)
        self.assertAlmostEqual(sy, 385.6, delta=1.5)
        self.assertGreater(uiparent_to_raw_ui(*UIPARENT_MERCHANT_REPAIR_ALL, state_091)[1], 314.0)

        p = build_parser()
        a1 = p.parse_args(['town', '--enter-first', '--action', 'repair-audit'])
        self.assertEqual(a1.action, 'repair-audit')
        self.assertEqual(a1.after, 'logout')
        a2 = p.parse_args(['town', '--enter-first', '--action', 'train-mage', '--max-trains', '4'])
        self.assertEqual(a2.action, 'train-mage')
        self.assertEqual(a2.max_trains, 4)

    def test_town_send_chat_command_and_click_named_button_offline(self):
        from client_live_state import name_hash
        from wowclient.cursor import uiparent_to_raw_ui
        from wowclient.town import UIPARENT_MERCHANT_REPAIR_ALL, click_named_button, send_chat_command

        with tempfile.TemporaryDirectory() as tmp:
            btn_raw = uiparent_to_raw_ui(*UIPARENT_MERCHANT_REPAIR_ALL, {'ui_height': 843})
            world = FakeCursorWorld(start_xy=(200, 500), target_xy=btn_raw, gain=(1.5, -1.5))
            chat_open = [False]
            typed = []
            clicked = [0]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class TownBackend:
                def send_key(self, vk, down):
                    if vk == 0x0D and not down:
                        chat_open[0] = not chat_open[0]

                def type_text(self, text, **_kw):
                    typed.append(text)

                def move_mouse_rel(self, dx, dy):
                    world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        clicked[0] += 1

                def modifier_held(self):
                    return False

            rep_hash = name_hash('MerchantRepairAllButton')

            def decode_fake(_im):
                st = world.read()
                focused = abs(world.x - btn_raw[0]) <= 10 and abs(world.y - btn_raw[1]) <= 10
                st.update(
                    ui_height=843,
                    chat_open=chat_open[0],
                    mouse_focus_hash=rep_hash if focused else 24312,
                )
                return st

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: world.now,
            )
            with ClientRuntime(
                run_name='town_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=TownBackend(),
                clock=lambda: world.now,
                sleep=lambda dt: setattr(world, 'now', world.now + dt),
            ) as rt:
                rt.wait_ready(allow_ui_open=True)
                chat_res = send_chat_command(rt, '/targetexact Kurran Steele', wait_after_s=0.05)
                self.assertTrue(chat_res['ok'], chat_res)
                self.assertEqual(''.join(typed), '/targetexact Kurran Steele')

                btn_res = click_named_button(rt, UIPARENT_MERCHANT_REPAIR_ALL, 'MerchantRepairAllButton')
                self.assertTrue(btn_res['ok'], btn_res)
                self.assertEqual(clicked[0], 1)

    def test_cursor_servo_escalates_past_subpixel_deadzone(self):
        """Regression test (12-02): ±1 OS mouse deltas producing 0 integer UI motion must escalate step size."""
        pos = [98, 487]
        target = (92.0, 494.0)
        seq = [1]
        now = [0.0]

        def move_rel(dx, dy):
            # Simulate Windows sub-pixel deadzone where |d| <= 1 rounds to 0 UI pixels.
            if abs(dx) >= 2:
                pos[0] += int(round(dx * 0.7))
            if abs(dy) >= 2:
                pos[1] += int(round(-dy * 0.7))

        def read():
            seq[0] += 1
            now[0] += 0.1
            focused = abs(pos[0] - target[0]) <= 3.5 and abs(pos[1] - target[1]) <= 3.5
            return make_state(
                seq=seq[0],
                ui_cursor_x=pos[0],
                ui_cursor_y=pos[1],
                mouse_focus_hash=9995 if focused else 61925,
            )

        res = aim_ui_point(
            target,
            read=read,
            move_rel=move_rel,
            active=lambda: True,
            focus_check=lambda s: s['mouse_focus_hash'] == 9995,
            tolerance=3.5,
            max_steps=20,
            budget=3.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(res.state['mouse_focus_hash'], 9995)

    def test_westfall_plains_profile_bounds_and_cli_parsing(self):
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.navigation import westfall_plains_escape_bounds
        from wowclient.patrol import WESTFALL_PLAINS_BOX, WESTFALL_PLAINS_LOOP, make_box_bounds

        in_box = make_box_bounds(WESTFALL_PLAINS_BOX, zone_hash=HASH_ZONE_WESTFALL, allowed_subzones=None)
        for pt in WESTFALL_PLAINS_LOOP:
            st = make_state(pos_x=pt[0], pos_y=pt[1], zone_hash=HASH_ZONE_WESTFALL, subzone_hash=41309)
            self.assertTrue(in_box(st), f'Westfall waypoint {pt} outside WESTFALL_PLAINS_BOX')
            self.assertTrue(westfall_plains_escape_bounds(st), f'Westfall waypoint {pt} outside escape bounds')

        p = build_parser()
        a = p.parse_args(['patrol', '--enter-first', '--profile', 'westfall-plains', '--budget', '600'])
        self.assertEqual(a.profile, 'westfall-plains')
        self.assertIsNone(a.max_level)
        self.assertIsNone(a.max_target_hp)

        # Verify updated Westfall Level-13 default policy (max_level=13, max_health=290)
        # allows ordinary Level-13 273 HP mobs while strictly excluding Level 14+ and Dust Devil.
        from wowclient.constants import HASH_DUST_DEVIL
        from wowclient.targeting import TargetPolicy, is_eligible_target

        wf_policy = TargetPolicy(min_level=9, max_level=13, max_health=290)
        lvl13_mob = make_state(
            target_guid='0xF1300001C6004731',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_class=1,
            target_level=13,
            target_health=273,
            target_max_health=273,
            spell_range=1,
            target_name_hash=63211,
        )
        self.assertTrue(is_eligible_target(lvl13_mob, wf_policy))
        lvl14_mob = dict(lvl13_mob, target_level=14, target_health=285, target_max_health=285)
        self.assertFalse(is_eligible_target(lvl14_mob, wf_policy))
        over_hp_mob = dict(lvl13_mob, target_health=291, target_max_health=291)
        self.assertFalse(is_eligible_target(over_hp_mob, wf_policy))
        dust_devil = dict(lvl13_mob, target_name_hash=HASH_DUST_DEVIL)
        self.assertFalse(is_eligible_target(dust_devil, wf_policy))

        # Verify cmd_patrol wires max_level=13 and max_health=290 into PatrolConfig for westfall-plains.
        from unittest import mock
        captured_cfg = {}
        from wowclient import cli as cli_mod

        class _FakeRT:
            def __init__(self):
                self.report = {}
                self.io = type('IO', (), {'capture': lambda *_a, **_kw: None})()
                self.telemetry = type('Tel', (), {'capture': lambda *_a, **_kw: None})()
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False

        def _fake_run_patrol(_rt, cfg, **_kw):
            captured_cfg['cfg'] = cfg
            return dict(result='time_budget_complete')

        with mock.patch.object(cli_mod.ClientRuntime, 'live', return_value=_FakeRT()), \
             mock.patch.object(cli_mod, '_maybe_enter_first', return_value=None), \
             mock.patch.object(cli_mod, 'run_patrol', side_effect=_fake_run_patrol), \
             mock.patch.object(cli_mod, '_run_safe_finish', return_value=dict(result='character_selection_confirmed')), \
             mock.patch.object(cli_mod, '_emit'):
            rc = cli_mod.cmd_patrol(p.parse_args(['patrol', '--profile', 'westfall-plains', '--budget', '60']))
        self.assertEqual(rc, 0)
        tp = captured_cfg['cfg'].target_policy
        self.assertEqual((tp.min_level, tp.max_level, tp.max_health), (9, 13, 290))
        self.assertIn(HASH_DUST_DEVIL, tp.excluded_name_hashes)
        self.assertEqual(captured_cfg['cfg'].return_to_field_radius, 0.075)

        # Post-Nova south escape inside westfall_plains_escape_bounds (y=0.4792) returns
        # smoothly into WESTFALL_PLAINS_BOX, while forbidden north danger zone (y=0.3450)
        # is still strictly rejected even within return_to_field_radius.
        import tempfile
        from pathlib import Path
        from wowclient.navigation import westfall_plains_escape_heading
        from wowclient.patrol import PatrolConfig, run_patrol

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            pos = [0.5387, 0.4792]
            facing = [0.0]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class _WalkNorthBackend:
                def send_key(self, vk, down):
                    if vk == VK_W and not down:
                        pos[1] = max(0.4350, pos[1] - 0.025)
                    elif vk in (0x25, 0x27, 0x41, 0x44) and not down:
                        facing[0] = wowclient.heading_to((pos[0], pos[1]), WESTFALL_PLAINS_LOOP[3])

                def move_mouse_rel(self, *_a):
                    pass

                def mouse_button(self, *_a):
                    pass

                def modifier_held(self):
                    return False

            def _decode_wf(_img):
                seq[0] += 1
                now[0] += 0.25
                return make_state(
                    seq=seq[0],
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    zone_hash=HASH_ZONE_WESTFALL,
                    subzone_hash=41309,
                    frost_armor=True,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=_decode_wf,
                clock=lambda: now[0],
            )
            wf_cfg = PatrolConfig(
                waypoints=WESTFALL_PLAINS_LOOP,
                bounds_box=WESTFALL_PLAINS_BOX,
                zone_hash=HASH_ZONE_WESTFALL,
                allowed_subzones=None,
                time_budget_s=5.0,
                return_to_field_radius=0.075,
            )
            with ClientRuntime(
                run_name='wf_return_south_ok',
                run_dir=Path(tmp) / 'ok',
                telemetry=tel,
                input_backend=_WalkNorthBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                res_ok = run_patrol(
                    rt,
                    wf_cfg,
                    escape_heading_fn=westfall_plains_escape_heading,
                    escape_bounds_fn=westfall_plains_escape_bounds,
                    lease_type=InstantLease,
                )
            self.assertNotEqual(res_ok['result'], 'outside_patrol_bounds')
            self.assertTrue(any(lg.get('kind') == 'return_to_field' for lg in res_ok['legs']))

            pos[:] = [0.5400, 0.3450]
            with ClientRuntime(
                run_name='wf_return_north_reject',
                run_dir=Path(tmp) / 'north',
                telemetry=tel,
                input_backend=_WalkNorthBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                res_north = run_patrol(
                    rt,
                    wf_cfg,
                    escape_heading_fn=westfall_plains_escape_heading,
                    escape_bounds_fn=westfall_plains_escape_bounds,
                    lease_type=InstantLease,
                )
            self.assertEqual(res_north['result'], 'outside_patrol_bounds')

    def test_rest_until_ready_recovers_from_transient_stale_frame(self):
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        reads = [0]
        waits = [0]

        class _FakeRestRT:
            running = True

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def phase(self, _name):
                pass

            def read(self):
                reads[0] += 1
                if reads[0] == 1:
                    return make_state(seq=1, health=180, max_health=232, power=150)
                if reads[0] == 2:
                    raise RuntimeError('waiting for advancing game frames')
                return make_state(seq=4, health=232, max_health=232, power=320)

            def wait_ready(self, timeout=5.0):
                waits[0] += 1
                return make_state(seq=3, health=210, max_health=232, power=240)

        st = rest_until_ready(_FakeRestRT(), min_hp_pct=90, min_mana=260, timeout=10.0)
        self.assertEqual(waits[0], 1)
        self.assertEqual(st['power'], 320)

        # Persistent transient errors exceeding max_transient_recoveries still propagate.
        class _AlwaysStaleRT(_FakeRestRT):
            def read(self):
                raise RuntimeError('waiting for advancing game frames')

            def wait_ready(self, timeout=5.0):
                waits[0] += 1
                return make_state(seq=3, health=150, max_health=232, power=100)

        with self.assertRaises(RuntimeError):
            rest_until_ready(_AlwaysStaleRT(), min_hp_pct=90, min_mana=260, timeout=10.0, max_transient_recoveries=2)

    def test_westfall_validated_perimeter_reuses_known_edges(self):
        from wowclient.patrol import (
            WESTFALL_EAST_EXTENSION,
            WESTFALL_PLAINS_LOOP,
            WESTFALL_VALIDATED_PERIMETER,
        )
        known = set()
        for route in (WESTFALL_PLAINS_LOOP, WESTFALL_EAST_EXTENSION):
            for a, b in zip(route, route[1:] + route[:1]):
                known.add((a, b))
                known.add((b, a))
        perimeter = WESTFALL_VALIDATED_PERIMETER
        for a, b in zip(perimeter, perimeter[1:] + perimeter[:1]):
            self.assertIn((a, b), known)

    def test_westfall_plains_escape_heading_never_leads_north_into_danger_zone(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.navigation import (
            forward_vector,
            westfall_plains_escape_bounds,
            westfall_plains_escape_heading,
        )
        from wowclient.patrol import WESTFALL_PLAINS_BOX

        # Patrol north bound must align with escape north bound (0.3600).
        self.assertEqual(WESTFALL_PLAINS_BOX[2], 0.3600)

        # Northern high-risk zone (y < 0.36) is excluded from safe escape bounds.
        self.assertFalse(westfall_plains_escape_bounds(
            make_state(pos_x=0.5411, pos_y=0.3352, zone_hash=HASH_ZONE_WESTFALL, subzone_hash=41309)
        ))
        self.assertFalse(westfall_plains_escape_bounds(
            make_state(pos_x=0.5450, pos_y=0.3590, zone_hash=HASH_ZONE_WESTFALL, subzone_hash=41309)
        ))
        self.assertTrue(westfall_plains_escape_bounds(
            make_state(pos_x=0.5453, pos_y=0.4183, zone_hash=HASH_ZONE_WESTFALL, subzone_hash=41309)
        ))

        # Check dense grid inside & outside [0.495, 0.600] x [0.360, 0.480], including
        # the 12-03 incident start (0.5453, 0.4183) and former north-singularity anchors
        # (x=0.506 / 0.586, y in (0.466, 0.480] on odd attempts).
        xs = (0.480, 0.495, 0.505, 0.506, 0.525, 0.5411, 0.5453, 0.560, 0.585, 0.586, 0.600, 0.615)
        ys = (0.3352, 0.360, 0.362, 0.390, 0.4183, 0.435, 0.436, 0.450, 0.466, 0.467, 0.475, 0.480, 0.492)
        for x in xs:
            for y in ys:
                st = make_state(pos_x=x, pos_y=y, zone_hash=HASH_ZONE_WESTFALL, subzone_hash=41309)
                for attempt in range(8):
                    heading = westfall_plains_escape_heading(st, attempt=attempt)
                    dx, dy = forward_vector(heading)
                    self.assertGreaterEqual(
                        dy, -0.05,
                        f'Escape from ({x},{y}) attempt={attempt} headed north (dy={dy:.4f}, h={heading:.4f})',
                    )
                    if y <= 0.435:
                        self.assertGreater(
                            dy, 0.0,
                            f'Escape from ({x},{y}) attempt={attempt} must head south (dy>0), got dy={dy:.4f}',
                        )
                    # Long-distance forward escape ray must never cross north of y=0.360.
                    px, py = x, y
                    for _ in range(120):
                        px += dx * 0.0025
                        py += dy * 0.0025
                        if y >= 0.360:
                            self.assertGreaterEqual(
                                py, 0.360,
                                f'Long escape ray from ({x},{y}) attempt={attempt} crossed into north danger y={py:.4f}',
                            )

    def test_ensure_safe_finish_persists_past_initial_combat_unresolved_and_switches_escape_heading(self):
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_7
        from wowclient.navigation import (
            forward_vector,
            westfall_plains_escape_bounds,
            westfall_plains_escape_heading,
        )

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            pos = [0.5411, 0.3352]  # Started just outside north bound (replays 12-03 incident!)
            facing = [0.0]
            combat = [True]
            menu_open = [False]
            logged_out = [False]
            w_held = [False]
            turn_key = [None]
            nova_casts = [0]
            injected_glitch = [False]
            seq = [10]
            game_ms = [1000]
            escape_headings_seen = []

            menu_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(960, 574),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for rx in range(880, 1040):
                    for rdy in range(-5, 6):
                        px[rx, row_y + rdy] = (180, 20, 20)

            last_heading = [math.pi]

            class FakeBackend:
                def send_key(self, vk, down):
                    if vk == VK_7 and down and combat[0]:
                        nova_casts[0] += 1
                    elif vk == VK_W:
                        w_held[0] = down
                    elif vk in (0x25, 0x27) and not down:
                        facing[0] = last_heading[0]

                def move_mouse_rel(self, dx, dy):
                    (logout_world if menu_open[0] else menu_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if not menu_open[0]:
                            menu_open[0] = True
                        else:
                            logged_out[0] = True

                def modifier_held(self):
                    return False

            def advance(dt):
                now[0] += dt

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent')
                # Inject a transient single-frame decode glitch once mid-drain.
                if combat[0] and seq[0] == 35 and not injected_glitch[0]:
                    injected_glitch[0] = True
                    raise ValueError('live telemetry absent or invalid')
                seq[0] += 1
                game_ms[0] += 120
                now[0] += 0.12
                if w_held[0]:
                    dx, dy = forward_vector(facing[0])
                    pos[0] += dx * 0.015
                    pos[1] += dy * 0.015
                    # Require sustained southward escape across multiple rounds (y >= 0.445) to break combat.
                    if combat[0] and pos[1] >= 0.445 and len(escape_headings_seen) >= 4:
                        combat[0] = False
                if combat[0]:
                    return make_state(
                        sequence=seq[0],
                        game_ms=game_ms[0],
                        health=137,
                        max_health=232,
                        power=520,
                        combat=True,
                        dead=False,
                        speed=7.0 if w_held[0] else 0.0,
                        pos_x=pos[0],
                        pos_y=pos[1],
                        facing=facing[0],
                        zone_hash=HASH_ZONE_WESTFALL,
                        subzone_hash=41309,
                        level=13,
                        target_guid='0xLV14_MOB',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=14,
                        target_health=282,
                        target_max_health=300,
                        target_attacking_player=True,
                        target_distance=5.0,
                        attacker_guid='0xLV14_MOB',
                        attacker_serial=11,
                        attacker_at=game_ms[0],
                    )
                w = logout_world if menu_open[0] else menu_world
                st = w.read(dict(
                    sequence=seq[0],
                    game_ms=game_ms[0],
                    game_menu=menu_open[0],
                    combat=False,
                    dead=False,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    zone_hash=HASH_ZONE_WESTFALL,
                    subzone_hash=41309,
                ))
                now[0] = max(now[0], w.now)
                return st

            def tracked_heading(s, *, attempt=0):
                h = westfall_plains_escape_heading(s, attempt=attempt)
                last_heading[0] = h
                escape_headings_seen.append((attempt, round(h, 3), round(s['pos_y'], 4)))
                return h

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='safe_finish_persist_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=advance,
            ) as rt:
                fin = wowclient.ensure_safe_finish(
                    rt,
                    after='logout',
                    selection_reference=ref_img,
                    action_bar=ActionBarConfig(frost_nova_key=VK_7, fire_blast_key=None),
                    escape_heading_fn=tracked_heading,
                    escape_bounds_fn=westfall_plains_escape_bounds,
                    combat_drain_budget_s=90.0,
                    lease_type=InstantLease,
                )

            self.assertEqual(fin['result'], 'character_selection_confirmed', fin)
            self.assertGreaterEqual(len(escape_headings_seen), 4)
            # Attempts must advance across rounds (rotating safe directions, never abandoning at 3).
            attempts_used = {a for a, _, _ in escape_headings_seen}
            self.assertGreaterEqual(len(attempts_used), 4)
            self.assertGreaterEqual(nova_casts[0], 1)
            self.assertGreaterEqual(pos[1], 0.445)

    def test_ensure_safe_finish_records_player_dead_cleanly_without_logout(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            game_ms = [100]
            reads = [0]

            class FakeBackend:
                def send_key(self, vk, down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                reads[0] += 1
                seq[0] += 1
                game_ms[0] += 60
                dead = reads[0] >= 5
                return make_state(
                    sequence=seq[0],
                    game_ms=game_ms[0],
                    health=0 if dead else 20,
                    max_health=232,
                    combat=not dead,
                    dead=dead,
                    target_guid='0xELITE',
                    target_exists=not dead,
                    target_attackable=not dead,
                    target_level=18,
                    target_health=400,
                    target_max_health=400,
                    attacker_guid='0xELITE',
                    attacker_serial=1,
                    attacker_at=game_ms[0],
                )

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='safe_finish_dead_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                fin = wowclient.ensure_safe_finish(
                    rt,
                    after='logout',
                    selection_reference=Image.new('RGB', (1920, 1080), (40, 50, 60)),
                    lease_type=InstantLease,
                )
            self.assertEqual(fin['result'], 'player_dead', fin)
            self.assertIsNone(fin['logout'])
            self.assertTrue(fin['final']['dead'])

    def test_release_spirit_servo_and_recover_tolerate_transient_capture_failure(self):
        from wowclient.constants import HASH_STATIC_POPUP_BUTTON1, HASH_ZONE_WESTFALL
        from wowclient.recovery import recover_corpse_and_revive, release_spirit_servo

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            bad_frames_left = [2]
            released = [False]
            nudges = [0]
            world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(960, 232),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=HASH_STATIC_POPUP_BUTTON1,
            )

            class FakeBackend:
                def send_key(self, vk, down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    if dx == 0 and dy == -60:
                        nudges[0] += 1
                    world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        released[0] = True

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                if bad_frames_left[0] > 0:
                    bad_frames_left[0] -= 1
                    raise ValueError('live telemetry absent or invalid')
                extra = dict(
                    dead=True,
                    health=1 if released[0] else 0,
                    corpse_exists=released[0],
                    corpse_x=0.5411 if released[0] else 0.0,
                    corpse_y=0.3352 if released[0] else 0.0,
                    pos_x=0.5620 if released[0] else 0.5411,
                    pos_y=0.5150 if released[0] else 0.3352,
                    zone_hash=HASH_ZONE_WESTFALL,
                    subzone_hash=41309,
                    corpse_popup_state=2 if released[0] else 0,
                    corpse_popup_x=750 if released[0] else 0,
                    corpse_popup_y=700 if released[0] else 0,
                )
                st = world.read(extra)
                now[0] = max(now[0], world.now)
                return st

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='release_transient_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rel = release_spirit_servo(rt)
                self.assertEqual(rel['result'], 'released_to_graveyard', rel)
                self.assertGreaterEqual(nudges[0], 1)

                # Now inject another transient capture failure right at recover_corpse_and_revive entry.
                bad_frames_left[0] = 1
                rec = recover_corpse_and_revive(
                    rt,
                    waypoints=(),
                    exit_waypoints=(),
                    expected_zone_hash=HASH_ZONE_WESTFALL,
                    inspect_only=True,
                )
                # Inspect-only after transient capture failure should NOT fail with world_frame_unavailable.
                self.assertNotIn('world_frame_unavailable', rec['result'], rec)

    def test_try_hotkey_nova_failed_event_uses_short_backoff_not_25s_lockout(self):
        from wowclient.constants import EVENT_CAST_FAILED, EVENT_CAST_SUCCEEDED, REASON_NOT_READY, SPELL_FROST_NOVA, VK_7

        now = [100.0]
        keys = []
        bound_bar = ActionBarConfig(frost_nova_key=VK_7)
        tracker = NovaTracker(cooldown_s=25.0)

        # First attempt hits residual server CD (failed_event with error_3): must NOT lock out 25s.
        before1 = make_state(seq=1, combat=True, power=200, event_serial=10)
        failed_after = make_state(
            seq=2,
            combat=True,
            power=200,
            event_serial=11,
            events=[dict(serial=11, kind=EVENT_CAST_FAILED, spell=SPELL_FROST_NOVA, at=200, reason=REASON_NOT_READY)],
        )
        it1 = iter([before1, failed_after])
        res1 = wowclient.try_hotkey_nova(
            before1,
            read=lambda: next(it1, failed_after),
            send=lambda vk, down: keys.append((vk, down)),
            allowed=lambda _s: True,
            tracker=tracker,
            action_bar=bound_bar,
            failed_backoff_s=2.5,
            clock=lambda: now[0],
            sleep=lambda _s: None,
            lease_type=InstantLease,
        )
        self.assertEqual(res1['reason'], 'failed_event')
        self.assertFalse(res1['succeeded'])
        # Inside 2.5s backoff -> not ready yet.
        now[0] += 1.0
        self.assertFalse(tracker.ready(failed_after, now[0], min_mana=55, spell_id=SPELL_FROST_NOVA))
        # After 2.6s (well below 25s CD) -> ready again and succeeds!
        now[0] += 2.0
        self.assertTrue(tracker.ready(failed_after, now[0], min_mana=55, spell_id=SPELL_FROST_NOVA))

        before2 = make_state(seq=3, combat=True, power=200, event_serial=11)
        ok_after = make_state(
            seq=4,
            combat=True,
            power=145,
            event_serial=12,
            events=[dict(serial=12, kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=300, reason=0)],
        )
        it2 = iter([before2, ok_after])
        res2 = wowclient.try_hotkey_nova(
            before2,
            read=lambda: next(it2, ok_after),
            send=lambda vk, down: keys.append((vk, down)),
            allowed=lambda _s: True,
            tracker=tracker,
            action_bar=bound_bar,
            failed_backoff_s=2.5,
            clock=lambda: now[0],
            sleep=lambda _s: None,
            lease_type=InstantLease,
        )
        self.assertTrue(res2['succeeded'])
        # After confirmed success, full 25s cooldown applies.
        now[0] += 10.0
        self.assertFalse(tracker.ready(ok_after, now[0], min_mana=55, spell_id=SPELL_FROST_NOVA))
        now[0] += 16.0
        self.assertTrue(tracker.ready(ok_after, now[0], min_mana=55, spell_id=SPELL_FROST_NOVA))

    def test_retreat_with_nova_stops_early_when_diverging_outside_bounds(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.navigation import forward_vector, westfall_plains_escape_bounds

        class MultiPollLease:
            def __init__(self, send, seconds, press=True):
                self.send = send
                self.seconds = seconds
                self.press = press
                self._polls = 0
                self.expired = self

            def wait(self, _timeout=0.0):
                self._polls += 1
                return self._polls > 60

            def __enter__(self):
                if self.press:
                    self.send(True)
                return self

            def __exit__(self, *_exc):
                self.send(False)

        now = [0.0]
        seq = [1]
        # Start just north of safe box (y=0.350 < 0.360) and force a bad heading due north (0.0).
        pos = [0.545, 0.350]
        facing = [0.0]
        w_held = [False]

        def send(vk, down):
            if vk == VK_W:
                w_held[0] = down
            elif vk in (0x25, 0x27) and not down:
                facing[0] = 0.0

        def read():
            seq[0] += 1
            now[0] += 0.10
            if w_held[0]:
                dx, dy = forward_vector(facing[0])
                pos[0] += dx * 0.0025
                pos[1] += dy * 0.0025
            return make_state(
                seq=seq[0],
                game_ms=seq[0] * 100,
                combat=True,
                dead=False,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=facing[0],
                speed=7.0 if w_held[0] else 0.0,
                zone_hash=HASH_ZONE_WESTFALL,
                subzone_hash=41309,
            )

        started_at = now[0]
        rec = retreat_with_nova(
            read(),
            read=read,
            send=send,
            running=lambda: True,
            heading_fn=lambda _s: 0.0,  # Pure north: diverges away from safe box!
            in_bounds=westfall_plains_escape_bounds,
            allow_nova=False,
            max_run_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=MultiPollLease,
        )
        self.assertIn('boundary_stop', rec, rec)
        self.assertEqual(rec.get('boundary_stop_reason'), 'oob_diverging', rec)
        # Must stop rapidly (2 diverging ticks) instead of running 4-8s deeper into danger.
        self.assertLess(now[0] - started_at, 1.5)
        self.assertGreater(pos[1], 0.340)

    def test_ensure_safe_finish_drains_live_combat_regardless_of_logout_error_code_and_retries_final_logout(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            game_ms = [1000]
            combat = [False]
            logout_calls = [0]
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))

            class FakeBackend:
                def send_key(self, vk, down):
                    if vk == VK_W and down:
                        combat[0] = False

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                seq[0] += 1
                game_ms[0] += 100
                now[0] += 0.1
                return make_state(
                    sequence=seq[0],
                    game_ms=game_ms[0],
                    combat=combat[0],
                    dead=False,
                    health=180,
                    max_health=232,
                    power=400,
                    facing=math.pi,
                )

            def fake_logout(rt, **kwargs):
                logout_calls[0] += 1
                if logout_calls[0] <= 3:
                    # Simulate non-whitelist error code while player is alive and in combat!
                    combat[0] = True
                    frame = decode_fake(None)
                    rt.telemetry.latest = frame
                    code = 'menu_button_focus_lost_before_click' if logout_calls[0] == 1 else 'logout_interrupted_by_combat_or_death'
                    return dict(result=code, last_world_frame=frame, ambushes=[])
                # 4th call (final logout after 3rd drain clears combat) must execute and succeed!
                return dict(result='character_selection_confirmed', last_world_frame=rt.latest, ambushes=[])

            def fake_drain(rt, **kwargs):
                combat[0] = False
                st = decode_fake(None)
                return st, [dict(origin='safe_finish_round_1', actions=['retreat'], xp_gain=0, state=st)]

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='safe_finish_non_whitelist_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with mock.patch('wowclient.recovery.logout_via_menu', side_effect=fake_logout), \
                        mock.patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain):
                    fin = wowclient.ensure_safe_finish(
                        rt,
                        after='logout',
                        selection_reference=ref_img,
                        lease_type=InstantLease,
                    )

            self.assertEqual(fin['result'], 'character_selection_confirmed', fin)
            self.assertEqual(logout_calls[0], 4)
            self.assertEqual(len(fin['ambushes']), 3)

    def test_logout_via_menu_and_safe_finish_tolerate_transient_capture_errors(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            game_ms = [1000]
            menu_open = [False]
            logged_out = [False]
            menu_wait_glitches = [2]
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for rx in range(880, 1040):
                    for rdy in range(-5, 6):
                        px[rx, row_y + rdy] = (180, 20, 20)

            menu_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(960, 574),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )

            class FakeBackend:
                def send_key(self, vk, down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    (logout_world if menu_open[0] else menu_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if not menu_open[0]:
                            menu_open[0] = True
                        else:
                            logged_out[0] = True

                def modifier_held(self):
                    return False

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent')
                # Inject 2 transient capture errors right while waiting for GameMenu to open!
                if menu_open[0] and menu_wait_glitches[0] > 0:
                    menu_wait_glitches[0] -= 1
                    raise ValueError('live telemetry absent or invalid')
                seq[0] += 1
                game_ms[0] += 100
                now[0] += 0.1
                w = logout_world if menu_open[0] else menu_world
                st = w.read(dict(
                    sequence=seq[0],
                    game_ms=game_ms[0],
                    game_menu=menu_open[0],
                    combat=False,
                    dead=False,
                ))
                now[0] = max(now[0], w.now)
                return st

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='logout_transient_menu_wait_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                # Also verify ensure_safe_finish catches a transient RuntimeError from logout_via_menu once.
                real_logout = wowclient.recovery.logout_via_menu
                raised_once = [False]

                def flaky_logout(*args, **kwargs):
                    if not raised_once[0]:
                        raised_once[0] = True
                        raise RuntimeError('capture interrupted')
                    return real_logout(*args, **kwargs)

                with mock.patch('wowclient.recovery.logout_via_menu', side_effect=flaky_logout):
                    fin = wowclient.ensure_safe_finish(
                        rt,
                        after='logout',
                        selection_reference=ref_img,
                        lease_type=InstantLease,
                    )

            self.assertEqual(fin['result'], 'character_selection_confirmed', fin)
            self.assertEqual(menu_wait_glitches[0], 0)
            self.assertTrue(raised_once[0])

    def test_release_and_accept_corpse_popup_servo_transient_and_unavailable_handling(self):
        from wowclient.recovery import accept_corpse_popup_servo, release_spirit_servo

        # Part 1: release_spirit_servo returns structured release_telemetry_unavailable when frames stay absent.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]

            class DummyBackend:
                def send_key(self, vk, down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            tel_bad = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _im: (_ for _ in ()).throw(ValueError('live telemetry absent or invalid')),
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='release_unavail_test',
                run_dir=Path(tmp) / 'run1',
                telemetry=tel_bad,
                input_backend=DummyBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rel = release_spirit_servo(rt, read_timeout=0.5, max_transient_capture_failures=2)
                self.assertEqual(rel['result'], 'release_telemetry_unavailable', rel)
                acc = accept_corpse_popup_servo(rt, max_transient_capture_failures=2)
                self.assertEqual(acc['result'], 'accept_telemetry_unavailable', acc)

        # Part 2: accept_corpse_popup_servo tolerates transient capture failures right at entry and mid-aim.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            entry_bad = [2]
            accepted = [False]
            nudges = [0]
            world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=(700, 560),
                gain=(1.5, -1.5),
                focus_field='corpse_popup_focused',
                focus_hash=True,
            )

            class FakeBackend:
                def send_key(self, vk, down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    if dx == 0 and dy == -60:
                        nudges[0] += 1
                    world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        accepted[0] = True

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                if entry_bad[0] > 0:
                    entry_bad[0] -= 1
                    raise ValueError('live telemetry absent or invalid')
                st = world.read(dict(
                    dead=not accepted[0],
                    health=116 if accepted[0] else 1,
                    corpse_exists=not accepted[0],
                    corpse_popup_state=0 if accepted[0] else 2,
                    corpse_popup_x=0 if accepted[0] else 700,
                    corpse_popup_y=0 if accepted[0] else 560,
                ))
                now[0] = max(now[0], world.now)
                return st

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='accept_transient_test',
                run_dir=Path(tmp) / 'run2',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rec = accept_corpse_popup_servo(rt)
                self.assertEqual(rec['result'], 'resurrected', rec)
                self.assertTrue(rec['submitted'])
                self.assertGreaterEqual(nudges[0], 1)


class VendorSellJunkTests(unittest.TestCase):
    def test_is_sellable_junk_item_policy(self):
        from wowclient.town import (
            ITEM_FLAG_BOUND,
            ITEM_FLAG_CONSUMABLE,
            ITEM_FLAG_EQUIPPED,
            ITEM_FLAG_LOCKED,
            ITEM_FLAG_QUEST,
            ITEM_FLAG_READABLE,
            is_sellable_junk_item,
        )

        base = dict(
            bag=0,
            slot=3,
            item_id=3299,
            quality=0,
            count=4,
            unit_sell_price=48,
            flags=0,
        )
        ok, reason = is_sellable_junk_item(base)
        self.assertTrue(ok, reason)
        self.assertEqual(reason, 'eligible_poor_junk')

        # Non-grey qualities (white/green/blue/epic/None) strictly protected.
        for q in (1, 2, 3, 4, None):
            ok, reason = is_sellable_junk_item({**base, 'quality': q})
            self.assertFalse(ok)
            self.assertIn('quality_', reason)

        # Quest, bound, consumable/food/water, conjured, equipped, locked, readable.
        for patch, expected in (
            ({'is_quest': True}, 'quest_item'),
            ({'flags': ITEM_FLAG_QUEST}, 'quest_item'),
            ({'is_bound': True}, 'bound_or_conjured_item'),
            ({'flags': ITEM_FLAG_BOUND}, 'bound_or_conjured_item'),
            ({'is_consumable': True}, 'consumable_food_water'),
            ({'flags': ITEM_FLAG_CONSUMABLE}, 'consumable_food_water'),
            ({'is_conjured': True}, 'conjured_item'),
            ({'is_equipped': True}, 'equipped_item'),
            ({'flags': ITEM_FLAG_EQUIPPED}, 'equipped_item'),
            ({'locked': True}, 'locked_item'),
            ({'flags': ITEM_FLAG_LOCKED}, 'locked_item'),
            ({'readable': True}, 'readable_item'),
            ({'flags': ITEM_FLAG_READABLE}, 'readable_item'),
            ({'item_id': 6948}, 'protected_item_id'),   # Hearthstone
            ({'item_id': 5350}, 'protected_item_id'),   # Conjured Water
            ({'item_id': 5349}, 'protected_item_id'),   # Conjured Food
            ({'unit_sell_price': 0}, 'zero_sell_price'),
            ({'count': 0}, 'empty_stack'),
            ({'bag': -1}, 'invalid_bag_slot'),
        ):
            ok, reason = is_sellable_junk_item({**base, **patch})
            self.assertFalse(ok, f'expected reject for {patch}')
            self.assertEqual(reason, expected)

        # Custom caller whitelist also respected.
        ok, reason = is_sellable_junk_item(base, protected_item_ids=frozenset({3299}))
        self.assertFalse(ok)
        self.assertEqual(reason, 'protected_item_id')

    def test_town_ro_strip_roundtrip_and_corruption_rejection(self):
        from client_live_state import decode as decode_live
        from wowclient.town import (
            RO_STRIP_KIND_BAG_PAGE,
            RO_STRIP_KIND_MERCHANT_STATUS,
            decode_town_strip_image,
            encode_town_strip_bytes,
        )

        def render_strip_image(raw_bytes, *, x0=420, y0=12, pitch=10.24):
            img = Image.new('RGB', (1920, 1080), (25, 30, 35))
            px = img.load()
            cells = [(0, 255, 255), (255, 255, 0), (255, 0, 0)]
            cells.extend((b, b, b) for b in raw_bytes)
            cells.append((0, 255, 255))
            for idx, color in enumerate(cells):
                lo = int(round(x0 + idx * pitch))
                hi = int(round(x0 + (idx + 1) * pitch))
                for yy in range(y0, y0 + 10):
                    for xx in range(lo, hi):
                        if 0 <= xx < 1920:
                            px[xx, yy] = color
            return img

        payload = bytes([1, 1, 137, 0, 0, 0, 0x01, 16, 16, 16, 16, 16])
        raw = encode_town_strip_bytes(RO_STRIP_KIND_MERCHANT_STATUS, 7, payload)
        img = render_strip_image(raw)
        kind, seq, out = decode_town_strip_image(img)
        self.assertEqual((kind, seq, out), (RO_STRIP_KIND_MERCHANT_STATUS, 7, payload))

        # Must never be confused with WowProbeLive v19 strip.
        with self.assertRaises(ValueError):
            decode_live(img)

        # Corrupted byte must fail checksum.
        bad = bytearray(raw)
        bad[5] ^= 0xFF
        bad_img = render_strip_image(bytes(bad))
        with self.assertRaises(ValueError):
            decode_town_strip_image(bad_img)

        # Variable-length bag page roundtrip.
        page_payload = bytes([2, 1, 0, 1, 4, 3]) + (1200).to_bytes(2, 'little') + (240).to_bytes(2, 'little')
        raw2 = encode_town_strip_bytes(RO_STRIP_KIND_BAG_PAGE, 19, page_payload)
        k2, s2, out2 = decode_town_strip_image(render_strip_image(raw2, x0=512, y0=16, pitch=8.0))
        self.assertEqual((k2, s2, out2), (RO_STRIP_KIND_BAG_PAGE, 19, page_payload))

    def test_read_only_lua_commands_length_safety_and_cli_parse(self):
        import re
        from probe_wotlk_static_check import FORBIDDEN
        from wowclient.cli import build_parser
        from wowclient.cursor import TELEMETRY_STRIP_AVOID_Y
        from wowclient.town import (
            QUARTERMASTER_LEWIS_SCAN_POINTS,
            THARYNN_SCAN_POINTS,
            WILLIAM_MACGREGOR_SCAN_POINTS,
            ReadOnlyLuaMerchantScanner,
        )

        cmds = [
            *ReadOnlyLuaMerchantScanner.SETUP_COMMANDS,
            ReadOnlyLuaMerchantScanner.TEARDOWN_COMMAND,
            ReadOnlyLuaMerchantScanner.merchant_status_command(250),
            ReadOnlyLuaMerchantScanner.bag_bar_command(250),
            ReadOnlyLuaMerchantScanner.scan_bag_command(4, 16, 250),
        ]
        for cmd in cmds:
            self.assertLessEqual(len(cmd), 245, f'chat command too long ({len(cmd)}): {cmd}')
            for pat in FORBIDDEN:
                self.assertIsNone(re.search(pat, cmd), f'forbidden API {pat} in {cmd}')

        lo, hi = TELEMETRY_STRIP_AVOID_Y
        for pt in (*QUARTERMASTER_LEWIS_SCAN_POINTS, *THARYNN_SCAN_POINTS, *WILLIAM_MACGREGOR_SCAN_POINTS):
            _, ry = screen_to_raw_ui(*pt)
            self.assertFalse(lo <= ry <= hi, f'scan point {pt} -> raw_y={ry:.1f} inside strip {(lo, hi)}')

        parser = build_parser()
        a = parser.parse_args([
            'sell-junk', '--enter-first', '--merchant', 'lewis',
            '--no-repair', '--max-sales', '20', '--budget', '90',
        ])
        self.assertEqual(a.command, 'sell-junk')
        self.assertTrue(a.enter_first)
        self.assertEqual(a.merchant, 'lewis')
        self.assertTrue(a.no_repair)
        self.assertEqual(a.max_sales, 20)
        self.assertEqual(a.budget, 90.0)
        self.assertEqual(a.after, 'logout')

    def _make_vendor_harness(self, tmp, *, items_by_bag, repair_cost=137,
                             merchant_shown=True, open_bags_mask=1,
                             money_start=95953, bags_start=48,
                             fail_sell_slots=(), close_after_sales=None,
                             combat=False, dead=False):
        from client_live_state import name_hash
        from wowclient.cursor import uiparent_to_raw_ui
        from wowclient.town import (
            BAG_BAR_BUTTON_NAMES,
            UIPARENT_MERCHANT_CLOSE,
            UIPARENT_MERCHANT_REPAIR_ALL,
        )

        now = [0.0]
        seq = [1]
        money = [money_start]
        bag_count = [bags_start]
        open_mask = [open_bags_mask]
        merchant_open = [merchant_shown]
        rep_cost = [repair_cost]
        chat_open = [False]
        teardown_called = [0]
        sales_count = [0]
        clicked_buttons = []

        # Button registry: name -> raw_xy
        bag_bar_coords = {
            0: (1320.0, 42.0),
            1: (1285.0, 42.0),
            2: (1250.0, 42.0),
            3: (1215.0, 42.0),
            4: (1180.0, 42.0),
        }
        close_xy = (1345.0, 250.0)
        rep_raw = uiparent_to_raw_ui(*UIPARENT_MERCHANT_REPAIR_ALL, {'ui_height': 843})
        mclose_raw = uiparent_to_raw_ui(*UIPARENT_MERCHANT_CLOSE, {'ui_height': 843})

        cursor = [600.0, 500.0]
        # Track active buttons dynamically based on open bag.
        bag_items_mut = {b: [dict(it) for it in lst] for b, lst in items_by_bag.items()}

        def current_buttons():
            btns = {}
            for b, xy_pt in bag_bar_coords.items():
                btns[BAG_BAR_BUTTON_NAMES[b]] = xy_pt
            if merchant_open[0]:
                btns['MerchantRepairAllButton'] = rep_raw
                btns['MerchantFrameCloseButton'] = mclose_raw
            for b in range(5):
                if open_mask[0] & (1 << b):
                    btns['ContainerFrame1CloseButton'] = close_xy
                    for it in bag_items_mut.get(b, ()):
                        if it.get('raw_x') and it.get('item_idx'):
                            btns[f"ContainerFrame1Item{it['item_idx']}"] = (float(it['raw_x']), float(it['raw_y']))
            return btns

        def focused_button_name():
            for bname, (bx, by) in current_buttons().items():
                if abs(cursor[0] - bx) <= 8.0 and abs(cursor[1] - by) <= 8.0:
                    return bname
            return 'WorldFrame'

        class MockBackend:
            def send_key(self, vk, down):
                if vk == 0x0D and not down:
                    chat_open[0] = not chat_open[0]

            def type_text(self, _text, **_kw):
                pass

            def move_mouse_rel(self, dx, dy):
                cursor[0] = max(0.0, min(1365.0, cursor[0] + dx * 1.5))
                cursor[1] = max(0.0, min(768.0, cursor[1] - dy * 1.5))

            def mouse_button(self, btn, down):
                if down:
                    return
                bname = focused_button_name()
                clicked_buttons.append((btn, bname))
                if btn == 'left':
                    if bname in BAG_BAR_BUTTON_NAMES:
                        b_idx = BAG_BAR_BUTTON_NAMES.index(bname)
                        open_mask[0] ^= (1 << b_idx)
                    elif bname == 'ContainerFrame1CloseButton':
                        open_mask[0] = 0
                    elif bname == 'MerchantRepairAllButton' and merchant_open[0]:
                        money[0] -= rep_cost[0]
                        rep_cost[0] = 0
                    elif bname == 'MerchantFrameCloseButton':
                        merchant_open[0] = False
                elif btn == 'right' and bname.startswith('ContainerFrame1Item') and merchant_open[0]:
                    i_idx = int(bname.replace('ContainerFrame1Item', ''))
                    for b in range(5):
                        if not (open_mask[0] & (1 << b)):
                            continue
                        for it in list(bag_items_mut.get(b, ())):
                            if it.get('item_idx') == i_idx:
                                if (b, it['slot']) not in fail_sell_slots:
                                    money[0] += int(it['unit_sell_price']) * int(it['count'])
                                    bag_count[0] -= 1
                                    bag_items_mut[b].remove(it)
                                    sales_count[0] += 1
                                    if close_after_sales is not None and sales_count[0] >= close_after_sales:
                                        merchant_open[0] = False
                                break

            def modifier_held(self):
                return False

        class FakeScanner:
            def setup(self):
                return dict(ok=True, commands=0)

            def teardown(self):
                teardown_called[0] += 1

            def read_merchant_status(self):
                return dict(
                    merchant_shown=merchant_open[0],
                    can_repair=True,
                    repair_cost=rep_cost[0],
                    open_bags_mask=open_mask[0],
                    bag_slots=[16, 16, 16, 16, 16],
                )

            def read_bag_bar_coords(self):
                return dict(bag_bar_coords)

            def scan_bag(self, bag_idx):
                is_open = bool(open_mask[0] & (1 << bag_idx))
                out = []
                for it in bag_items_mut.get(bag_idx, ()):
                    entry = dict(it)
                    entry['frame_idx'] = 1 if is_open else 0
                    out.append(entry)
                return dict(
                    bag=bag_idx,
                    frame_idx=1 if is_open else 0,
                    close_xy=close_xy if is_open else (0, 0),
                    total_non_empty=len(out) + 2,
                    non_grey_count=2,
                    items=out,
                )

        def decode_fake(_im):
            seq[0] += 1
            now[0] += 0.1
            bname = focused_button_name()
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000) + 1000,
                combat=combat,
                dead=dead,
                money=money[0],
                bag_items=bag_count[0],
                ui_height=843,
                ui_cursor_x=int(round(cursor[0])),
                ui_cursor_y=int(round(cursor[1])),
                mouse_focus_hash=name_hash(bname),
                chat_open=chat_open[0],
            )

        tel = TelemetryReader(
            capture=lambda: Image.new('RGB', (16, 16), (10, 10, 10)),
            display_check=lambda: dict(ready=True),
            decode_fn=decode_fake,
            clock=lambda: now[0],
        )
        rt = ClientRuntime(
            run_name='sell_junk_test',
            run_dir=Path(tmp) / 'run',
            telemetry=tel,
            input_backend=MockBackend(),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        return rt, FakeScanner(), clicked_buttons, teardown_called

    def test_vendor_sell_junk_sells_only_grey_verifies_money_bags_and_repairs(self):
        from wowclient.town import ITEM_FLAG_BOUND, ITEM_FLAG_QUEST, vendor_sell_junk

        items_by_bag = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=3299, quality=0, count=2, unit_sell_price=48, flags=0),
                dict(bag=0, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=6948, quality=1, count=1, unit_sell_price=0, flags=0),
                dict(bag=0, slot=4, item_idx=13, raw_x=1310, raw_y=210, item_id=9571, quality=0, count=1, unit_sell_price=5, flags=ITEM_FLAG_QUEST),
                dict(bag=0, slot=5, item_idx=12, raw_x=1205, raw_y=170, item_id=2288, quality=0, count=10, unit_sell_price=1, flags=0, is_consumable=True),
            ],
            1: [
                dict(bag=1, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=3300, quality=0, count=5, unit_sell_price=9, flags=0),
                dict(bag=1, slot=4, item_idx=13, raw_x=1310, raw_y=210, item_id=4111, quality=2, count=1, unit_sell_price=250, flags=0),
                dict(bag=1, slot=6, item_idx=11, raw_x=1240, raw_y=170, item_id=4112, quality=0, count=1, unit_sell_price=12, flags=ITEM_FLAG_BOUND),
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, clicked, teardown_called = self._make_vendor_harness(
                tmp, items_by_bag=items_by_bag, repair_cost=137, money_start=95953, bags_start=48,
            )
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner)

            self.assertEqual(rec['result'], 'sold_junk', rec)
            self.assertEqual(len(rec['sold']), 2)
            self.assertEqual([s['item_id'] for s in rec['sold']], [3299, 3300])
            self.assertTrue(all(s['verified'] == 'money_and_bag' for s in rec['sold']))
            # 2*48 + 5*9 = 141 copper earned; 2 bag slots freed (48 -> 46).
            self.assertEqual(rec['sell_money_delta'], 141)
            self.assertEqual(rec['sell_bag_delta'], 2)
            self.assertEqual(rec['bag_items_after_sell'], 46)
            # Protected items were skipped, never right-clicked.
            skipped_ids = {s['item_id'] for s in rec['skipped']}
            self.assertTrue({6948, 9571, 2288, 4111, 4112}.issubset(skipped_ids))
            right_clicks = [b for btn, b in clicked if btn == 'right']
            self.assertEqual(right_clicks, ['ContainerFrame1Item15', 'ContainerFrame1Item14'])
            # Repair-all executed after sell (-137c) and merchant closed.
            self.assertTrue(rec['repair']['ok'])
            self.assertEqual(rec['repair_cost_delta'], 137)
            self.assertEqual(rec['money_after_repair'], 95953 + 141 - 137)
            self.assertTrue(rec['close']['ok'])
            self.assertEqual(teardown_called[0], 1)

    def test_vendor_sell_junk_bounded_retries_max_sales_and_budget(self):
        from wowclient.town import vendor_sell_junk

        # 1) Stuck slot with 0 money/bag delta must retry boundedly and return sell_failed.
        stuck_items = {
            0: [dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=3299, quality=0, count=1, unit_sell_price=48, flags=0)],
        }
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, clicked, _ = self._make_vendor_harness(
                tmp, items_by_bag=stuck_items, fail_sell_slots={(0, 2)}, repair_cost=0,
            )
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner, max_slot_retries=2, confirm_timeout_s=0.3)
            self.assertEqual(rec['result'], 'sell_failed', rec)
            self.assertEqual(len(rec['sold']), 0)
            self.assertEqual(len(rec['failed_slots']), 1)
            self.assertEqual(rec['failed_slots'][0]['reason'], 'no_money_or_bag_delta')
            right_clicks = [b for btn, b in clicked if btn == 'right']
            self.assertEqual(len(right_clicks), 2)

        # 2) max_sales=1 caps sales cleanly.
        multi_items = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=3299, quality=0, count=1, unit_sell_price=10, flags=0),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=3300, quality=0, count=1, unit_sell_price=20, flags=0),
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, _clicked, _ = self._make_vendor_harness(tmp, items_by_bag=multi_items, repair_cost=0)
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner, max_sales=1)
            self.assertEqual(rec['result'], 'partial_max_sales_reached', rec)
            self.assertEqual(len(rec['sold']), 1)
            self.assertEqual(rec['sell_money_delta'], 10)

        # 3) Tiny budget stops cleanly without infinite loop.
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, _clicked, _ = self._make_vendor_harness(tmp, items_by_bag=multi_items, repair_cost=0)
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner, budget_s=0.05)
            self.assertIn(rec['result'], ('budget_exhausted', 'partial_budget_exhausted'), rec)

    def test_vendor_sell_junk_structured_failures_and_no_junk(self):
        from wowclient.town import vendor_sell_junk

        # 1) Merchant not open -> structured failure, zero bag clicks.
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, clicked, teardown_called = self._make_vendor_harness(
                tmp, items_by_bag={}, merchant_shown=False,
            )
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner)
            self.assertEqual(rec['result'], 'merchant_not_open')
            self.assertEqual(clicked, [])
            self.assertEqual(teardown_called[0], 1)

        # 2) Combat / dead -> unsafe_state immediately.
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, clicked, _ = self._make_vendor_harness(tmp, items_by_bag={}, combat=True)
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner)
            self.assertEqual(rec['result'], 'unsafe_state')
            self.assertEqual(clicked, [])

        # 3) No grey junk -> clean no_junk_found, zero right-clicks.
        only_protected = {
            0: [dict(bag=0, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=6948, quality=1, count=1, unit_sell_price=0, flags=0)],
        }
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, clicked, teardown_called = self._make_vendor_harness(
                tmp, items_by_bag=only_protected, repair_cost=0,
            )
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner)
            self.assertEqual(rec['result'], 'no_junk_found', rec)
            self.assertEqual([b for btn, b in clicked if btn == 'right'], [])
            self.assertEqual(teardown_called[0], 1)

        # 4) Merchant closes mid-sell -> stops cleanly without infinite retry.
        two_items = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=3299, quality=0, count=1, unit_sell_price=10, flags=0),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=3300, quality=0, count=1, unit_sell_price=20, flags=0),
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            rt, scanner, _clicked, teardown_called = self._make_vendor_harness(
                tmp, items_by_bag=two_items, close_after_sales=1, repair_cost=0,
            )
            with rt:
                rt.wait_ready(allow_ui_open=True)
                rec = vendor_sell_junk(rt, already_open=True, scanner=scanner, confirm_timeout_s=0.3)
            self.assertEqual(rec['result'], 'merchant_closed_mid_sell', rec)
            self.assertEqual(len(rec['sold']), 1)
            self.assertEqual(teardown_called[0], 1)

    def test_read_only_lua_scanner_binary_unpack_and_pagination(self):
        from wowclient.town import (
            ITEM_FLAG_BOUND,
            RO_STRIP_KIND_BAG_BAR,
            RO_STRIP_KIND_BAG_PAGE,
            RO_STRIP_KIND_MERCHANT_STATUS,
            ReadOnlyLuaMerchantScanner,
        )

        # Build exact binary payloads matching the Lua _WP/_WSB packers.
        status_payload = (
            bytes([1, 1])
            + (245).to_bytes(4, 'little')
            + bytes([0x03, 16, 16, 16, 16, 16])
        )
        bar_payload = b''.join(
            x.to_bytes(2, 'little') + y.to_bytes(2, 'little')
            for x, y in ((1320, 40), (1285, 40), (1250, 40), (1215, 40), (1180, 40))
        )

        def pack_item(slot, ii, rx, ry, item_id, cnt, val, q, fl):
            return (
                bytes([slot, ii])
                + rx.to_bytes(2, 'little')
                + ry.to_bytes(2, 'little')
                + item_id.to_bytes(4, 'little')
                + bytes([cnt])
                + val.to_bytes(4, 'little')
                + bytes([q, fl])
            )

        page1 = (
            bytes([2, 1, 5, 1, 3, 2])
            + (1340).to_bytes(2, 'little')
            + (255).to_bytes(2, 'little')
            + pack_item(3, 14, 1260, 210, 3299, 4, 48, 0, 0)
        )
        page2 = (
            bytes([2, 1, 0, 1, 2, 1])
            + (1340).to_bytes(2, 'little')
            + (255).to_bytes(2, 'little')
            + pack_item(8, 9, 1295, 175, 4112, 1, 15, 0, ITEM_FLAG_BOUND)
        )

        responses = iter([
            (RO_STRIP_KIND_MERCHANT_STATUS, 1, status_payload),
            (RO_STRIP_KIND_BAG_BAR, 2, bar_payload),
            (RO_STRIP_KIND_BAG_PAGE, 3, page1),
            (RO_STRIP_KIND_BAG_PAGE, 4, page2),
        ])
        current_resp = [None]
        chat_open = [False]
        now = [0.0]
        seq = [1]

        class StubBackend:
            def __init__(self):
                self.buf = []

            def send_key(self, vk, down):
                if vk == 0x0D and not down:
                    if chat_open[0]:
                        line = ''.join(self.buf)
                        self.buf.clear()
                        if ('_WD(' in line) or line.startswith('/run _WSB('):
                            current_resp[0] = next(responses)
                    chat_open[0] = not chat_open[0]

            def type_text(self, text, **_kw):
                self.buf.append(text)

            def move_mouse_rel(self, _dx, _dy):
                pass

            def modifier_held(self):
                return False

        def decode_fake(_im):
            seq[0] += 1
            now[0] += 0.1
            return make_state(seq=seq[0], game_ms=int(now[0] * 1000) + 1000, chat_open=chat_open[0])

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (16, 16), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='scanner_unpack_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=StubBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rt.wait_ready(allow_ui_open=True)
                sc = ReadOnlyLuaMerchantScanner(rt, decode_strip=lambda _im: current_resp[0])
                sc._installed = True
                st = sc.read_merchant_status()
                self.assertTrue(st['merchant_shown'])
                self.assertTrue(st['can_repair'])
                self.assertEqual(st['repair_cost'], 245)
                self.assertEqual(st['open_bags_mask'], 3)
                self.assertEqual(st['bag_slots'], [16, 16, 16, 16, 16])

                bar = sc.read_bag_bar_coords()
                self.assertEqual(bar[0], (1320, 40))
                self.assertEqual(bar[4], (1180, 40))

                bag_res = sc.scan_bag(2)
                self.assertEqual(bag_res['frame_idx'], 1)
                self.assertEqual(bag_res['close_xy'], (1340, 255))
                self.assertEqual(bag_res['total_non_empty'], 5)
                self.assertEqual(bag_res['non_grey_count'], 3)
                self.assertEqual(len(bag_res['items']), 2)
                self.assertEqual(bag_res['items'][0]['item_id'], 3299)
                self.assertEqual(bag_res['items'][0]['unit_sell_price'], 48)
                self.assertFalse(bag_res['items'][0]['is_bound'])
                self.assertEqual(bag_res['items'][1]['item_id'], 4112)
                self.assertTrue(bag_res['items'][1]['is_bound'])


class CombatRotationBuffsAndConjureTests(unittest.TestCase):
    def test_fire_blast_waits_for_three_fireballs_before_casting(self):
        from wowclient.constants import SPELL_FIRE_BLAST, VK_8

        now = [0.0]
        seq = [1]
        ev_serial = [10]
        target_hp = [273]
        combat = [True]
        events = []
        keys = []
        fireballs = [0]

        def send(vk, down):
            if not down:
                return
            keys.append(vk)
            ev_serial[0] += 1
            if vk == VK_F6:
                fireballs[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FIREBALL, at=seq[0] * 100, reason=0))
                target_hp[0] = max(1, target_hp[0] - 80)
            elif vk == VK_8:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=seq[0] * 100, reason=0))
                target_hp[0] = 0
                combat[0] = False

        def read():
            seq[0] += 1
            now[0] += 0.35
            dead_t = target_hp[0] <= 0
            return make_state(
                seq=seq[0],
                combat=combat[0],
                target_guid='0xMOB_L13',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_health=target_hp[0],
                target_max_health=273,
                target_attacking_player=combat[0],
                spell_range=1,
                power=450,
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        from wowclient.wand_finisher import WandFinisherConfig

        res = engage_single_target(
            read(),
            '0xMOB_L13',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=ActionBarConfig(),
            wand_finisher_config=WandFinisherConfig(enabled=False),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        # Default ActionBarConfig requires 3 Fireballs before weaving Fire Blast.
        self.assertEqual(keys[:4], [VK_F6, VK_F6, VK_F6, VK_8])
        fb_records = [c for c in res.casts if c.get('spell') == 'fire_blast']
        self.assertEqual(len(fb_records), 1)
        self.assertEqual(fb_records[0]['result'], 'succeeded')

    def test_retreat_with_nova_waits_for_melee_hit_before_casting_nova(self):
        now = [0.0]
        seq = [10]
        keys = []
        facing = [0.0]
        combat = [True]
        hp = [232]
        nova_cast = [False]
        ev_serial = [10]
        ticks = [0]

        def send(vk, down):
            keys.append((vk, down))
            if vk == VK_7 and down:
                nova_cast[0] = True
                ev_serial[0] += 1
                combat[0] = False
            if vk in (0x25, 0x27) and not down:
                facing[0] = math.pi

        def read():
            seq[0] += 1
            now[0] += 0.35
            ticks[0] += 1
            # Mob catches up and deals melee damage only AFTER we start running (W).
            if any(vk == VK_W and down for vk, down in keys) and hp[0] == 232:
                hp[0] = 200
            evs = [dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=seq[0] * 100, reason=0)] if nova_cast[0] else []
            return make_state(
                seq=seq[0],
                health=hp[0],
                max_health=232,
                combat=combat[0],
                facing=facing[0],
                speed=0.0,
                target_distance=25.0 if hp[0] == 232 else 5.0,
                event_serial=ev_serial[0],
                events=evs,
            )

        rec = retreat_with_nova(
            read(),
            read=read,
            send=send,
            running=lambda: True,
            allow_nova=True,
            action_bar=ActionBarConfig(frost_nova_key=VK_7),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        # No pre-turn whiff when target is 25yd away and no damage taken yet.
        self.assertIsNone(rec['nova'])
        # Reactive moving_nova fired immediately once melee hit dropped HP (232 -> 200).
        self.assertIsNotNone(rec.get('moving_nova'))
        self.assertTrue(rec['moving_nova']['succeeded'])
        vk_order = [vk for vk, down in keys if down]
        self.assertLess(vk_order.index(VK_W), vk_order.index(VK_7))

    def test_ensure_arcane_intellect_casts_hotkey_4_and_bitmask_decodes(self):
        from client_live_state import V19_OFFSETS, _base_state
        from wowclient.combat import ensure_arcane_intellect
        from wowclient.constants import SPELL_ARCANE_INTELLECT, VK_4

        # Verify v19 1-byte buff bitmask decoding: bit0=frost_armor, bit1=arcane_intellect.
        buf = bytearray(194)
        off = V19_OFFSETS['frost_armor'][0]
        for byte_val, exp_fa, exp_ai in ((0, False, False), (1, True, False), (2, False, True), (3, True, True)):
            buf[off] = byte_val
            st = _base_state(bytes(buf), V19_OFFSETS)
            self.assertEqual(st['frost_armor'], exp_fa)
            self.assertEqual(st['arcane_intellect'], exp_ai)

        # Already active -> no key sent.
        already = make_state(known_spells=(168, SPELL_ARCANE_INTELLECT), arcane_intellect=True, power=400)
        keys = []
        res_skip = ensure_arcane_intellect(
            already,
            read=lambda: already,
            send=lambda vk, d: keys.append((vk, d)),
            allowed=lambda _s: True,
            lease_type=InstantLease,
        )
        self.assertTrue(res_skip['succeeded'])
        self.assertFalse(res_skip['submitted'])
        self.assertEqual(keys, [])

        # Missing -> taps VK_F3 (Bar 2 Arcane Intellect) and confirms spell 1459.
        now = [0.0]
        ev_serial = [5]
        cast_done = [False]

        def send(vk, down):
            keys.append((vk, down))
            if vk == VK_F3 and down:
                cast_done[0] = True
                ev_serial[0] += 1

        def read():
            now[0] += 0.05
            evs = [dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_ARCANE_INTELLECT, at=100, reason=0)] if cast_done[0] else []
            return make_state(
                known_spells=(168, SPELL_ARCANE_INTELLECT),
                arcane_intellect=cast_done[0],
                power=400,
                event_serial=ev_serial[0],
                events=evs,
            )

        res_cast = ensure_arcane_intellect(
            read(),
            read=read,
            send=send,
            allowed=lambda _s: True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertTrue(res_cast['submitted'])
        self.assertTrue(res_cast['succeeded'])
        self.assertIn((VK_F3, True), keys)

    def test_rest_until_ready_drinks_eats_and_auto_conjures_when_depleted(self):
        from wowclient.constants import VK_0, VK_F4, VK_9
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        mp = [150]
        hp = [232]
        has_water = [False]
        drinking = [False]
        tapped = []

        class _FakeRT:
            running = True
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
                if drinking[0]:
                    mp[0] = min(531, mp[0] + 60)
            def phase(self, _name):
                pass
            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F4:
                    has_water[0] = True
                elif vk == VK_9 and has_water[0]:
                    drinking[0] = True
            def read(self):
                return make_state(health=hp[0], max_health=232, power=mp[0], combat=False, dead=False)

        rt = _FakeRT()
        after = rest_until_ready(
            rt,
            min_hp_pct=90,
            min_mana=320,
            use_consumables=True,
            auto_conjure=True,
            conjure_verify_s=1.0,
            timeout=20.0,
        )
        self.assertGreaterEqual(after['power'], 320)
        # First tapped VK_9 (empty) -> auto-conjured VK_F4 -> re-tapped VK_9 to drink!
        self.assertEqual(tapped, [VK_9, VK_F4, VK_9])
        self.assertNotIn(VK_0, tapped)

    def test_rest_until_ready_aborts_immediately_on_combat(self):
        from wowclient.constants import VK_0, VK_9
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        reads = [0]
        tapped = []

        class _FakeRT:
            running = True
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def phase(self, _name):
                pass
            def tap_key(self, vk):
                tapped.append(vk)
            def read(self):
                reads[0] += 1
                return make_state(health=200, max_health=232, power=150, combat=(reads[0] >= 3), dead=False)

        after = rest_until_ready(_FakeRT(), min_hp_pct=95, min_mana=320, use_consumables=True, timeout=20.0)
        self.assertTrue(after['combat'])
        self.assertEqual(tapped, [VK_9, VK_0])

    def test_run_session1_uses_create_no_window_flag(self):
        import run_session1

        captured = {}

        def fake_run(cmd, **kwargs):
            captured['cmd'] = cmd
            captured['kwargs'] = kwargs
            return type('R', (), {'stdout': 'Ready', 'stderr': '', 'returncode': 0})()

        orig = run_session1.subprocess.run
        run_session1.subprocess.run = fake_run
        try:
            self.assertEqual(run_session1._task_state('WoWLabTest'), 'Ready')
        finally:
            run_session1.subprocess.run = orig
        self.assertEqual(captured['kwargs'].get('creationflags'), run_session1.CREATE_NO_WINDOW)

    def test_builtin_town_scanner_zero_chat_multipage_scan(self):
        from wowclient.town import (
            RO_STRIP_KIND_BAG_BAR,
            RO_STRIP_KIND_BAG_PAGE,
            RO_STRIP_KIND_MERCHANT_STATUS,
            ReadOnlyLuaMerchantScanner,
        )

        # Build a realistic cycling stream emitted by WowProbeTown.lua:
        #   STATUS -> BAG_BAR -> BAG_PAGE(bag=2, page 1 next_slot=10) -> BAG_PAGE(bag=2, page 2 next_slot=0) -> repeat
        status_p = bytes([1, 1]) + (245).to_bytes(4, 'little') + bytes([4, 16, 16, 16, 16, 16])
        bar_p = b''.join(
            x.to_bytes(2, 'little') + y.to_bytes(2, 'little')
            for x, y in ((1320, 40), (1285, 40), (1250, 40), (1215, 40), (1180, 40))
        )
        item1 = bytes([3, 14]) + (1200).to_bytes(2, 'little') + (350).to_bytes(2, 'little') + (3299).to_bytes(4, 'little') + bytes([2]) + (48).to_bytes(4, 'little') + bytes([0, 0])
        item2 = bytes([10, 7]) + (1240).to_bytes(2, 'little') + (390).to_bytes(2, 'little') + (4757).to_bytes(4, 'little') + bytes([3]) + (4).to_bytes(4, 'little') + bytes([0, 0])
        page1 = bytes([2, 1, 10, 1, 2, 1]) + (1340).to_bytes(2, 'little') + (255).to_bytes(2, 'little') + item1
        page2 = bytes([2, 1, 0, 1, 1, 0]) + (1340).to_bytes(2, 'little') + (255).to_bytes(2, 'little') + item2
        cycle = [
            (RO_STRIP_KIND_MERCHANT_STATUS, status_p),
            (RO_STRIP_KIND_BAG_BAR, bar_p),
            (RO_STRIP_KIND_BAG_PAGE, page1),
            (RO_STRIP_KIND_BAG_PAGE, page2),
        ]

        now = [0.0]
        seq = [0]
        chat_typed = []

        class _FakeRT:
            running = True
            last_image = object()
            latest = make_state()
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.05
                return make_state(sequence=seq[0], game_ms=seq[0] * 100)
            def tap_key(self, vk):
                chat_typed.append(('tap', vk))
            def type_text(self, text):
                chat_typed.append(('type', text))

        def fake_decode(_im):
            idx = (seq[0] - 1) % len(cycle)
            kind, payload = cycle[idx]
            return kind, seq[0], payload

        sc = ReadOnlyLuaMerchantScanner(_FakeRT(), decode_strip=fake_decode)
        setup_res = sc.setup()
        self.assertTrue(setup_res['ok'])
        self.assertEqual(setup_res['mode'], 'builtin_addon')
        self.assertEqual(setup_res['commands'], 0)

        st = sc.read_merchant_status()
        self.assertTrue(st['merchant_shown'])
        self.assertEqual(st['repair_cost'], 245)

        bar = sc.read_bag_bar_coords()
        self.assertEqual(bar[0], (1320, 40))

        bag = sc.scan_bag(2)
        self.assertEqual(len(bag['items']), 2)
        self.assertEqual([it['item_id'] for it in bag['items']], [3299, 4757])
        sc.teardown()
        # ZERO chat commands typed across setup, status, bag bar, multi-page scan, and teardown!
        self.assertEqual(chat_typed, [])


class PatrolPolygonAndResilienceTests(unittest.TestCase):
    def test_polygon_bounds_accepts_westfall_figure8_and_rejects_c0_and_nw_ambush(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            make_polygon_bounds,
            point_in_polygon,
        )

        # Concave L-shape check
        l_poly = ((0.0, 0.0), (2.0, 0.0), (2.0, 1.0), (1.0, 1.0), (1.0, 2.0), (0.0, 2.0))
        self.assertTrue(point_in_polygon((0.5, 0.5), l_poly))
        self.assertTrue(point_in_polygon((0.5, 1.5), l_poly))
        self.assertTrue(point_in_polygon((1.5, 0.5), l_poly))
        self.assertFalse(point_in_polygon((1.5, 1.5), l_poly))  # concave cutout

        in_poly = make_polygon_bounds(
            WESTFALL_HOTSPOT_POLYGON,
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
        )
        # Every figure-8 waypoint must be strictly inside the hotspot polygon.
        for wx, wy in WESTFALL_FIGURE8_LOOP:
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=wx, pos_y=wy)
            self.assertTrue(in_poly(st), f'waypoint {(wx, wy)} should be inside WESTFALL_HOTSPOT_POLYGON')

        # 0-kill North strip c0 and 68.8%-ambush NW corner must be excluded.
        for bad_x, bad_y, label in (
            (0.5460, 0.3750, 'dead_c0_north_strip'),
            (0.5348, 0.3890, 'nw_ambush_cluster'),
            (0.5620, 0.3600, 'north_of_y_0365_margin'),
        ):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=bad_x, pos_y=bad_y)
            self.assertFalse(in_poly(st), f'{label} {(bad_x, bad_y)} should be outside WESTFALL_HOTSPOT_POLYGON')

    def _make_resilience_runtime(self, tmp, *, read_side_effects=None, fail_from_call=None,
                                 chat_open_on_call=None, drop_display_on_call=None):
        from wowclient.constants import HASH_ZONE_WESTFALL

        now = [0.0]
        seq = [10]
        pos = [0.5540, 0.4280]
        key_events = []
        display_ready = [True]
        img = Image.new('RGB', (16, 16), (10, 10, 10))
        calls = [0]
        effects = read_side_effects or {}

        class _FakeBackend:
            def send_key(self, vk, down):
                key_events.append((vk, down))

            def move_mouse_rel(self, _dx, _dy):
                pass

            def mouse_button(self, _btn, _down):
                pass

            def modifier_held(self):
                return False

        def decode_fake(_im):
            calls[0] += 1
            now[0] += 0.25
            seq[0] += 1
            if drop_display_on_call is not None and calls[0] >= drop_display_on_call:
                display_ready[0] = False
            if fail_from_call is not None and calls[0] >= fail_from_call:
                raise ValueError('live telemetry absent or invalid')
            if calls[0] in effects:
                raise effects[calls[0]]
            pos[0] = min(0.5680, pos[0] + 0.0004)
            return make_state(
                seq=seq[0],
                map_id=0,
                zone_hash=HASH_ZONE_WESTFALL,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=0.0,
                frost_armor=True,
                arcane_intellect=True,
                chat_open=(chat_open_on_call is not None and calls[0] == chat_open_on_call),
                health=220,
                max_health=220,
                power=350,
                max_power=350,
            )

        tel = TelemetryReader(
            capture=lambda: img,
            display_check=lambda: dict(ready=display_ready[0]),
            decode_fn=decode_fake,
            clock=lambda: now[0],
        )
        rt = ClientRuntime(
            run_name='patrol_resilience_test',
            run_dir=Path(tmp) / 'run',
            telemetry=tel,
            input_backend=_FakeBackend(),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        # Prime FrameGuard with 2 clean advancing frames.
        with self.assertRaises(RuntimeError):
            rt.read()
        rt.read()
        return rt, key_events, calls

    def test_patrol_recovers_from_single_frame_value_error_and_releases_w(self):
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_W
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        with tempfile.TemporaryDirectory() as tmp:
            # Calls 1-2 prime FrameGuard; call 3 is wait_ready; inject transient ValueError on call 4 (main loop)
            # and call 8 (inside W-key leg movement).
            rt, key_events, _ = self._make_resilience_runtime(
                tmp,
                read_side_effects={
                    4: ValueError('live telemetry absent or invalid'),
                    8: ValueError('live telemetry absent or invalid'),
                },
            )
            with rt:
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=2.0,
                    max_transient_recoveries=3,
                )
                rec = run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertEqual(rec['result'], 'time_budget_complete', rec)
            recovered = [inc for inc in rec['incidents'] if inc.get('kind') == 'patrol_capture_recovered']
            self.assertGreaterEqual(len(recovered), 1, rec['incidents'])
            # VK_W must never be left held down when exiting a leg or recovering.
            w_events = [down for vk, down in key_events if vk == VK_W]
            if w_events:
                self.assertFalse(w_events[-1])

    def test_patrol_does_not_retry_when_display_not_ready(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        with tempfile.TemporaryDirectory() as tmp:
            rt, _, calls = self._make_resilience_runtime(
                tmp,
                read_side_effects={4: ValueError('live telemetry absent or invalid')},
                drop_display_on_call=4,
            )
            with rt:
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=2.0,
                    max_transient_recoveries=3,
                )
                with self.assertRaises((ValueError, RuntimeError)):
                    run_patrol(rt, cfg, lease_type=InstantLease)
            # Must fail immediately on call 4 without invoking wait_ready retries.
            self.assertEqual(calls[0], 4)

    def test_patrol_raises_after_exceeding_max_transient_recoveries(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        with tempfile.TemporaryDirectory() as tmp:
            rt, _, _ = self._make_resilience_runtime(
                tmp,
                fail_from_call=4,
            )
            with rt:
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=2.0,
                    max_transient_recoveries=2,
                )
                with self.assertRaises((ValueError, RuntimeError)):
                    run_patrol(rt, cfg, lease_type=InstantLease)

    def test_patrol_never_swallows_focus_error(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        with tempfile.TemporaryDirectory() as tmp:
            rt, _, calls = self._make_resilience_runtime(
                tmp,
                chat_open_on_call=4,
            )
            with rt:
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=2.0,
                    max_transient_recoveries=3,
                )
                with self.assertRaisesRegex(RuntimeError, 'focus'):
                    run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertEqual(calls[0], 4)

    def test_cli_accepts_westfall_figure8_profile(self):
        from wowclient.cli import build_parser

        args = build_parser().parse_args(['patrol', '--profile', 'westfall-figure8', '--budget', '300'])
        self.assertEqual(args.profile, 'westfall-figure8')
        self.assertEqual(args.budget, 300.0)

    def test_clear_attackers_prevents_false_multiple_attackers_on_fast_chain_pull(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [10.0]
            seq = [10]
            img = Image.new('RGB', (16, 16), (10, 10, 10))
            frames = iter([
                # Prime FrameGuard (2 frames)
                make_state(seq=11, game_ms=10000, combat=False),
                make_state(seq=12, game_ms=10200, combat=False),
                # Fight 1: Mob A hits player in combat (attacker_serial=1)
                make_state(seq=13, game_ms=11000, combat=True, attacker_serial=1, attacker_at=10900, attacker_guid='0xF13000010000000A'),
                # Fight 1 ends: out of combat, stale attacker_serial=1 still < 2200ms old
                make_state(seq=14, game_ms=11500, combat=False, attacker_serial=1, attacker_at=10900, attacker_guid='0xF13000010000000A'),
                # Fast chain pull 1.5s later: combat starts on Mob B, probe still holds stale attacker_serial=1 (<2200ms)
                make_state(seq=15, game_ms=12200, combat=True, attacker_serial=1, attacker_at=10900, attacker_guid='0xF13000010000000A'),
                # Genuine add Mob C hits player with NEW attacker_serial=2 in combat
                make_state(seq=16, game_ms=12600, combat=True, attacker_serial=2, attacker_at=12500, attacker_guid='0xF13000010000000C'),
            ])

            class _FakeBackend:
                def send_key(self, _vk, _down):
                    pass
                def move_mouse_rel(self, _dx, _dy):
                    pass
                def mouse_button(self, _btn, _down):
                    pass
                def modifier_held(self):
                    return False

            def decode_fake(_im):
                now[0] += 0.5
                return next(frames)

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='clear_attackers_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                # Fight 1 in combat -> Mob A recorded
                st1 = rt.read()
                self.assertIn('0xF13000010000000A', rt.attackers)
                # Fight 1 ends -> clear_attackers() called; out-of-combat frame must NOT re-insert Mob A
                st2 = rt.read()
                rt.clear_attackers()
                self.assertEqual(rt.attackers, {})
                # Fast pull of Mob B -> stale serial=1 must NOT re-insert Mob A or trigger multiple_attackers
                st3 = rt.read()
                self.assertFalse(rt.multiple_attackers(st3, '0xF13000010000000B'))
                # Real second attacker Mob C (serial=2) MUST trigger multiple_attackers for Mob B
                st4 = rt.read()
                self.assertTrue(rt.multiple_attackers(st4, '0xF13000010000000B'))

    def test_cli_accepts_weave_and_chase_rng0_flags(self):
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            WESTFALL_BIGLOOP_POLYGON,
            WESTFALL_NORTH_BIGLOOP,
            make_polygon_bounds,
        )

        args = build_parser().parse_args([
            'patrol', '--profile', 'westfall-bigloop', '--weave', '--chase-rng0', '--budget', '300',
        ])
        self.assertEqual(args.profile, 'westfall-bigloop')
        self.assertTrue(args.weave)
        self.assertTrue(args.chase_rng0)

        in_big = make_polygon_bounds(
            WESTFALL_BIGLOOP_POLYGON,
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
        )
        for wx, wy in WESTFALL_NORTH_BIGLOOP:
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=wx, pos_y=wy)
            self.assertTrue(in_big(st), f'bigloop waypoint {(wx, wy)} should be inside WESTFALL_BIGLOOP_POLYGON')
        # NW ambush cluster must remain strictly outside WESTFALL_BIGLOOP_POLYGON.
        for bad_x, bad_y in ((0.5348, 0.3890), (0.5370, 0.3890), (0.5330, 0.3910)):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=bad_x, pos_y=bad_y)
            self.assertFalse(in_big(st), f'NW ambush {(bad_x, bad_y)} should be outside WESTFALL_BIGLOOP_POLYGON')

    def test_westfall_crescent_polygon_exclusions_and_cli_profile(self):
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.navigation import westfall_crescent_escape_bounds
        from wowclient.patrol import (
            WESTFALL_CRESCENT_EXCLUSIONS,
            WESTFALL_CRESCENT_FAST_LOOP,
            WESTFALL_CRESCENT_LOOP,
            WESTFALL_CRESCENT_POLYGON,
            make_polygon_bounds,
        )

        args = build_parser().parse_args([
            'patrol', '--profile', 'westfall-crescent', '--weave', '--chase-rng0', '--budget', '1800',
        ])
        self.assertEqual(args.profile, 'westfall-crescent')
        args_fast = build_parser().parse_args([
            'patrol', '--profile', 'westfall-crescent-fast', '--weave', '--chase-rng0', '--budget', '1800',
        ])
        self.assertEqual(args_fast.profile, 'westfall-crescent-fast')

        in_crescent = make_polygon_bounds(
            WESTFALL_CRESCENT_POLYGON,
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
            exclusion_boxes=WESTFALL_CRESCENT_EXCLUSIONS,
        )
        # All waypoints of both crescent and crescent-fast must be strictly inside polygon & escape bounds.
        for label, loop in (('crescent', WESTFALL_CRESCENT_LOOP), ('crescent_fast', WESTFALL_CRESCENT_FAST_LOOP)):
            for i, (wx, wy) in enumerate(loop):
                st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=wx, pos_y=wy)
                self.assertTrue(in_crescent(st), f'{label} P{i} {(wx, wy)} must be inside polygon & outside exclusions')
                self.assertTrue(westfall_crescent_escape_bounds(st), f'{label} P{i} {(wx, wy)} must be inside escape bounds')

        # Must strictly reject: NW ambush corner, Sentinel Hill Inn/fence box, East Hills farmhouse ruin, Moonbrook.
        for bad_x, bad_y, label in (
            (0.5348, 0.3890, 'nw_ambush'),
            (0.5226, 0.5355, 'sentinel_hill_inn_wall'),
            (0.5789, 0.5207, 'sentinel_hill_east_fence'),
            (0.5815, 0.4500, 'east_hills_farmhouse_ruin'),
            (0.4700, 0.6200, 'moonbrook_west'),
        ):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=bad_x, pos_y=bad_y)
            self.assertFalse(in_crescent(st), f'{label} {(bad_x, bad_y)} must be excluded from WESTFALL_CRESCENT')

        # Escape bounds must also reject the Sentinel Hill fence & Inn wall where the death occurred.
        from wowclient.navigation import westfall_crescent_escape_heading
        self.assertFalse(westfall_crescent_escape_bounds(
            make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.5798, pos_y=0.5175)
        ))
        # Escape heading from East Hills (0.5984, 0.5208) must flee north/south along open hills,
        # NEVER straight west (heading ~1.57) into the Sentinel Hill east wooden fence.
        st_east = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.5984, pos_y=0.5208)
        h0 = westfall_crescent_escape_heading(st_east, attempt=0)
        self.assertNotAlmostEqual(h0, 1.57, delta=0.55)

    def test_rest_drinks_to_80pct_eats_simultaneously_and_conjures_when_empty(self):
        from wowclient.constants import VK_0, VK_F4, VK_9
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        tapped = []
        mp = [200]
        hp = [238]  # 90.8% of 262 (< 95% eat_when_sitting threshold!)
        has_water = [False]
        drinking = [False]
        eating = [False]

        class _FakeRT:
            running = True
            observed_max_power = 600

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if drinking[0]:
                    mp[0] = min(600, mp[0] + 80)
                if eating[0]:
                    hp[0] = min(262, hp[0] + 15)

            def phase(self, _name):
                pass

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F4:
                    has_water[0] = True
                elif vk == VK_9 and has_water[0]:
                    drinking[0] = True
                elif vk == VK_0:
                    eating[0] = True

            def read(self):
                return make_state(
                    health=hp[0],
                    max_health=262,
                    power=mp[0],
                    max_power=600,
                    consumables_telemetry=True,
                    has_water=has_water[0],
                    has_food=True,
                    drinking=drinking[0],
                    eating=eating[0],
                )

        final = rest_until_ready(_FakeRT(), min_hp_pct=90, min_mana=260, target_mana_pct=80)
        # Must immediately conjure water (VK_F4) because has_water=False, then drink (VK_9) AND eat (VK_0) simultaneously.
        self.assertIn(VK_F4, tapped)
        self.assertIn(VK_9, tapped)
        self.assertIn(VK_0, tapped)
        self.assertLess(tapped.index(VK_F4), tapped.index(VK_9))
        # Must drink all the way to >= 80% of 600 (480), NOT stop at 260!
        self.assertGreaterEqual(final['power'], 480)
        self.assertGreaterEqual(final['health'] * 100, 90 * 262)

    def test_rest_fallback_conjures_despite_passive_spirit_regen(self):
        from wowclient.constants import VK_F4, VK_9
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        tapped = []
        mp = [180]
        conjured = [False]

        class _FakeRT:
            running = True
            observed_max_power = 600

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                # Simulate +25 mana passive spirit regen over 2.6s (which broke the old +10 check!)
                if not conjured[0]:
                    mp[0] = min(205, mp[0] + 2)
                else:
                    mp[0] = min(600, mp[0] + 90)

            def phase(self, _name):
                pass

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F4:
                    conjured[0] = True

            def read(self):
                return make_state(
                    health=262,
                    max_health=262,
                    power=mp[0],
                    max_power=600,
                    consumables_telemetry=False,
                )

        final = rest_until_ready(_FakeRT(), min_hp_pct=90, min_mana=260, target_mana_pct=80, timeout=20.0)
        self.assertIn(VK_9, tapped)
        self.assertIn(VK_F4, tapped)
        self.assertGreaterEqual(final['power'], 480)

    def test_unstuck_module_escalates_jump_then_strafe_jumps_and_respects_gates(self):
        from wowclient.constants import VK_A, VK_D, VK_SPACE, VK_W
        from wowclient.unstuck import attempt_unstuck

        sent = []
        pos = [0.5540, 0.4280]

        def send(vk, down):
            sent.append((vk, down))

        # Stage 1: forward jump (W + SPACE) clears low stump/fence -> ok=True
        def read_after_jump():
            return make_state(pos_x=0.5540, pos_y=0.4270)

        r1 = attempt_unstuck(
            make_state(pos_x=pos[0], pos_y=pos[1]),
            1,
            read=read_after_jump,
            send=send,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['method'], 'jump_forward')
        self.assertIn((VK_W, False), sent)
        self.assertIn((VK_SPACE, False), sent)

        # Stage 2: left strafe + jump
        sent.clear()
        r2 = attempt_unstuck(
            make_state(pos_x=pos[0], pos_y=pos[1]),
            2,
            read=lambda: make_state(pos_x=pos[0], pos_y=pos[1]),
            send=send,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertFalse(r2['ok'])
        self.assertEqual(r2['method'], 'strafe_left_jump')
        self.assertIn((VK_A, False), sent)
        self.assertIn((VK_SPACE, False), sent)

        # Stage 3: right strafe + jump
        sent.clear()
        r3 = attempt_unstuck(
            make_state(pos_x=pos[0], pos_y=pos[1]),
            3,
            read=lambda: make_state(pos_x=0.5550, pos_y=pos[1]),
            send=send,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertTrue(r3['ok'])
        self.assertEqual(r3['method'], 'strafe_right_jump')
        self.assertIn((VK_D, False), sent)
        self.assertIn((VK_SPACE, False), sent)

        # Gate check: must abort with 0 keys if in combat or dead
        sent.clear()
        r_abort = attempt_unstuck(
            make_state(pos_x=pos[0], pos_y=pos[1], combat=True),
            1,
            read=read_after_jump,
            send=send,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertFalse(r_abort['ok'])
        self.assertEqual(r_abort['method'], 'aborted_gate')
        self.assertEqual(sent, [])

    def test_patrol_moving_s_weave_taps_yaw_and_recenters(self):
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_LEFT, VK_RIGHT, VK_TAB
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        class _MultiTickLease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.ticks = 0
                self.expired = self
                self._done = False

            def is_set(self):
                return self._done

            def wait(self, _dt):
                self.ticks += 1
                if self.ticks > 12:
                    self._done = True
                    return True
                return False

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *_exc):
                self.fn(False)

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            pos = [0.5540, 0.4280]
            key_events = []
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class _FakeBackend:
                def send_key(self, vk, down):
                    key_events.append((vk, down))
                def move_mouse_rel(self, _dx, _dy):
                    pass
                def mouse_button(self, _btn, _down):
                    pass
                def modifier_held(self):
                    return False

            def decode_fake(_im):
                now[0] += 0.25
                seq[0] += 1
                pos[0] = min(0.5690, pos[0] + 0.0005)
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=5.9,
                    speed=7.0,
                    frost_armor=True,
                    arcane_intellect=True,
                    health=240,
                    max_health=240,
                    power=500,
                    max_power=500,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='weave_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=2.5,
                    cruise_heading_tolerance=6.3,  # skip turn_to so we enter W leg immediately
                    enable_weave=True,
                    weave_interval_s=0.4,
                    weave_tap_s=0.1,
                    weave_return_delay_s=0.2,
                )
                rec = run_patrol(rt, cfg, lease_type=_MultiTickLease)
            self.assertGreaterEqual(rec['weaves'], 1, rec)
            pressed = [vk for vk, down in key_events if down]
            self.assertIn(VK_LEFT, pressed)
            self.assertIn(VK_RIGHT, pressed)
            self.assertIn(VK_TAB, pressed)

    def test_patrol_chase_rng0_converts_and_times_out_cleanly(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )
        from wowclient.targeting import TargetPolicy

        class _MultiTickLease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.ticks = 0
                self.expired = self
                self._done = False

            def is_set(self):
                return self._done

            def wait(self, _dt):
                self.ticks += 1
                if self.ticks > 15:
                    self._done = True
                    return True
                return False

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *_exc):
                self.fn(False)

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            pos = [0.5540, 0.4280]
            img = Image.new('RGB', (16, 16), (10, 10, 10))
            frame_n = [0]

            class _FakeBackend:
                def send_key(self, _vk, _down):
                    pass
                def move_mouse_rel(self, _dx, _dy):
                    pass
                def mouse_button(self, _btn, _down):
                    pass
                def modifier_held(self):
                    return False

            def decode_fake(_im):
                frame_n[0] += 1
                now[0] += 0.25
                seq[0] += 1
                pos[0] = min(0.5690, pos[0] + 0.0004)
                # Keep an eligible Lv12 mob selected at rng=0 throughout to verify bounded timeout + blacklist.
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=5.9,
                    speed=7.0,
                    frost_armor=True,
                    arcane_intellect=True,
                    health=240,
                    max_health=240,
                    power=500,
                    max_power=500,
                    target_exists=True,
                    target_attackable=True,
                    target_dead=False,
                    target_class=1,
                    target_level=12,
                    target_health=240,
                    target_max_health=240,
                    target_guid='0xF13000020D009999',
                    spell_range=0,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='chase_rng0_timeout_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=2.5,
                    cruise_heading_tolerance=6.3,
                    target_policy=TargetPolicy(min_level=9, max_level=13, max_health=290),
                    enable_chase_rng0=True,
                    chase_rng0_budget_s=0.6,
                    chase_rng0_cooldown_s=12.0,
                )
                rec = run_patrol(rt, cfg, lease_type=_MultiTickLease)
            self.assertEqual(rec['chase_rng0_starts'], 1, rec)
            self.assertEqual(rec['chase_rng0_timeouts'], 1, rec)
            self.assertEqual(rec['chase_rng0_hits'], 0, rec)

    def test_rest_falls_back_to_min_mana_when_conjure_water_fails_on_full_bags(self):
        from wowclient.combat import ActionBarConfig
        from wowclient.targeting import rest_until_ready

        bar = ActionBarConfig()
        tapped = []
        now = [0.0]
        mana = [200.0]

        class _FakeRuntime:
            running = True
            observed_max_power = 636

            def phase(self, _name):
                pass

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                # Realistic passive spirit regen (~8 MP/s, never drinking).
                mana[0] = min(636.0, mana[0] + 8.0 * dt)

            def tap_key(self, vk):
                tapped.append(vk)

            def read(self):
                # Bags 80/80 full: has_water stays False even after conjure attempt.
                return make_state(
                    health=262,
                    max_health=262,
                    power=int(mana[0]),
                    max_power=636,
                    speed=0.0,
                    casting=False,
                    consumables_telemetry=True,
                    has_water=False,
                    has_food=False,
                    drinking=False,
                    eating=False,
                )

        rt = _FakeRuntime()
        final = rest_until_ready(
            rt,
            min_hp_pct=90,
            min_mana=260,
            target_mana_pct=80,
            timeout=40.0,
        )
        # Conjure water was tried once, failed due to full bags; water key was NOT spammed.
        self.assertEqual(tapped.count(bar.conjure_water_key), 1, tapped)
        self.assertEqual(tapped.count(bar.water_key), 0, tapped)
        # Must exit as soon as power >= min_mana (260), NOT dry-sit all the way to 80% (508).
        self.assertGreaterEqual(final['power'], 260)
        self.assertLess(final['power'], 320)

    def test_sell_junk_include_common_sells_unbound_white_but_protects_green_hearthstone_and_consumables(self):
        from wowclient.town import is_sellable_junk_item

        white_cloth = dict(bag=0, slot=2, item_id=2589, quality=1, count=10, unit_sell_price=13, flags=0)
        green_gear = dict(bag=0, slot=3, item_id=3001, quality=2, count=1, unit_sell_price=150, flags=0)
        hearthstone = dict(bag=0, slot=1, item_id=6948, quality=1, count=1, unit_sell_price=1, flags=0)
        bound_white = dict(bag=0, slot=4, item_id=2200, quality=1, count=1, unit_sell_price=50, is_bound=True, flags=2)
        consumable_white = dict(bag=0, slot=5, item_id=1179, quality=1, count=5, unit_sell_price=5, is_consumable=True, flags=4)

        # Default max_quality=0 rejects white items.
        self.assertFalse(is_sellable_junk_item(white_cloth)[0])
        # max_quality=1 sells unbound white materials/gear/recipes...
        ok, reason = is_sellable_junk_item(white_cloth, max_quality=1)
        self.assertTrue(ok, reason)
        self.assertEqual(reason, 'eligible_common_item')
        # ...while ALWAYS protecting green+, Hearthstone, bound/conjured, and consumables (even if max_quality=2 passed).
        self.assertFalse(is_sellable_junk_item(green_gear, max_quality=1)[0])
        self.assertFalse(is_sellable_junk_item(green_gear, max_quality=2)[0])
        self.assertFalse(is_sellable_junk_item(hearthstone, max_quality=1)[0])
        self.assertFalse(is_sellable_junk_item(bound_white, max_quality=1)[0])
        self.assertFalse(is_sellable_junk_item(consumable_white, max_quality=1)[0])

    def test_frost_rotation_three_frostbolts_then_fire_blast_and_lv18_dust_devil_and_p9_escape(self):
        from wowclient.combat import engage_single_target, wilderness_counterattack_target
        from wowclient.constants import ActionBarConfig, HASH_DUST_DEVIL, SPELL_FIRE_BLAST, SPELL_FROSTBOLT, VK_3, VK_8
        from wowclient.navigation import forward_vector, westfall_crescent_escape_heading

        # 1. Configurable single-mob level delta (default `<= player_level + 2`):
        #    Lv17 (+1) and Lv16 (+2) counterattack single Lv18 Dust Devil by default,
        #    while Lv15 (+3), explicit `max_level_delta=1` at Lv16, and elites are refused.
        dd_lv17 = make_state(
            level=17, target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=18, target_health=460, target_max_health=460,
            target_name_hash=HASH_DUST_DEVIL, spell_range=1,
        )
        self.assertTrue(wilderness_counterattack_target(dd_lv17))
        dd_lv16_plus2 = dict(dd_lv17, level=16)
        self.assertTrue(wilderness_counterattack_target(dd_lv16_plus2))
        self.assertFalse(wilderness_counterattack_target(dd_lv16_plus2, max_level_delta=1))
        dd_lv15_over = dict(dd_lv17, level=15)
        self.assertFalse(wilderness_counterattack_target(dd_lv15_over))
        elite = dict(dd_lv17, target_class=2)
        self.assertFalse(wilderness_counterattack_target(elite))

        # 2. P9 (0.596, 0.440) escape heading moves North/NE away from farmhouse ruin box (0.578..0.586, 0.444..0.456).
        h0 = westfall_crescent_escape_heading(make_state(pos_x=0.596, pos_y=0.440), attempt=0)
        dx, dy = forward_vector(h0)
        self.assertLess(dy, 0.0)  # Heading North away from y=0.444..0.456 ruin

        # 3. Frost rotation: 3x Frostbolt (VK_3) -> Fire Blast (VK_8) -> Frostbolt (VK_3).
        now = [0.0]
        seq = [1]
        keys = []
        hp = [500]
        event_serial = [0]
        events = []

        def send(vk, down):
            if down:
                keys.append(vk)
                event_serial[0] += 1
                if vk == VK_3:
                    events.append(dict(serial=event_serial[0], kind=1, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                    hp[0] = max(0, hp[0] - 110)
                elif vk == VK_8:
                    events.append(dict(serial=event_serial[0], kind=2, spell=SPELL_FIRE_BLAST, at=int(now[0] * 1000), reason=0))
                    hp[0] = max(0, hp[0] - 130)

        def read():
            seq[0] += 1
            now[0] += 0.05
            dead_t = hp[0] <= 0
            return make_state(
                sequence=seq[0],
                game_ms=int(now[0] * 1000),
                level=16,
                health=697,
                max_health=697,
                power=800,
                max_power=860,
                combat=(len(keys) > 0 and not dead_t),
                attacker_guid='0xF1300000DD000001' if (len(keys) > 0 and not dead_t) else '0x0000000000000000',
                attacker_serial=1 if (len(keys) > 0 and not dead_t) else 0,
                target_attacking_player=(len(keys) > 0 and not dead_t),
                target_guid='0xF1300000DD000001',
                target_exists=True,
                target_attackable=True,
                target_dead=dead_t,
                target_class=1,
                target_level=18,
                target_health=hp[0],
                target_max_health=500,
                fire_blast_in_range=1,
                spell_range=1,
                known_spells=[116, 122, 133, 168, 1459, 2136],
                event_serial=event_serial[0],
                events=events[-4:],
                xp=100 if not dead_t else 220,
            )

        from wowclient.wand_finisher import WandFinisherConfig

        res = engage_single_target(
            read(),
            '0xF1300000DD000001',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=ActionBarConfig(prefer_frostbolt=True),
            wand_finisher_config=WandFinisherConfig(enabled=False),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(keys[:5], [VK_3, VK_3, VK_3, VK_8, VK_3], keys)
        self.assertEqual(res.xp_gain, 120)

    def test_duskwood_nw_polygon_exclusions_escape_and_cli_profile(self):
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.navigation import (
            DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK,
            duskwood_nw_escape_bounds,
            duskwood_nw_escape_heading,
            forward_vector,
        )
        from wowclient.patrol import (
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
            make_polygon_bounds,
        )

        in_field = make_polygon_bounds(
            DUSKWOOD_NW_POLYGON,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            exclusion_boxes=DUSKWOOD_NW_EXCLUSIONS,
        )
        for pt in DUSKWOOD_NW_LOOP:
            self.assertLessEqual(pt[0], 0.256, pt)
            st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=pt[0], pos_y=pt[1])
            self.assertTrue(in_field(st), pt)
            self.assertTrue(duskwood_nw_escape_bounds(st), pt)
            h = duskwood_nw_escape_heading(st, attempt=0)
            vx, vy = forward_vector(h, 0.6667)
            nx, ny = pt[0] + vx * (20.0 / 1800.0), pt[1] + vy * (20.0 / 1800.0)
            self.assertGreaterEqual(ny, 0.245, (pt, nx, ny))
            for ex0, ex1, ey0, ey1 in DUSKWOOD_NW_EXCLUSIONS:
                self.assertFalse(ex0 <= nx <= ex1 and ey0 <= ny <= ey1, (pt, nx, ny))
        # Red-line exclusion checks: Raven Hill Cemetery (Mor'Ladim), Forlorn Rowe (Morbent Fel), Sven's Camp, Lupos, dense east Corner 10.
        for bad in ((0.200, 0.420), (0.175, 0.330), (0.080, 0.340), (0.326, 0.258), (0.2815, 0.2737)):
            self.assertFalse(in_field(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=bad[0], pos_y=bad[1])), bad)
        # Inner elbow Corner 5 (0.139, 0.291) and south west-arm (0.114, 0.378) now rush due West
        # (vx < 0, vy >= 0) straight into the West River -> Westfall shore, NEVER north into river/wolves.
        h_c5 = duskwood_nw_escape_heading(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.1389, pos_y=0.2912), attempt=0)
        vx_c5, vy_c5 = forward_vector(h_c5, 0.6667)
        self.assertLess(vx_c5, 0.0)
        self.assertGreaterEqual(vy_c5, -1e-6)
        h_sw = duskwood_nw_escape_heading(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.1141, pos_y=0.3783), attempt=0)
        vx_sw, vy_sw = forward_vector(h_sw, 0.6667)
        self.assertLess(vx_sw, 0.0)
        self.assertGreaterEqual(vy_sw, -1e-6)
        self.assertEqual(DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK[0], (0.1920, 0.5140))
        self.assertTrue(in_field(make_state(
            map_id=0,
            zone_hash=HASH_ZONE_DUSKWOOD,
            pos_x=DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK[-1][0],
            pos_y=DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK[-1][1],
        )))
        args = build_parser().parse_args(['patrol', '--profile', 'duskwood-nw', '--weave', '--chase-rng0'])
        self.assertEqual(args.profile, 'duskwood-nw')

    def test_certify_quiet_survival_active_rest_conjure_armor_and_mock_compat(self):
        from wowclient.constants import (
            EVENT_CAST_SUCCEEDED,
            SPELL_FROST_ARMOR,
            VK_0,
            VK_F2,
            VK_F5,
        )
        from wowclient.recovery import certify_quiet_survival

        # Sub-case A: revived at 50% HP, no Frost Armor, no food -> buffers Frost Armor,
        # conjures food, eats to 100% HP, then passes quiet certification.
        with tempfile.TemporaryDirectory() as tmp:
            now = [100.0]
            seq = [1]
            keys_down = []
            st_vars = dict(
                health=108,
                max_health=217,
                power=350,
                max_power=500,
                frost_armor=False,
                has_food=False,
                has_water=True,
                eating=False,
                drinking=False,
                casting=False,
                event_serial=1,
                events=[],
            )

            class FakeBackend:
                def send_key(self, vk, down):
                    if not down:
                        return
                    keys_down.append(vk)
                    if vk == VK_F2:
                        st_vars['frost_armor'] = True
                        st_vars['event_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['event_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_FROST_ARMOR,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_F5:
                        st_vars['has_food'] = True
                        st_vars['casting'] = False
                    elif vk == VK_0 and st_vars['has_food']:
                        st_vars['eating'] = True
                    elif vk == ord('9') and st_vars['has_water']:
                        st_vars['drinking'] = True

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.5
                if st_vars['eating'] and st_vars['health'] < st_vars['max_health']:
                    st_vars['health'] = min(st_vars['max_health'], st_vars['health'] + 45)
                if st_vars['health'] >= st_vars['max_health']:
                    st_vars['eating'] = False
                if st_vars['drinking'] and st_vars['power'] < st_vars['max_power']:
                    st_vars['power'] = min(st_vars['max_power'], st_vars['power'] + 60)
                if st_vars['power'] >= st_vars['max_power']:
                    st_vars['drinking'] = False
                return make_state(
                    seq=seq[0],
                    health=st_vars['health'],
                    max_health=st_vars['max_health'],
                    power=st_vars['power'],
                    max_power=st_vars['max_power'],
                    frost_armor=st_vars['frost_armor'],
                    consumables_telemetry=True,
                    has_food=st_vars['has_food'],
                    has_water=st_vars['has_water'],
                    eating=st_vars['eating'],
                    drinking=st_vars['drinking'],
                    casting=st_vars['casting'],
                    event_serial=st_vars['event_serial'],
                    events=list(st_vars['events']),
                )

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='certify_rest_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cert = certify_quiet_survival(
                    rt,
                    required_s=4.0,
                    max_wait_s=45.0,
                    require_full_hp=True,
                    action_bar=ActionBarConfig(),
                    lease_type=InstantLease,
                )
            self.assertTrue(cert['passed'], cert)
            self.assertEqual(cert['state']['health'], 217)
            self.assertTrue(cert['state']['frost_armor'])
            self.assertIn(VK_F2, keys_down)
            self.assertIn(VK_F5, keys_down)
            self.assertIn(VK_0, keys_down)

        # Sub-case B: legacy mock without consumables_telemetry and already full HP -> zero keys pressed.
        with tempfile.TemporaryDirectory() as tmp:
            now = [200.0]
            seq = [1]
            keys_down = []

            class PassiveBackend:
                def send_key(self, vk, down):
                    if down:
                        keys_down.append(vk)

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_full(_im):
                seq[0] += 1
                now[0] += 0.5
                return make_state(seq=seq[0], health=217, max_health=217, power=495)

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_full,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='certify_compat_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=PassiveBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cert = certify_quiet_survival(
                    rt,
                    required_s=3.0,
                    max_wait_s=20.0,
                    require_full_hp=True,
                    lease_type=InstantLease,
                )
            self.assertTrue(cert['passed'], cert)
            self.assertEqual(keys_down, [])

    def test_certify_quiet_survival_half_hp_ambush_uses_retreat_with_nova_then_rests(self):
        from wowclient.constants import (
            EVENT_CAST_SUCCEEDED,
            SPELL_FROST_ARMOR,
            SPELL_FROST_NOVA,
            VK_0,
            VK_1,
            VK_2,
            VK_7,
            VK_W,
        )
        from wowclient.recovery import certify_quiet_survival

        with tempfile.TemporaryDirectory() as tmp:
            now = [300.0]
            seq = [1]
            keys_down = []
            st_vars = dict(
                health=108,
                max_health=217,
                power=350,
                max_power=500,
                combat=True,
                frost_armor=False,
                has_food=True,
                has_water=True,
                eating=False,
                w_ticks=0,
                facing=1.0,
                pos_x=0.1200,
                pos_y=0.3800,
                event_serial=1,
                events=[],
            )

            class RetreatBackend:
                def send_key(self, vk, down):
                    if not down:
                        return
                    keys_down.append(vk)
                    if vk == VK_7:
                        st_vars['event_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['event_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_FROST_NOVA,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_W:
                        st_vars['w_ticks'] += 1
                        st_vars['pos_x'] -= 0.0020
                        st_vars['pos_y'] += 0.0020
                        if st_vars['w_ticks'] >= 1:
                            st_vars['combat'] = False
                    elif vk == VK_F2:
                        st_vars['frost_armor'] = True
                        st_vars['event_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['event_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_FROST_ARMOR,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_0:
                        st_vars['eating'] = True
                    elif vk == ord('9'):
                        st_vars['drinking'] = True

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.3
                if st_vars['eating'] and not st_vars['combat'] and st_vars['health'] < st_vars['max_health']:
                    st_vars['health'] = min(st_vars['max_health'], st_vars['health'] + 60)
                if st_vars['health'] >= st_vars['max_health']:
                    st_vars['eating'] = False
                if st_vars.get('drinking') and not st_vars['combat'] and st_vars['power'] < st_vars['max_power']:
                    st_vars['power'] = min(st_vars['max_power'], st_vars['power'] + 60)
                if st_vars['power'] >= st_vars['max_power']:
                    st_vars['drinking'] = False
                return make_state(
                    seq=seq[0],
                    health=st_vars['health'],
                    max_health=st_vars['max_health'],
                    power=st_vars['power'],
                    max_power=st_vars['max_power'],
                    combat=st_vars['combat'],
                    frost_armor=st_vars['frost_armor'],
                    consumables_telemetry=True,
                    has_food=st_vars['has_food'],
                    has_water=st_vars['has_water'],
                    eating=st_vars['eating'],
                    drinking=st_vars.get('drinking', False),
                    pos_x=st_vars['pos_x'],
                    pos_y=st_vars['pos_y'],
                    facing=st_vars['facing'],
                    target_guid='0xWOLF_AMBUSH' if st_vars['combat'] else ZERO_GUID,
                    target_exists=st_vars['combat'],
                    target_attackable=st_vars['combat'],
                    target_distance=5.0 if st_vars['combat'] else 0.0,
                    event_serial=st_vars['event_serial'],
                    events=list(st_vars['events']),
                )

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='certify_half_hp_retreat_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=RetreatBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cert = certify_quiet_survival(
                    rt,
                    required_s=3.0,
                    max_wait_s=45.0,
                    require_full_hp=True,
                    exit_heading_fn=lambda _s: 1.0,
                    action_bar=ActionBarConfig(),
                    lease_type=InstantLease,
                )
            self.assertTrue(cert['passed'], cert)
            self.assertEqual(len(cert['ambushes']), 1)
            self.assertEqual(cert['ambushes'][0]['decision'], 'half_hp_resurrect_escape')
            self.assertIn(VK_7, keys_down)
            self.assertIn(VK_W, keys_down)
            self.assertNotIn(VK_F6, keys_down)
            self.assertIn(VK_F2, keys_down)
            self.assertIn(VK_0, keys_down)

    def test_ensure_safe_finish_pre_logout_eat_retries_after_combat_and_conjures_when_no_food(self):
        from unittest.mock import patch
        from wowclient.constants import VK_0, VK_6

        with tempfile.TemporaryDirectory() as tmp:
            now = [100.0]
            seq = [1]
            keys_down = []
            st_vars = dict(
                health=100,
                max_health=217,
                power=320,
                max_power=500,
                combat=False,
                has_food=True,
                eating=False,
                ambushed=False,
                read_after_first_eat=0,
            )
            logout_hp = []
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))

            class EatRetryBackend:
                def send_key(self, vk, down):
                    if not down:
                        return
                    keys_down.append(vk)
                    if vk == VK_0 and st_vars['has_food']:
                        if not st_vars['ambushed']:
                            # First eat consumes last bread, then mob interrupts.
                            st_vars['has_food'] = False
                            st_vars['eating'] = True
                        else:
                            st_vars['eating'] = True
                    elif vk == VK_F5:
                        st_vars['has_food'] = True

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.25
                if st_vars['eating'] and not st_vars['ambushed']:
                    st_vars['read_after_first_eat'] += 1
                    if st_vars['read_after_first_eat'] >= 1:
                        st_vars['ambushed'] = True
                        st_vars['eating'] = False
                        st_vars['combat'] = True
                elif st_vars['eating'] and st_vars['ambushed'] and not st_vars['combat']:
                    st_vars['health'] = min(st_vars['max_health'], st_vars['health'] + 60)
                return make_state(
                    seq=seq[0],
                    health=st_vars['health'],
                    max_health=st_vars['max_health'],
                    power=st_vars['power'],
                    max_power=st_vars['max_power'],
                    combat=st_vars['combat'],
                    consumables_telemetry=True,
                    has_food=st_vars['has_food'],
                    has_water=True,
                    eating=st_vars['eating'],
                )

            def fake_drain(rt, **_kw):
                st_vars['combat'] = False
                st_vars['health'] = 105  # Still < 60% of 217 (130), and has_food is now False!
                cleared = make_state(
                    seq=seq[0] + 1,
                    health=st_vars['health'],
                    max_health=st_vars['max_health'],
                    power=st_vars['power'],
                    max_power=st_vars['max_power'],
                    combat=False,
                    consumables_telemetry=True,
                    has_food=False,
                    has_water=True,
                    eating=False,
                )
                seq[0] += 1
                return cleared, [dict(actions=['fight'], decision='cleared_mock')]

            def fake_logout(rt, **_kw):
                logout_hp.append(st_vars['health'])
                return dict(result='character_selection_confirmed', last_world_frame=rt.latest)

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='safe_finish_eat_retry_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=EatRetryBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain), \
                     patch('wowclient.recovery.logout_via_menu', side_effect=fake_logout):
                    fin = wowclient.ensure_safe_finish(
                        rt,
                        after='logout',
                        selection_reference=ref_img,
                        action_bar=ActionBarConfig(),
                        lease_type=InstantLease,
                    )
            self.assertEqual(fin['result'], 'character_selection_confirmed', fin)
            # Round 1 tapped VK_0, got interrupted & cleared at 105 HP with has_food=False;
            # Round 2 conjured food (VK_F5) and ate (VK_0) up to >=68% HP before logging out!
            self.assertIn(VK_F5, keys_down)
            self.assertGreaterEqual(keys_down.count(VK_0), 2)
            self.assertEqual(len(logout_hp), 1)
            self.assertGreaterEqual(logout_hp[0], int(217 * 0.68))

        # Sub-case B: repeated combat interruptions are bounded at 3 eat rounds (never infinite loop).
        with tempfile.TemporaryDirectory() as tmp:
            now = [200.0]
            seq = [1]
            taps = []
            combat_flag = [False]
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))

            class AlwaysInterruptedBackend:
                def send_key(self, vk, down):
                    if down and vk == VK_0:
                        taps.append(vk)
                        combat_flag[0] = True

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_cap(_im):
                seq[0] += 1
                now[0] += 0.25
                return make_state(
                    seq=seq[0],
                    health=100,
                    max_health=217,
                    power=300,
                    combat=combat_flag[0],
                    consumables_telemetry=True,
                    has_food=True,
                    has_water=True,
                )

            def fake_drain_cap(rt, **_kw):
                combat_flag[0] = False
                seq[0] += 1
                return make_state(
                    seq=seq[0],
                    health=100,
                    max_health=217,
                    power=300,
                    combat=False,
                    consumables_telemetry=True,
                    has_food=True,
                    has_water=True,
                ), [dict(actions=['fight'], decision='cleared_mock')]

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_cap,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='safe_finish_eat_cap_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=AlwaysInterruptedBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain_cap), \
                     patch('wowclient.recovery.logout_via_menu', return_value=dict(result='character_selection_confirmed')):
                    fin = wowclient.ensure_safe_finish(
                        rt,
                        after='logout',
                        selection_reference=ref_img,
                        action_bar=ActionBarConfig(),
                        lease_type=InstantLease,
                    )
            self.assertEqual(fin['result'], 'character_selection_confirmed', fin)
            self.assertEqual(len(taps), 3)

    def test_duskwood_nw_lupos_west_roam_buffer_and_cmd_recover_defaults(self):
        from contextlib import contextmanager
        from unittest.mock import MagicMock, patch
        from wowclient.cli import _resolve_recover_routing, build_parser, cmd_recover
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.navigation import (
            DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS,
            DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK,
            duskwood_nw_escape_bounds,
            duskwood_nw_escape_heading,
            forward_vector,
            trim_waypoints_from_position,
        )
        from wowclient.patrol import (
            DUSKWOOD_NW_BOX,
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
            make_polygon_bounds,
        )

        in_field = make_polygon_bounds(
            DUSKWOOD_NW_POLYGON,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            exclusion_boxes=DUSKWOOD_NW_EXCLUSIONS,
        )
        # Lupos west-roam point (0.2198, 0.2609) must be rejected by both patrol and escape bounds.
        lupos_st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.2198, pos_y=0.2609)
        self.assertFalse(in_field(lupos_st))
        self.assertFalse(duskwood_nw_escape_bounds(lupos_st))

        # Every waypoint AND sampled segment along DUSKWOOD_NW_LOOP must stay in DUSKWOOD_NW_BOX
        # and avoid all exclusion boxes (including Lupos west-roam buffer).
        bx0, bx1, by0, by1 = DUSKWOOD_NW_BOX
        n = len(DUSKWOOD_NW_LOOP)
        for i, pt in enumerate(DUSKWOOD_NW_LOOP):
            self.assertTrue(bx0 <= pt[0] <= bx1 and by0 <= pt[1] <= by1, pt)
            nxt = DUSKWOOD_NW_LOOP[(i + 1) % n]
            for step in range(11):
                t = step / 10.0
                sx = pt[0] + (nxt[0] - pt[0]) * t
                sy = pt[1] + (nxt[1] - pt[1]) * t
                for ex0, ex1, ey0, ey1 in DUSKWOOD_NW_EXCLUSIONS:
                    self.assertFalse(ex0 <= sx <= ex1 and ey0 <= sy <= ey1, (pt, nxt, sx, sy))

        # North-east turnaround P10 (0.2550, 0.2600) escape must dip SW (vx < 0, vy > 0) around Lupos.
        h_p10 = duskwood_nw_escape_heading(
            make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.2550, pos_y=0.2600),
            attempt=0,
        )
        vx10, vy10 = forward_vector(h_p10, 0.6667)
        self.assertLess(vx10, 0.0)
        self.assertGreater(vy10, 0.0)

        # Every safe exit waypoint is free of hard danger (west-river crossing is allowed), and
        # trimming from a north-arm revive routes via the NW elbow straight west into the West River
        # rather than cutting through Forlorn Rowe or running into the SW bank mob pack (0.106,0.440).
        for pt in DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS:
            self.assertFalse(
                duskwood_nw_escape_bounds.hard_danger_fn(
                    make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=pt[0], pos_y=pt[1])
                ),
                pt,
            )
        north_exit = trim_waypoints_from_position(DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS, (0.2198, 0.2609))
        self.assertEqual(north_exit[0], (0.1140, 0.2920))
        self.assertEqual(north_exit[-1], (0.0720, 0.2920))

        # cmd_recover --zone 16437 default routing and explicit ActionBarConfig forwarding.
        args = build_parser().parse_args(['recover', '--zone', str(HASH_ZONE_DUSKWOOD)])
        wps, exit_wps, bounds_fn, heading_fn = _resolve_recover_routing(args)
        self.assertEqual(wps, DUSKWOOD_RAVEN_HILL_GY_TO_WEST_BANK)
        self.assertEqual(exit_wps, DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS)
        self.assertIs(bounds_fn, duskwood_nw_escape_bounds)
        self.assertIs(heading_fn, duskwood_nw_escape_heading)

        captured = {}

        @contextmanager
        def fake_live(**_kw):
            rt = MagicMock()
            rt.report = {}
            yield rt

        def fake_recover(_rt, **kw):
            captured.update(kw)
            return dict(result='revived_safe')

        with patch('wowclient.cli.ClientRuntime.live', side_effect=fake_live), \
             patch('wowclient.cli._maybe_enter_first', return_value=None), \
             patch('wowclient.cli.recover_corpse_and_revive', side_effect=fake_recover), \
             patch('wowclient.cli._run_safe_finish', return_value=dict(result='skipped')), \
             patch('wowclient.cli._emit'):
            rc = cmd_recover(args)
        self.assertEqual(rc, 0)
        self.assertEqual(captured['exit_waypoints'], DUSKWOOD_NW_SAFE_EXIT_WAYPOINTS)
        self.assertIs(captured['in_bounds'], duskwood_nw_escape_bounds)
        self.assertIs(captured['exit_heading_fn'], duskwood_nw_escape_heading)
        self.assertEqual(captured['action_bar'], ActionBarConfig())

    def test_close_game_menu_prefers_main_menu_micro_button_and_falls_back_with_retract(self):
        from wowclient.constants import SCREEN_MAIN_MENU_BUTTON, SCREEN_MENU_RETURN_BUTTON
        from wowclient.recovery import _close_game_menu

        # Sub-case A: MainMenuMicroButton closes GameMenu directly without touching the telemetry strip.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            menu_open = [True]
            rel_moves = []
            keys = []
            main_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(*SCREEN_MAIN_MENU_BUTTON),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )

            class FakeBackendA:
                def send_key(self, vk, down):
                    keys.append((vk, down))

                def move_mouse_rel(self, dx, dy):
                    rel_moves.append((dx, dy))
                    main_world.move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        menu_open[0] = False

                def modifier_held(self):
                    return False

            def decode_a(_im):
                st = main_world.read(dict(game_menu=menu_open[0], combat=True))
                now[0] = main_world.now
                return st

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_a,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='close_menu_primary',
                run_dir=Path(tmp) / 'run_a',
                telemetry=tel,
                input_backend=FakeBackendA(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                after = _close_game_menu(
                    rt,
                    active=lambda: True,
                    strip_nudge=lambda dx, dy: rt.move_mouse_rel(dx, dy, require_fresh=False),
                )
            self.assertFalse(after['game_menu'])
            self.assertNotIn(VK_ESCAPE, [vk for vk, _ in keys])
            # Never needed to retract from the y=650 Return-to-Game strip fallback.
            self.assertNotIn((0, -65), rel_moves)

        # Sub-case B: MainMenuMicroButton fails to close -> falls back to Continue AND retracts upward.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            menu_open = [True]
            rel_moves = []
            phase = ['main']
            cont_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(*SCREEN_MENU_RETURN_BUTTON),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonContinue'),
            )
            main_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(*SCREEN_MAIN_MENU_BUTTON),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )

            class FakeBackendB:
                def send_key(self, vk, down):
                    pass

                def move_mouse_rel(self, dx, dy):
                    rel_moves.append((dx, dy))
                    (main_world if phase[0] == 'main' else cont_world).move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if phase[0] == 'main':
                            # Simulate MainMenuMicroButton click not closing menu -> triggers fallback.
                            phase[0] = 'continue'
                        else:
                            menu_open[0] = False

                def modifier_held(self):
                    return False

            def decode_b(_im):
                w = main_world if phase[0] == 'main' else cont_world
                st = w.read(dict(game_menu=menu_open[0], combat=True))
                now[0] = max(now[0], w.now)
                return st

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (20, 20, 20)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_b,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='close_menu_fallback',
                run_dir=Path(tmp) / 'run_b',
                telemetry=tel,
                input_backend=FakeBackendB(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                after = _close_game_menu(
                    rt,
                    active=lambda: True,
                    strip_nudge=lambda dx, dy: rt.move_mouse_rel(dx, dy, require_fresh=False),
                )
            self.assertFalse(after['game_menu'])
            self.assertIn((0, -65), rel_moves)

    def test_logout_via_menu_ui_error_and_ambush_closes_menu_counterattacks_and_rests_below_60pct(self):
        from wowclient.constants import VK_0

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            keys = []
            menu_open = [False]
            logged_out = [False]
            ambush_triggered = [False]
            combat = [False]
            ui_errors = [0]
            hp = [155]  # Starts healthy (77.5% >= 70%) so ambush counterattack is eligible; drops to 95 (<60%) during fight.
            max_hp = 200
            target_hp = [137]
            xp = [7479]
            ev_serial = [10]
            events = []
            logout_clicks = [0]
            main_menu_clicks = [0]

            main_world = FakeCursorWorld(
                start_xy=(400, 400),
                target_xy=screen_to_raw_ui(1285, 1055),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('MainMenuMicroButton'),
            )
            logout_world = FakeCursorWorld(
                start_xy=screen_to_raw_ui(1285, 1055),
                target_xy=screen_to_raw_ui(960, 574),
                gain=(1.5, -1.5),
                focus_field='mouse_focus_hash',
                focus_hash=name_hash('GameMenuButtonLogout'),
            )
            ref_img = Image.new('RGB', (1920, 1080), (40, 50, 60))
            menu_img = Image.new('RGB', (1920, 1080), (10, 10, 10))
            px = menu_img.load()
            for row_y in (360, 410, 460, 510, 574, 624, 674):
                for rx in range(880, 1040):
                    for rdy in range(-5, 6):
                        px[rx, row_y + rdy] = (180, 20, 20)

            def active_world():
                # While in combat with menu open, _close_game_menu aims MainMenuMicroButton!
                if menu_open[0] and not combat[0] and not (ambush_triggered[0] and ui_errors[0] > 0 and hp[0] < 136):
                    return logout_world
                return main_world

            class FakeBackend:
                def send_key(self, vk, down):
                    keys.append((vk, down))
                    if vk == VK_F6 and down and combat[0] and not menu_open[0]:
                        ev_serial[0] += 1
                        events.append(dict(
                            serial=ev_serial[0],
                            kind=EVENT_CAST_START,
                            spell=SPELL_FIREBALL,
                            at=main_world.seq * 100,
                            reason=0,
                        ))
                        target_hp[0] = 0
                        combat[0] = False
                        hp[0] = 95  # Took melee hit during fight -> 47.5% (<60%) triggers post-combat rest!
                        xp[0] += 88
                    elif vk == VK_0 and down and not combat[0]:
                        # Eating food restores HP above 68% threshold.
                        hp[0] = 160

                def move_mouse_rel(self, dx, dy):
                    active_world().move_rel(dx, dy)

                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        if active_world() is main_world:
                            main_menu_clicks[0] += 1
                            menu_open[0] = not menu_open[0]
                        else:
                            logout_clicks[0] += 1
                            if not ambush_triggered[0]:
                                # Clicking Logout in combat fails with UI_ERROR ("cannot logout in combat")
                                # and GameMenu stays open while ambushed!
                                ambush_triggered[0] = True
                                ui_errors[0] += 1
                                combat[0] = True
                                menu_open[0] = True
                            else:
                                menu_open[0] = False
                                logged_out[0] = True

                def modifier_held(self):
                    return False

            def capture():
                if logged_out[0]:
                    return ref_img
                return menu_img if menu_open[0] else Image.new('RGB', (1920, 1080), (20, 20, 20))

            def decode_fake(_im):
                if logged_out[0]:
                    raise ValueError('telemetry absent on character selection')
                w = active_world()
                extra = dict(
                    game_menu=menu_open[0],
                    combat=combat[0],
                    health=hp[0],
                    max_health=max_hp,
                    ui_errors=ui_errors[0],
                    xp=xp[0],
                    consumables_telemetry=True,
                    has_food=True,
                    event_serial=ev_serial[0],
                    events=events[-4:],
                )
                if combat[0]:
                    extra.update(
                        target_guid='0xLOGOUT_WOLF',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=7,
                        target_health=target_hp[0],
                        target_max_health=137,
                        target_attacking_player=True,
                        spell_range=1,
                        attacker_guid='0xLOGOUT_WOLF',
                        attacker_serial=1,
                        attacker_at=(w.seq + 1) * 100,
                    )
                st = w.read(extra)
                now[0] = max(now[0], w.now)
                return st

            tel = TelemetryReader(
                capture=capture,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='logout_ui_error_ambush_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rec = logout_via_menu(
                    rt,
                    selection_reference=ref_img,
                    defend_on_combat=True,
                    action_bar=ActionBarConfig(fire_blast_key=None, food_key=VK_0),
                    lease_type=InstantLease,
                )
            self.assertEqual(rec['result'], 'character_selection_confirmed', rec)
            self.assertTrue(rec.get('logout_ui_error'), rec)
            self.assertTrue(rec.get('post_combat_rested'), rec)
            # Only 2 Logout clicks total (1 interrupted by combat+ui_error, 1 clean retry after fight+eat).
            self.assertEqual(logout_clicks[0], 2)
            # MainMenuMicroButton clicked 3 times: open -> close on ambush -> re-open after fight+eat.
            self.assertEqual(main_menu_clicks[0], 3)
            self.assertEqual(len(rec['ambushes']), 1)
            self.assertEqual(rec['ambushes'][0]['actions'], ['fight'])
            self.assertEqual(rec['ambushes'][0]['xp_gain'], 88)
            self.assertIn(VK_0, [vk for vk, down in keys if down])
            self.assertGreaterEqual(hp[0], 136)
            self.assertNotIn(VK_ESCAPE, [vk for vk, _ in keys])

    def test_patrol_ensure_in_field_enters_directly_from_duskwood_west_bank_logout_zone(self):
        from unittest.mock import MagicMock
        from wowclient.constants import DUSKWOOD_XY_RATIO, HASH_ZONE_DUSKWOOD
        from wowclient.navigation import (
            duskwood_nw_escape_bounds,
            duskwood_nw_escape_heading,
            duskwood_nw_safe_start_corridor,
            forward_vector,
            heading_to,
        )
        from wowclient.patrol import (
            DUSKWOOD_NW_BOX,
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
            PatrolConfig,
            run_patrol,
        )

        # Safe logout points (0.1209, 0.4255), (0.1226, 0.4437), (0.1060, 0.4400) are inside the safe start corridor,
        # whereas Raven Hill Cemetery (0.1450, 0.4350) and deep south (0.1226, 0.4650) are rejected.
        for ok_pt in ((0.1209, 0.4255), (0.1226, 0.4437), (0.1060, 0.4400)):
            self.assertTrue(duskwood_nw_safe_start_corridor(
                make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=ok_pt[0], pos_y=ok_pt[1])
            ), ok_pt)
        for bad_pt in ((0.1450, 0.4350), (0.1226, 0.4650), (0.0820, 0.3400)):
            self.assertFalse(duskwood_nw_safe_start_corridor(
                make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=bad_pt[0], pos_y=bad_pt[1])
            ), bad_pt)

        # Starting patrol directly at (0.1226, 0.4437) must walk straight back into DUSKWOOD_NW_POLYGON.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            pos = [0.1226, 0.4437]
            facing = [math.pi]
            goal_p0 = DUSKWOOD_NW_LOOP[0]  # (0.1180, 0.4120)

            class FakeWalkBackend:
                def send_key(self, vk, down):
                    if vk in (0x25, 0x27) and not down:
                        facing[0] = heading_to((pos[0], pos[1]), goal_p0, xy_ratio=DUSKWOOD_XY_RATIO)
                    elif vk == VK_W and down:
                        dx, dy = forward_vector(facing[0], DUSKWOOD_XY_RATIO)
                        pos[0] += dx * 0.012
                        pos[1] += dy * 0.012

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_walk(_im):
                seq[0] += 1
                now[0] += 0.25
                return make_state(
                    sequence=seq[0],
                    game_ms=seq[0] * 250,
                    map_id=0,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    subzone_hash=23491,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    frost_armor=True,
                    arcane_intellect=True,
                    health=400,
                    max_health=400,
                    power=600,
                    max_power=600,
                )

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_walk,
                clock=lambda: now[0],
            )
            cfg = PatrolConfig(
                waypoints=DUSKWOOD_NW_LOOP,
                bounds_box=DUSKWOOD_NW_BOX,
                bounds_polygon=DUSKWOOD_NW_POLYGON,
                bounds_exclusions=DUSKWOOD_NW_EXCLUSIONS,
                zone_hash=HASH_ZONE_DUSKWOOD,
                allowed_subzones=None,
                time_budget_s=6.0,
                arrival_radius=0.0028,
                return_to_field_radius=0.055,
            )
            with ClientRuntime(
                run_name='duskwood_safe_start_patrol',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=FakeWalkBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                summary = run_patrol(
                    rt,
                    cfg,
                    escape_heading_fn=duskwood_nw_escape_heading,
                    escape_bounds_fn=duskwood_nw_escape_bounds,
                    lease_type=InstantLease,
                )
            self.assertNotEqual(summary['result'], 'outside_patrol_bounds', summary)
            return_legs = [leg for leg in summary['legs'] if leg.get('kind') == 'return_to_field']
            self.assertGreaterEqual(len(return_legs), 1, summary)
            self.assertTrue(return_legs[0]['safe_start_corridor'], return_legs[0])
            self.assertTrue(return_legs[0]['reached'], return_legs[0])
            self.assertLessEqual(pos[1], 0.4220)

        # Starting inside Raven Hill Cemetery exclusion (0.1450, 0.4350) must still be rejected.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]

            def decode_bad(_im):
                seq[0] += 1
                now[0] += 0.10
                return make_state(
                    sequence=seq[0],
                    game_ms=seq[0] * 100,
                    map_id=0,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    subzone_hash=23491,
                    pos_x=0.1450,
                    pos_y=0.4350,
                )

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_bad,
                clock=lambda: now[0],
            )
            cfg = PatrolConfig(
                waypoints=DUSKWOOD_NW_LOOP,
                bounds_box=DUSKWOOD_NW_BOX,
                bounds_polygon=DUSKWOOD_NW_POLYGON,
                bounds_exclusions=DUSKWOOD_NW_EXCLUSIONS,
                zone_hash=HASH_ZONE_DUSKWOOD,
                allowed_subzones=None,
                time_budget_s=6.0,
            )
            with ClientRuntime(
                run_name='duskwood_bad_start_patrol',
                run_dir=Path(tmp) / 'run_bad',
                telemetry=tel,
                input_backend=MagicMock(modifier_held=lambda: False),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                summary = run_patrol(
                    rt,
                    cfg,
                    escape_heading_fn=duskwood_nw_escape_heading,
                    escape_bounds_fn=duskwood_nw_escape_bounds,
                    lease_type=InstantLease,
                )
            self.assertEqual(summary['result'], 'outside_patrol_bounds', summary)

    def test_escape_heading_continuity_never_reverses_over_90_deg_across_rounds_and_regions(self):
        from unittest.mock import patch
        from client_forward_escape import angle_error
        from wowclient.constants import DUSKWOOD_XY_RATIO, HASH_ZONE_DUSKWOOD
        from wowclient.navigation import (
            clamp_escape_heading,
            duskwood_nw_escape_bounds,
            duskwood_nw_escape_heading,
            forward_vector,
        )
        from wowclient.recovery import _heading_fn_for_attempt

        # 1. duskwood_nw_escape_heading across all regions & attempts must NEVER tilt north (vy < 0)
        # and must keep consecutive transitions strictly <= 90 deg (pi/2).
        sample_pts = (
            (0.245, 0.265),  # Lupos bypass
            (0.195, 0.285),  # North arm
            (0.145, 0.290),  # Inner elbow
            (0.110, 0.330),  # Upper west bank (former attempt=2 north reversal bug!)
            (0.114, 0.380),  # Mid-lower west bank
            (0.094, 0.415),  # Hugging west river bank
            (0.105, 0.438),  # Near West Bridge south edge (former attempt=0/2 north reversal bug!)
            (0.122, 0.445),  # South west-bank logout zone
        )
        for pt in sample_pts:
            st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=pt[0], pos_y=pt[1])
            prev_h = None
            for attempt in range(8):
                h = duskwood_nw_escape_heading(st, attempt=attempt, prev_heading=prev_h)
                _vx, vy = forward_vector(h, DUSKWOOD_XY_RATIO)
                self.assertGreaterEqual(vy, -1e-6, (pt, attempt, h, vy))
                if prev_h is not None:
                    self.assertLessEqual(abs(angle_error(h, prev_h)), math.pi / 2 + 1e-6, (pt, attempt, prev_h, h))
                prev_h = h

        # 2. _heading_fn_for_attempt must clamp both attempt-aware and non-attempt-aware reversals <= 90 deg.
        reversing_fn = lambda _s, *, attempt=0: (math.pi if attempt % 2 == 0 else 0.0)
        st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.114, pos_y=0.380)
        h0 = _heading_fn_for_attempt(reversing_fn, 0, prev_heading=None)(st)
        h1 = _heading_fn_for_attempt(reversing_fn, 1, prev_heading=h0)(st)
        self.assertLessEqual(abs(angle_error(h1, h0)), math.pi / 2 + 1e-6)
        # Non-attempt-aware function across consecutive attempts must also stay <= 90 deg.
        const_fn = lambda _s: math.pi
        prev_h = None
        for att in range(8):
            h = _heading_fn_for_attempt(const_fn, att, prev_heading=prev_h)(st)
            if prev_h is not None:
                self.assertLessEqual(abs(angle_error(h, prev_h)), math.pi / 2 + 1e-6)
            prev_h = h

        # 3. ensure_safe_finish multi-round escape with a 180-deg-flipping heading_fn NEVER turns >90 deg.
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            pos = [0.114, 0.360]
            facing = [math.pi]
            combat = [True]
            rounds_seen = [0]
            headings_executed = []

            class TurningBackend:
                def send_key(self, vk, down):
                    if vk == 0x25 and down:
                        facing[0] = (facing[0] + 0.35) % math.tau
                    elif vk == 0x27 and down:
                        facing[0] = (facing[0] - 0.35) % math.tau
                    elif vk == VK_W and down:
                        dx, dy = forward_vector(facing[0], DUSKWOOD_XY_RATIO)
                        pos[0] += dx * 0.004
                        pos[1] += dy * 0.004
                        rounds_seen[0] += 1
                        if rounds_seen[0] >= 5:
                            combat[0] = False

                def move_mouse_rel(self, dx, dy):
                    pass

                def mouse_button(self, btn, down):
                    pass

                def modifier_held(self):
                    return False

            def decode_loop(_im):
                seq[0] += 1
                now[0] += 0.10
                return make_state(
                    sequence=seq[0],
                    game_ms=seq[0] * 100,
                    map_id=0,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    combat=combat[0],
                    health=100,
                    max_health=400,  # < 30% -> triggers retreat immediately
                    power=400,
                    target_guid='0xELITE',
                    target_exists=True,
                    target_attackable=True,
                    target_dead=False,
                    target_class=2,  # Elite -> forces retreat
                    target_level=35,
                    target_health=900,
                    target_max_health=900,
                    attacker_guid='0xELITE',
                    attacker_serial=1,
                    attacker_at=seq[0] * 100,
                )

            # Force turn_and_confirm to succeed immediately with the exact requested target heading.
            orig_turn = wowclient.combat.turn_and_confirm

            def snap_turn(goal, st_in, **kw):
                headings_executed.append(goal % math.tau)
                facing[0] = goal % math.tau
                return dict(st_in, facing=facing[0]), [dict(key=37, duration=0.05, game_ms=st_in['game_ms'])]

            tel = TelemetryReader(
                capture=lambda: Image.new('RGB', (1920, 1080), (10, 10, 10)),
                display_check=lambda: dict(ready=True),
                decode_fn=decode_loop,
                clock=lambda: now[0],
            )
            with patch('wowclient.combat.turn_and_confirm', side_effect=snap_turn), \
                 ClientRuntime(
                     run_name='escape_continuity_test',
                     run_dir=Path(tmp) / 'run',
                     telemetry=tel,
                     input_backend=TurningBackend(),
                     clock=lambda: now[0],
                     sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                 ) as rt:
                fin = wowclient.ensure_safe_finish(
                    rt,
                    after='none',
                    escape_heading_fn=reversing_fn,
                    escape_bounds_fn=duskwood_nw_escape_bounds,
                    combat_drain_budget_s=30.0,
                    lease_type=InstantLease,
                )
            self.assertEqual(fin['result'], 'drained_no_logout', fin)
            self.assertGreaterEqual(len(headings_executed), 4, headings_executed)
            for i in range(1, len(headings_executed)):
                step_turn = abs(angle_error(headings_executed[i], headings_executed[i - 1]))
                self.assertLessEqual(step_turn, math.pi / 2 + 1e-6, headings_executed)

    def test_retreat_with_nova_soft_boundary_slides_tangent_under_90_deg_escape_first(self):
        from unittest.mock import patch
        from client_forward_escape import angle_error
        from wowclient.constants import DUSKWOOD_XY_RATIO, HASH_ZONE_DUSKWOOD
        from wowclient.navigation import duskwood_nw_escape_bounds, forward_vector

        class MultiPollLease:
            def __init__(self, send, seconds, press=True):
                self.send = send
                self.seconds = seconds
                self.press = press
                self._polls = 0
                self.expired = self

            def wait(self, _timeout=0.0):
                self._polls += 1
                return self._polls > 80

            def __enter__(self):
                if self.press:
                    self.send(True)
                return self

            def __exit__(self, *_exc):
                self.send(False)

        # Case A: Fleeing NW/N (0.4 rad) inside Duskwood NW touches north river soft edge y_min=0.2520
        # (hard danger y < 0.2500). Must NOT boundary_stop or reverse 180 deg; must slide <=90 deg West
        # along the safe north bank without entering the northern Nazferiti River!
        now = [0.0]
        seq = [1]
        pos = [0.1650, 0.2535]  # Inside bounds, right next to north river y_min=0.2520
        facing = [0.4]  # NNW (dx < 0, dy < 0)
        w_held = [False]
        combat = [True]
        clear_ticks = [0]

        def send_a(vk, down):
            if vk == VK_W:
                w_held[0] = down

        def snap_turn_a(goal, st_in, **_kw):
            facing[0] = goal % math.tau
            return dict(st_in, facing=facing[0]), [dict(key=37, duration=0.05, game_ms=st_in['game_ms'])]

        def read_a():
            seq[0] += 1
            now[0] += 0.20
            if w_held[0]:
                dx, dy = forward_vector(facing[0], DUSKWOOD_XY_RATIO)
                pos[0] += dx * 0.0035
                pos[1] += dy * 0.0035
                # Combat breaks once we slide west along the safe bank past x=0.140.
                if combat[0] and pos[0] <= 0.1400:
                    combat[0] = False
            elif not combat[0]:
                clear_ticks[0] += 1
            return make_state(
                sequence=seq[0],
                game_ms=seq[0] * 200,
                combat=combat[0],
                dead=False,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=facing[0],
                speed=7.0 if w_held[0] else 0.0,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                subzone_hash=23491,
            )

        with patch('wowclient.combat.turn_and_confirm', side_effect=snap_turn_a):
            rec_a = retreat_with_nova(
                read_a(),
                read=read_a,
                send=send_a,
                running=lambda: True,
                heading_fn=lambda _s: 0.4,  # NNW right into north river y_min=0.2520
                in_bounds=duskwood_nw_escape_bounds,
                allow_nova=False,
                max_run_s=20.0,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=MultiPollLease,
            )
        self.assertNotIn('boundary_stop', rec_a, rec_a)
        self.assertTrue(rec_a['combat_exit_passed'], rec_a)
        self.assertGreaterEqual(len(rec_a['boundary_slides']), 1, rec_a)
        for slide in rec_a['boundary_slides']:
            self.assertLessEqual(abs(slide['turn_rad']), math.pi / 2 + 1e-6, slide)
            vx, _vy = forward_vector(slide['to_heading'], DUSKWOOD_XY_RATIO)
            self.assertLess(vx, 0.0, slide)  # Slid westward along safe north bank!
        self.assertLessEqual(pos[0], 0.1400)
        self.assertGreaterEqual(pos[1], 0.2500)  # Never crossed into northern Nazferiti River!

        # Case B: Fleeing South (pi) reaches SW soft edge y_max=0.4480 while combat=True.
        # Escape-first continues south along safe West Bridge road without stopping or reversing north!
        now_b = [0.0]
        seq_b = [1]
        pos_b = [0.1060, 0.4465]
        facing_b = [math.pi]
        w_held_b = [False]
        combat_b = [True]

        def send_b(vk, down):
            if vk == VK_W:
                w_held_b[0] = down

        def snap_turn_b(goal, st_in, **_kw):
            facing_b[0] = goal % math.tau
            return dict(st_in, facing=facing_b[0]), [dict(key=37, duration=0.05, game_ms=st_in['game_ms'])]

        def read_b():
            seq_b[0] += 1
            now_b[0] += 0.20
            if w_held_b[0]:
                dx, dy = forward_vector(facing_b[0], DUSKWOOD_XY_RATIO)
                pos_b[0] += dx * 0.0025
                pos_b[1] += dy * 0.0025
                if combat_b[0] and pos_b[1] >= 0.4560:
                    combat_b[0] = False
            return make_state(
                sequence=seq_b[0],
                game_ms=seq_b[0] * 200,
                combat=combat_b[0],
                dead=False,
                pos_x=pos_b[0],
                pos_y=pos_b[1],
                facing=facing_b[0],
                speed=7.0 if w_held_b[0] else 0.0,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                subzone_hash=23491,
            )

        with patch('wowclient.combat.turn_and_confirm', side_effect=snap_turn_b):
            rec_b = retreat_with_nova(
                read_b(),
                read=read_b,
                send=send_b,
                running=lambda: True,
                heading_fn=lambda _s: math.pi,
                in_bounds=duskwood_nw_escape_bounds,
                allow_nova=False,
                max_run_s=20.0,
                clock=lambda: now_b[0],
                sleep=lambda dt: now_b.__setitem__(0, now_b[0] + dt),
                lease_type=MultiPollLease,
            )
        self.assertNotIn('boundary_stop', rec_b, rec_b)
        self.assertTrue(rec_b['combat_exit_passed'], rec_b)
        self.assertGreaterEqual(len(rec_b['boundary_slides']), 1, rec_b)
        self.assertEqual(rec_b['boundary_slides'][0]['mode'], 'soft_escape_continue', rec_b['boundary_slides'])
        self.assertLessEqual(abs(rec_b['boundary_slides'][0]['turn_rad']), math.pi / 2 + 1e-6)
        self.assertGreaterEqual(pos_b[1], 0.4560)

    def test_flee_only_and_low_hp_or_no_frost_armor_gate_skips_counterattack_in_safe_finish(self):
        from unittest.mock import patch
        from wowclient.constants import EVENT_CAST_SUCCEEDED, SPELL_FROST_NOVA, VK_1, VK_7, VK_W
        from wowclient.navigation import duskwood_nw_escape_bounds, duskwood_nw_escape_heading

        for label, extra_state, flee_flag in (
            ('flee_only_flag', dict(health=217, max_health=217, frost_armor=True), True),
            ('low_hp_below_70pct', dict(health=140, max_health=217, frost_armor=True), False),
            ('no_frost_armor', dict(health=217, max_health=217, frost_armor=False), False),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                now = [100.0]
                seq = [1]
                keys_down = []
                combat = [True]
                pos = [0.1150, 0.3900]
                facing = [math.pi / 2]
                events = []
                ev_serial = [1]
                img = Image.new('RGB', (16, 16), (10, 10, 10))

                class FleeBackend:
                    def send_key(self, vk, down):
                        if down:
                            keys_down.append(vk)
                        if vk == VK_7 and down:
                            ev_serial[0] += 1
                            events.append(dict(
                                serial=ev_serial[0],
                                kind=EVENT_CAST_SUCCEEDED,
                                spell=SPELL_FROST_NOVA,
                                at=int(now[0] * 1000),
                                reason=0,
                            ))
                        elif vk == VK_W and down:
                            pos[0] -= 0.015
                            combat[0] = False

                    def move_mouse_rel(self, *_a): pass
                    def mouse_button(self, *_a): pass
                    def modifier_held(self): return False

                def snap_turn(goal, st_in, **_kw):
                    facing[0] = goal % math.tau
                    return dict(st_in, facing=facing[0]), [dict(key=37, duration=0.05, game_ms=st_in['game_ms'])]

                def decode_fake(_im):
                    seq[0] += 1
                    now[0] += 0.30
                    st = make_state(
                        seq=seq[0],
                        game_ms=int(now[0] * 1000),
                        combat=combat[0],
                        pos_x=pos[0],
                        pos_y=pos[1],
                        facing=facing[0],
                        map_id=0,
                        zone_hash=16437,
                        target_guid='0xWOLF_FLEE',
                        target_exists=combat[0],
                        target_attackable=combat[0],
                        target_class=1,
                        target_level=7,
                        target_health=137,
                        target_max_health=137,
                        spell_range=1,
                        attacker_guid='0xWOLF_FLEE' if combat[0] else ZERO_GUID,
                        attacker_serial=1 if combat[0] else 0,
                        attacker_at=int(now[0] * 1000),
                        event_serial=ev_serial[0],
                        events=events[-4:],
                        **extra_state,
                    )
                    return st

                tel = TelemetryReader(
                    capture=lambda: img,
                    display_check=lambda: dict(ready=True),
                    decode_fn=decode_fake,
                    clock=lambda: now[0],
                )
                with patch('wowclient.combat.turn_and_confirm', side_effect=snap_turn), \
                     ClientRuntime(
                         run_name=f'flee_gate_{label}',
                         run_dir=Path(tmp) / 'run',
                         telemetry=tel,
                         input_backend=FleeBackend(),
                         clock=lambda: now[0],
                         sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                     ) as rt:
                    fin = wowclient.ensure_safe_finish(
                        rt,
                        after='none',
                        escape_heading_fn=duskwood_nw_escape_heading,
                        escape_bounds_fn=duskwood_nw_escape_bounds,
                        flee_only=flee_flag,
                        lease_type=InstantLease,
                    )
                self.assertEqual(fin['result'], 'drained_no_logout', (label, fin))
                # Must NEVER press Fireball (VK_1) / counterattack; must press instant Frost Nova (VK_7) + W!
                self.assertNotIn(VK_1, keys_down, (label, keys_down))
                self.assertIn(VK_7, keys_down, (label, keys_down))
                self.assertIn(VK_W, keys_down, (label, keys_down))
                self.assertEqual(fin['ambushes'][0]['decision'], 'flee_only_escape', (label, fin))

    def test_duskwood_west_river_escape_corridor_no_oob_diverging_and_westfall_shore_push(self):
        from unittest.mock import patch
        from client_forward_escape import angle_error
        from wowclient.constants import (
            DUSKWOOD_XY_RATIO,
            EVENT_CAST_SUCCEEDED,
            HASH_ZONE_DUSKWOOD,
            HASH_ZONE_ELWYNN_FOREST,
            HASH_ZONE_WESTFALL,
            SPELL_FROST_NOVA,
            VK_7,
            VK_W,
        )
        from wowclient.navigation import (
            duskwood_nw_escape_bounds,
            duskwood_nw_escape_heading,
            forward_vector,
        )
        from wowclient.patrol import DUSKWOOD_NW_EXCLUSIONS, DUSKWOOD_NW_POLYGON, make_polygon_bounds

        # 1. Strict separation: patrol polygon still enforces x >= 0.095, while escape hard_danger
        #    allows West River (x < 0.088), south West Bridge (y > 0.505), and Westfall / Elwynn.
        in_patrol = make_polygon_bounds(
            DUSKWOOD_NW_POLYGON,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            exclusion_boxes=DUSKWOOD_NW_EXCLUSIONS,
        )
        self.assertFalse(in_patrol(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.085, pos_y=0.400)))
        hard_danger = duskwood_nw_escape_bounds.hard_danger_fn
        self.assertFalse(hard_danger(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.075, pos_y=0.5127)))
        self.assertFalse(hard_danger(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.1014, pos_y=0.5127)))
        self.assertFalse(hard_danger(make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.665, pos_y=0.520)))
        self.assertFalse(hard_danger(make_state(map_id=0, zone_hash=HASH_ZONE_ELWYNN_FOREST, pos_x=0.300, pos_y=0.800)))
        # Elites / cemetery / Forlorn Rowe / Lupos / far-east / north river remain hard danger!
        for bad in ((0.200, 0.420), (0.175, 0.330), (0.2198, 0.2609), (0.280, 0.270), (0.150, 0.240)):
            self.assertTrue(hard_danger(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=bad[0], pos_y=bad[1])), bad)

        # 2. Escape heading on west arm (e.g. corpse 0.1014, 0.5127) and in Westfall is due West (pi/2).
        h_corpse = duskwood_nw_escape_heading(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.1014, pos_y=0.5127))
        self.assertAlmostEqual(angle_error(h_corpse, math.pi / 2), 0.0, places=4)
        h_wf = duskwood_nw_escape_heading(make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.670, pos_y=0.515))
        self.assertAlmostEqual(angle_error(h_wf, math.pi / 2), 0.0, places=4)
        # Sven's Camp band (y=0.340) tilts WSW to clear tents (0.070..0.096, 0.325..0.358).
        h_sven = duskwood_nw_escape_heading(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.1040, pos_y=0.3400))
        vx_s, vy_s = forward_vector(h_sven, DUSKWOOD_XY_RATIO)
        self.assertLess(vx_s, 0.0)
        self.assertGreater(vy_s, 0.0)

        # 3. retreat_with_nova starting outside soft bounds at (0.1014, 0.5127) flees due West across
        #    West River into Westfall (zone_hash=36615) WITHOUT triggering `oob_diverging`, fires
        #    instant Frost Nova (7), and pushes >= 2.5s onto dry Westfall shore!
        class MultiPollLease:
            def __init__(self, send, seconds, press=True):
                self.send = send
                self.press = press
                self._polls = 0
                self.expired = self
            def wait(self, _timeout=0.0):
                self._polls += 1
                return self._polls > 120
            def __enter__(self):
                if self.press:
                    self.send(True)
                return self
            def __exit__(self, *_exc):
                self.send(False)

        now = [0.0]
        seq = [1]
        pos = [0.1014, 0.5127]
        zone = [HASH_ZONE_DUSKWOOD]
        facing = [math.pi / 2]
        w_held = [False]
        combat = [True]
        keys_down = []
        ev_serial = [1]
        events = []

        def send(vk, down):
            if down:
                keys_down.append(vk)
            if vk == VK_W:
                w_held[0] = down
            elif vk == VK_7 and down:
                ev_serial[0] += 1
                events.append(dict(
                    serial=ev_serial[0],
                    kind=EVENT_CAST_SUCCEEDED,
                    spell=SPELL_FROST_NOVA,
                    at=int(now[0] * 1000),
                    reason=0,
                ))

        def snap_turn(goal, st_in, **_kw):
            facing[0] = goal % math.tau
            return dict(st_in, facing=facing[0]), [dict(key=37, duration=0.05, game_ms=st_in['game_ms'])]

        def read():
            seq[0] += 1
            now[0] += 0.25
            if w_held[0]:
                dx, dy = forward_vector(facing[0], DUSKWOOD_XY_RATIO)
                pos[0] += dx * 0.005
                pos[1] += dy * 0.005
                if zone[0] == HASH_ZONE_DUSKWOOD and pos[0] <= 0.072:
                    zone[0] = HASH_ZONE_WESTFALL
                    pos[0] = 0.670
                    pos[1] = 0.520
                    combat[0] = False
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                combat=combat[0],
                dead=False,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=facing[0],
                speed=7.0 if w_held[0] else 0.0,
                map_id=0,
                zone_hash=zone[0],
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        with patch('wowclient.combat.turn_and_confirm', side_effect=snap_turn):
            rec = retreat_with_nova(
                read(),
                read=read,
                send=send,
                running=lambda: True,
                heading_fn=duskwood_nw_escape_heading,
                in_bounds=duskwood_nw_escape_bounds,
                allow_nova=True,
                nova_require_close=False,
                max_run_s=25.0,
                shore_push_s=2.5,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=MultiPollLease,
            )
        self.assertNotIn('boundary_stop', rec, rec)
        self.assertNotEqual(rec.get('boundary_stop_reason'), 'oob_diverging', rec)
        self.assertTrue(rec['combat_exit_passed'], rec)
        self.assertTrue(rec.get('crossed_to_westfall'), rec)
        self.assertGreaterEqual(rec.get('shore_push_s', 0.0), 2.5, rec)
        self.assertEqual(rec['after']['zone_hash'], HASH_ZONE_WESTFALL)
        self.assertIn(VK_7, keys_down)
        self.assertLess(pos[0], 0.650)  # Pushed well onshore west of Westfall east bank!

    def test_accept_corpse_countdown_135s_default_and_gear_damaged_detection(self):
        import inspect
        from wowclient.recovery import _detect_gear_damaged, accept_corpse_popup_servo

        sig = inspect.signature(accept_corpse_popup_servo)
        self.assertGreaterEqual(sig.parameters['countdown_timeout'].default, 135.0)

        # Broken Lv20 gear (517 HP vs 727 intact / 600 level floor) -> gear_damaged=True.
        damaged_floor, d1 = _detect_gear_damaged(make_state(level=20, max_health=517))
        self.assertTrue(damaged_floor, d1)
        self.assertEqual(d1.get('reason'), 'max_health_below_level_floor')

        damaged_drop, d2 = _detect_gear_damaged(make_state(level=20, max_health=620), baseline_max_health=727)
        self.assertTrue(damaged_drop, d2)
        self.assertEqual(d2.get('reason'), 'max_health_dropped')

        ok_intact, d3 = _detect_gear_damaged(make_state(level=20, max_health=727), baseline_max_health=727)
        self.assertFalse(ok_intact, d3)

        # Verify accept_corpse_popup_servo waits through a 120s countdown without timing out!
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            img = Image.new('RGB', (16, 16), (10, 10, 10))
            world = FakeCursorWorld(
                start_xy=(500, 500),
                target_xy=(750, 620),
                gain=(1.5, -1.5),
                focus_field='corpse_popup_focused',
            )
            clicked = [False]

            class CountdownBackend:
                def send_key(self, *_a): pass
                def move_mouse_rel(self, dx, dy): world.move_rel(dx, dy)
                def mouse_button(self, btn, down):
                    if btn == 'left' and not down:
                        clicked[0] = True
                def modifier_held(self): return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.25 if seq[0] < 4 else (1.0 if now[0] < 120.0 else 0.10)
                if clicked[0]:
                    return make_state(seq=seq[0], game_ms=int(now[0] * 1000), dead=False, health=258, max_health=517, level=20)
                popup_state = 1 if now[0] < 120.0 else 2
                st = world.read(dict(
                    dead=True,
                    health=1,
                    max_health=517,
                    level=20,
                    corpse_exists=True,
                    corpse_x=0.1014,
                    corpse_y=0.5127,
                    corpse_popup_state=popup_state,
                    corpse_popup_x=750,
                    corpse_popup_y=620,
                ))
                st['sequence'] = seq[0]
                st['game_ms'] = int(now[0] * 1000)
                return st

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='countdown_120s_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=CountdownBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                res = accept_corpse_popup_servo(rt)
            self.assertEqual(res['result'], 'resurrected', res)
            self.assertGreaterEqual(now[0], 120.0)

    def test_patrol_startup_buffs_and_rests_before_ensure_in_field(self):
        from wowclient.constants import (
            EVENT_CAST_SUCCEEDED,
            HASH_ZONE_DUSKWOOD,
            SPELL_ARCANE_INTELLECT,
            SPELL_FROST_ARMOR,
            VK_0,
            VK_2,
            VK_4,
            VK_W,
        )
        from wowclient.patrol import (
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
        )

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            # Start in Duskwood safe west-bank logout corridor OUTSIDE DUSKWOOD_NW_POLYGON (y=0.435 > 0.422),
            # with missing Frost Armor, missing Arcane Intellect, and half HP (350/727)!
            pos = [0.1180, 0.4350]
            facing = [0.0]
            st_vars = dict(
                health=350,
                max_health=727,
                power=900,
                max_power=1100,
                frost_armor=False,
                arcane_intellect=False,
                eating=False,
                ev_serial=1,
                events=[],
            )
            order = []
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class StartupBackend:
                def send_key(self, vk, down):
                    if not down:
                        return
                    if vk == VK_F2:
                        order.append('frost_armor')
                        st_vars['frost_armor'] = True
                        st_vars['ev_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['ev_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_FROST_ARMOR,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_F3:
                        order.append('arcane_intellect')
                        st_vars['arcane_intellect'] = True
                        st_vars['ev_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['ev_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_ARCANE_INTELLECT,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_0:
                        order.append('eat')
                        st_vars['eating'] = True
                        st_vars['health'] = st_vars['max_health']
                    elif vk == VK_W:
                        order.append('move_into_field')
                        pos[1] = 0.4120

                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_fake(_im):
                seq[0] += 1
                now[0] += 0.20
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000),
                    map_id=0,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    health=st_vars['health'],
                    max_health=st_vars['max_health'],
                    power=st_vars['power'],
                    max_power=st_vars['max_power'],
                    frost_armor=st_vars['frost_armor'],
                    arcane_intellect=st_vars['arcane_intellect'],
                    consumables_telemetry=True,
                    has_food=True,
                    has_water=True,
                    eating=st_vars['eating'],
                    known_spells=[116, 120, 122, 133, 168, SPELL_ARCANE_INTELLECT],
                    event_serial=st_vars['ev_serial'],
                    events=st_vars['events'],
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='patrol_startup_order_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=StartupBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cfg = PatrolConfig(
                    waypoints=DUSKWOOD_NW_LOOP,
                    bounds_polygon=DUSKWOOD_NW_POLYGON,
                    bounds_exclusions=DUSKWOOD_NW_EXCLUSIONS,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    allowed_subzones=None,
                    time_budget_s=6.0,
                )
                res = run_patrol(rt, cfg, lease_type=InstantLease)
            self.assertNotEqual(res['result'], 'outside_patrol_bounds', res)
            self.assertIn('frost_armor', order, order)
            self.assertIn('arcane_intellect', order, order)
            self.assertIn('eat', order, order)
            self.assertIn('move_into_field', order, order)
            # Frost Armor, Arcane Intellect, and Eat MUST all occur BEFORE first movement into the mob field!
            first_move = order.index('move_into_field')
            self.assertLess(order.index('frost_armor'), first_move, order)
            self.assertLess(order.index('arcane_intellect'), first_move, order)
            self.assertLess(order.index('eat'), first_move, order)

    def test_ensure_mage_ready_order_dual_supplies_when_full_and_water_guard(self):
        from wowclient.constants import (
            EVENT_CAST_SUCCEEDED,
            HASH_ZONE_WESTFALL,
            SPELL_ARCANE_INTELLECT,
            SPELL_FROST_ARMOR,
            VK_2,
            VK_4,
            VK_5,
            VK_6,
        )
        from wowclient.recovery import certify_quiet_survival
        from wowclient.targeting import ensure_mage_ready

        # Sub-case A: Full HP/MP (727/727, 1100/1100), dry land, missing buffs AND missing both water & food ->
        # must execute Frost Armor -> Arcane Intellect -> Conjure Water -> Conjure Food in order!
        with tempfile.TemporaryDirectory() as tmp:
            now = [10.0]
            seq = [1]
            order = []
            st_vars = dict(
                health=727,
                max_health=727,
                power=1100,
                max_power=1100,
                frost_armor=False,
                arcane_intellect=False,
                has_water=False,
                has_food=False,
                ev_serial=1,
                events=[],
            )
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class PrepBackend:
                def send_key(self, vk, down):
                    if not down:
                        return
                    if vk == VK_F2:
                        order.append('frost_armor')
                        st_vars['frost_armor'] = True
                        st_vars['ev_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['ev_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_FROST_ARMOR,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_F3:
                        order.append('arcane_intellect')
                        st_vars['arcane_intellect'] = True
                        st_vars['ev_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['ev_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_ARCANE_INTELLECT,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_F4:
                        order.append('conjure_water')
                        st_vars['has_water'] = True
                    elif vk == VK_F5:
                        order.append('conjure_food')
                        st_vars['has_food'] = True

                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_dry(_im):
                seq[0] += 1
                now[0] += 0.20
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000),
                    map_id=0,
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=0.650,
                    pos_y=0.520,
                    speed=0.0,
                    health=st_vars['health'],
                    max_health=st_vars['max_health'],
                    power=st_vars['power'],
                    max_power=st_vars['max_power'],
                    frost_armor=st_vars['frost_armor'],
                    arcane_intellect=st_vars['arcane_intellect'],
                    consumables_telemetry=True,
                    has_water=st_vars['has_water'],
                    has_food=st_vars['has_food'],
                    known_spells=[116, 120, 122, 133, 168, SPELL_ARCANE_INTELLECT],
                    event_serial=st_vars['ev_serial'],
                    events=list(st_vars['events']),
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_dry,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='ensure_mage_ready_full_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=PrepBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rt.wait_ready()
                prep = ensure_mage_ready(rt, lease_type=InstantLease)
            self.assertTrue(prep['ready'], prep)
            self.assertTrue(prep['conjured_water'])
            self.assertTrue(prep['conjured_food'])
            self.assertEqual(order, ['frost_armor', 'arcane_intellect', 'conjure_water', 'conjure_food'])

        # Sub-case B: In water (Westfall river east bank pos_x=0.670) or moving -> refuses cleanly, zero keys.
        with tempfile.TemporaryDirectory() as tmp:
            now = [20.0]
            seq = [1]
            keys_down = []
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class PassiveBackend:
                def send_key(self, vk, down):
                    if down:
                        keys_down.append(vk)
                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_water(_im):
                seq[0] += 1
                now[0] += 0.2
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000),
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=0.670,
                    pos_y=0.520,
                    speed=0.0,
                    consumables_telemetry=True,
                    has_water=False,
                    has_food=False,
                    frost_armor=False,
                    known_spells=[116, 168, SPELL_ARCANE_INTELLECT],
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_water,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='ensure_mage_ready_water_guard',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=PassiveBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rt.wait_ready()
                water_res = ensure_mage_ready(rt, lease_type=InstantLease)
                moving_res = ensure_mage_ready(
                    rt,
                    make_state(pos_x=0.550, pos_y=0.420, speed=7.0, consumables_telemetry=True),
                    lease_type=InstantLease,
                )
            self.assertFalse(water_res['ready'])
            self.assertEqual(water_res['reason'], 'in_water')
            self.assertFalse(moving_res['ready'])
            self.assertEqual(moving_res['reason'], 'moving')
            self.assertEqual(keys_down, [])

        # Sub-case C: certify_quiet_survival on dry Westfall shore with full HP/MP but missing AI + water + food ->
        # invokes ensure_mage_ready to buff AI and conjure both supplies before certifying.
        with tempfile.TemporaryDirectory() as tmp:
            now = [30.0]
            seq = [1]
            order = []
            st_vars = dict(
                frost_armor=True,
                arcane_intellect=False,
                has_water=False,
                has_food=False,
                ev_serial=1,
                events=[],
            )
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class CertBackend:
                def send_key(self, vk, down):
                    if not down:
                        return
                    if vk == VK_F3:
                        order.append('ai')
                        st_vars['arcane_intellect'] = True
                        st_vars['ev_serial'] += 1
                        st_vars['events'] = [dict(
                            serial=st_vars['ev_serial'],
                            kind=EVENT_CAST_SUCCEEDED,
                            spell=SPELL_ARCANE_INTELLECT,
                            at=int(now[0] * 1000),
                            reason=0,
                        )]
                    elif vk == VK_F4:
                        order.append('water')
                        st_vars['has_water'] = True
                    elif vk == VK_F5:
                        order.append('food')
                        st_vars['has_food'] = True
                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            def decode_cert(_im):
                seq[0] += 1
                now[0] += 0.5
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000),
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=0.655,
                    pos_y=0.520,
                    health=727,
                    max_health=727,
                    power=1050,
                    max_power=1100,
                    frost_armor=st_vars['frost_armor'],
                    arcane_intellect=st_vars['arcane_intellect'],
                    consumables_telemetry=True,
                    has_water=st_vars['has_water'],
                    has_food=st_vars['has_food'],
                    known_spells=[116, 168, SPELL_ARCANE_INTELLECT],
                    event_serial=st_vars['ev_serial'],
                    events=list(st_vars['events']),
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_cert,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='certify_dual_supplies_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=CertBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                cert = certify_quiet_survival(rt, required_s=3.0, max_wait_s=30.0, lease_type=InstantLease)
            self.assertTrue(cert['passed'], cert)
            self.assertEqual(order, ['ai', 'water', 'food'])

    def test_retreat_with_nova_west_river_waits_for_dry_land_speed_or_pos_x_with_cap(self):
        from unittest.mock import patch
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_ZONE_WESTFALL, VK_W
        from wowclient.navigation import duskwood_nw_escape_bounds, duskwood_nw_escape_heading

        class MultiPollLease:
            def __init__(self, send, seconds, press=True):
                self.send = send
                self.press = press
                self._polls = 0
                self.expired = self
            def wait(self, _timeout=0.0):
                self._polls += 1
                return self._polls > 200
            def __enter__(self):
                if self.press:
                    self.send(True)
                return self
            def __exit__(self, *_exc):
                self.send(False)

        def run_scenario(mode):
            now = [0.0]
            seq = [1]
            zone = [HASH_ZONE_DUSKWOOD]
            pos = [0.080, 0.420]
            facing = [math.pi / 2]
            w_held = [False]
            combat = [True]
            entered_wf_at = [None]

            def send(vk, down):
                if vk == VK_W:
                    w_held[0] = down

            def snap_turn(goal, st_in, **_kw):
                facing[0] = goal % math.tau
                return dict(st_in, facing=facing[0]), [dict(key=37, duration=0.05, game_ms=st_in['game_ms'])]

            def read():
                seq[0] += 1
                now[0] += 0.25
                spd = 0.0
                if w_held[0]:
                    if zone[0] == HASH_ZONE_DUSKWOOD:
                        pos[0] -= 0.004
                        spd = 4.72
                        if pos[0] <= 0.072:
                            zone[0] = HASH_ZONE_WESTFALL
                            pos[0] = 0.674
                            pos[1] = 0.520
                            combat[0] = False
                            entered_wf_at[0] = now[0]
                    else:
                        dt_wf = now[0] - entered_wf_at[0]
                        if mode == 'speed_recovers_at_5s':
                            # Swimming at 4.72 past 2.5s until t=5.25s when land speed 7.0 resumes at x=0.665
                            pos[0] = max(0.665, 0.674 - 0.0015 * dt_wf)
                            spd = 7.0 if dt_wf >= 5.25 else 4.72
                        elif mode == 'pos_x_reaches_0662':
                            # Speed stays 4.72, but pos_x crosses <= 0.662 at ~4.0s
                            pos[0] = 0.674 - 0.0032 * dt_wf
                            spd = 4.72
                        elif mode == 'stuck_in_water_hits_cap':
                            # Stuck in river bank water (speed=4.72, x=0.668 > 0.662) -> hits 12s cap
                            pos[0] = 0.668
                            spd = 4.72
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000),
                    combat=combat[0],
                    dead=False,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    speed=spd,
                    map_id=0,
                    zone_hash=zone[0],
                )

            with patch('wowclient.combat.turn_and_confirm', side_effect=snap_turn):
                return retreat_with_nova(
                    read(),
                    read=read,
                    send=send,
                    running=lambda: True,
                    heading_fn=duskwood_nw_escape_heading,
                    in_bounds=duskwood_nw_escape_bounds,
                    allow_nova=False,
                    max_run_s=35.0,
                    shore_push_s=2.5,
                    max_shore_push_s=12.0,
                    clock=lambda: now[0],
                    sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                    lease_type=MultiPollLease,
                )

        # A: Keeps pushing past 2.5s while swimming at 4.72, stops once land speed >= 6.5 confirms dry land!
        r_spd = run_scenario('speed_recovers_at_5s')
        self.assertTrue(r_spd.get('crossed_to_westfall'), r_spd)
        self.assertTrue(r_spd.get('westfall_dry_land'), r_spd)
        self.assertGreaterEqual(r_spd.get('shore_push_s', 0.0), 5.0, r_spd)
        self.assertLess(r_spd.get('shore_push_s', 99.0), 12.0, r_spd)

        # B: Confirms dry land once pos_x <= 0.662 even if speed telemetry lags at 4.72.
        r_pos = run_scenario('pos_x_reaches_0662')
        self.assertTrue(r_pos.get('crossed_to_westfall'), r_pos)
        self.assertTrue(r_pos.get('westfall_dry_land'), r_pos)
        self.assertLessEqual(r_pos['after']['pos_x'], 0.662, r_pos)
        self.assertGreater(r_pos.get('shore_push_s', 0.0), 2.5, r_pos)

        # C: Bounded 12s cap prevents infinite hang if snagged in river water.
        r_cap = run_scenario('stuck_in_water_hits_cap')
        self.assertTrue(r_cap.get('crossed_to_westfall'), r_cap)
        self.assertFalse(r_cap.get('westfall_dry_land'), r_cap)
        self.assertTrue(r_cap.get('shore_push_cap_reached'), r_cap)
        self.assertGreaterEqual(r_cap.get('shore_push_s', 0.0), 12.0, r_cap)

    def test_sell_junk_defaults_to_zero_chat_builtin_addon_mode(self):
        import inspect
        from wowclient.cli import build_parser
        from wowclient.town import ReadOnlyLuaMerchantScanner, vendor_sell_junk

        # 1. CLI and vendor_sell_junk permanently default to zero-chat `builtin_addon`.
        args_default = build_parser().parse_args(['sell-junk'])
        self.assertEqual(args_default.scanner_mode, 'builtin_addon')
        args_legacy = build_parser().parse_args(['sell-junk', '--scanner-mode', 'chat_run'])
        self.assertEqual(args_legacy.scanner_mode, 'chat_run')
        self.assertEqual(inspect.signature(vendor_sell_junk).parameters['scanner_mode'].default, 'builtin_addon')

        # 2. Default ReadOnlyLuaMerchantScanner NEVER falls back to `/run` chat typing when strip is absent.
        now = [0.0]
        seq = [0]
        chat_typed = []

        class _NoStripRT:
            running = True
            last_image = object()
            latest = make_state()
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.25
                return make_state(sequence=seq[0], game_ms=seq[0] * 100)
            def tap_key(self, vk):
                chat_typed.append(('tap', vk))
            def type_text(self, text, **_kw):
                chat_typed.append(('type', text))

        def always_missing(_im):
            raise ValueError('no town strip')

        sc = ReadOnlyLuaMerchantScanner(_NoStripRT(), decode_strip=always_missing, builtin_detect_timeout=0.5)
        self.assertEqual(sc.scanner_mode, 'builtin_addon')
        res = sc.setup()
        self.assertFalse(res['ok'], res)
        self.assertEqual(res['mode'], 'builtin_addon')
        self.assertEqual(res['reason'], 'builtin_addon_strip_not_detected')
        self.assertEqual(res['commands'], 0)
        self.assertEqual(chat_typed, [])

    def test_mage_no_overlevel_iron_law_targeting_and_counterattack(self):
        from wowclient.combat import wilderness_counterattack_target
        from wowclient.targeting import TargetPolicy, effective_max_target_level, is_eligible_target

        # 1. Helper enforces configurable `min(policy_max, player_level + max_level_delta)` (default +2).
        self.assertEqual(effective_max_target_level(21, 18), 20)
        self.assertEqual(effective_max_target_level(21, 19), 21)
        self.assertEqual(effective_max_target_level(21, 20), 21)
        self.assertEqual(effective_max_target_level(13, 18), 13)
        self.assertEqual(effective_max_target_level(21, 0), 21)
        # Explicit max_level_delta=1 preserves the strict +1 bound when configured.
        self.assertEqual(effective_max_target_level(21, 18, max_level_delta=1), 19)
        self.assertEqual(effective_max_target_level(21, 19, max_level_delta=1), 20)
        self.assertEqual(effective_max_target_level(21, 20, max_level_delta=1), 21)

        # 2. Target eligibility allows up to +2 by default, and +1 when max_target_level_delta=1.
        duskwood_policy = TargetPolicy(min_level=16, max_level=21, max_health=550)
        duskwood_strict = TargetPolicy(min_level=16, max_level=21, max_health=550, max_target_level_delta=1)
        for mob_lvl, exp_default, exp_strict in (
            (18, True, True),
            (19, True, True),
            (20, True, False),
            (21, False, False),
            (22, False, False),
        ):
            st = make_state(
                level=18,
                target_guid='0xF130000100001234',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=mob_lvl,
                target_health=450,
                target_max_health=450,
                spell_range=1,
            )
            self.assertEqual(is_eligible_target(st, duskwood_policy), exp_default, (mob_lvl, exp_default))
            self.assertEqual(is_eligible_target(st, duskwood_strict), exp_strict, (mob_lvl, exp_strict))

        # 3. Wilderness counterattack obeys configurable `<= player_level + max_level_delta` (default +2).
        for player_lvl, mob_lvl, exp_default, exp_strict in (
            (18, 18, True, True),
            (18, 19, True, True),
            (18, 20, True, False),
            (18, 21, False, False),
            (18, 22, False, False),
            (19, 20, True, True),
            (19, 21, True, False),
            (19, 22, False, False),
            (20, 21, True, True),
            (20, 22, True, False),
            (20, 23, False, False),
        ):
            st = make_state(
                level=player_lvl,
                combat=True,
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=mob_lvl,
                target_health=450,
                target_max_health=450,
                spell_range=1,
            )
            self.assertEqual(wilderness_counterattack_target(st), exp_default, (player_lvl, mob_lvl, exp_default))
            self.assertEqual(
                wilderness_counterattack_target(st, max_level_delta=1),
                exp_strict,
                (player_lvl, mob_lvl, exp_strict),
            )

    def test_westfall_south_polygon_exclusions_escape_and_cli_wiring(self):
        import math
        from unittest import mock
        from client_forward_escape import angle_error
        from wowclient import cli as cli_mod
        from wowclient.cli import build_parser
        from wowclient.constants import (
            HASH_DEFIAS_PILLAGER,
            HASH_DUST_DEVIL,
            HASH_FOE_REAPER_4000,
            HASH_RIVERPAW_MYSTIC,
            HASH_VULTROS,
            HASH_WILD_TURKEY,
            HASH_ZONE_WESTFALL,
        )
        from wowclient.navigation import (
            forward_vector,
            westfall_south_escape_bounds,
            westfall_south_escape_heading,
        )
        from wowclient.patrol import (
            WESTFALL_SOUTH_EXCLUSIONS,
            WESTFALL_SOUTH_POLYGON,
            WESTFALL_SOUTH_WAYPOINTS,
            make_polygon_bounds,
        )

        # 1. CLI parses --profile westfall-south and has 16 waypoints.
        args = build_parser().parse_args([
            'patrol', '--profile', 'westfall-south', '--frost-rotation', '--weave', '--chase-rng0', '--budget', '300',
        ])
        self.assertEqual(args.profile, 'westfall-south')
        self.assertEqual(len(WESTFALL_SOUTH_WAYPOINTS), 16)

        in_south = make_polygon_bounds(
            WESTFALL_SOUTH_POLYGON,
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
            exclusion_boxes=WESTFALL_SOUTH_EXCLUSIONS,
        )

        # 2. Every waypoint must be strictly inside polygon & escape bounds, outside all exclusion boxes.
        for i, (wx, wy) in enumerate(WESTFALL_SOUTH_WAYPOINTS):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=wx, pos_y=wy)
            self.assertTrue(in_south(st), f'westfall-south P{i} {(wx, wy)} must be inside polygon & outside exclusions')
            self.assertTrue(westfall_south_escape_bounds(st), f'westfall-south P{i} {(wx, wy)} must be inside escape bounds')

        # 3. Must strictly reject Moonbrook Pillagers, Dead Acre Defias, Sentinel Hill east fence/Inn,
        #    west Gnoll camp, Dagger Hills southern Gnoll camp/Mystic, and east border river.
        for bad_x, bad_y, label in (
            (0.4626, 0.6735, 'moonbrook_defias_pillager'),
            (0.6050, 0.5925, 'dead_acre_defias_knuckleduster'),
            (0.6061, 0.5820, 'dead_acre_defias_highwayman'),
            (0.5789, 0.5207, 'sentinel_hill_east_fence'),
            (0.5226, 0.5355, 'sentinel_hill_inn_wall'),
            (0.5310, 0.6269, 'west_gnoll_camp'),
            (0.6079, 0.6914, 'dagger_hills_riverpaw_bandit'),
            (0.6084, 0.7259, 'dagger_hills_riverpaw_mystic'),
            (0.6700, 0.6000, 'east_border_river'),
        ):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=bad_x, pos_y=bad_y)
            self.assertFalse(in_south(st), f'{label} {(bad_x, bad_y)} must be rejected by WESTFALL_SOUTH_POLYGON')
            self.assertFalse(westfall_south_escape_bounds(st), f'{label} {(bad_x, bad_y)} must be rejected by escape bounds')

        # 4. Escape headings must flee into open directions (never south into Dagger Hills, never west
        #    into Sentinel Hill east fence or Dead Acre) and strictly enforce <= 90 deg no-reversal clamp.
        #    (a) Southern rim: dy <= 0 (never south into Dagger Hills y>=0.685)
        for sx, sy in ((0.6300, 0.6580), (0.6040, 0.6660), (0.5760, 0.6720), (0.5480, 0.6720)):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=sx, pos_y=sy)
            for attempt in range(4):
                h = westfall_south_escape_heading(st, attempt=attempt)
                _, dy = forward_vector(h)
                self.assertLessEqual(dy, 0.05, f'south rim {(sx, sy)} attempt={attempt} must not flee south into Dagger Hills')
        #    (b) East of Sentinel Hill fence (0.596, 0.532): must flee north (dy < -0.5), never west into fence
        st_fence = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.5960, pos_y=0.5320)
        for attempt in range(4):
            h = westfall_south_escape_heading(st_fence, attempt=attempt)
            _, dy = forward_vector(h)
            self.assertLess(dy, -0.5, f'east-of-fence attempt={attempt} must flee north into open East Hills')
        #    (c) East arm (0.633, 0.582): must flee north (dy < -0.5), never straight west into Dead Acre
        st_east = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.6330, pos_y=0.5820)
        for attempt in range(4):
            h = westfall_south_escape_heading(st_east, attempt=attempt)
            _, dy = forward_vector(h)
            self.assertLess(dy, -0.5, f'east-arm attempt={attempt} must flee north along open east ridge')
        #    (d) <= 90 deg no-reversal clamp across all waypoints and arbitrary prev_heading values
        for wx, wy in WESTFALL_SOUTH_WAYPOINTS:
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=wx, pos_y=wy)
            for prev_h in (0.0, math.pi / 2, math.pi, 3 * math.pi / 2):
                for attempt in range(4):
                    h = westfall_south_escape_heading(st, attempt=attempt, prev_heading=prev_h)
                    delta = abs(angle_error(h, prev_h))
                    self.assertLessEqual(delta, math.pi / 2 + 1e-6, (wx, wy, prev_h, attempt, delta))

        # 5. cmd_patrol wires westfall-south defaults, Frost rotation, exclusions, and escape callbacks.
        captured = {}

        class _FakeRT:
            report = {}

            class _IO:
                @staticmethod
                def capture(*_a, **_kw):
                    pass

            class _Tel:
                @staticmethod
                def capture(*_a, **_kw):
                    return None

            io = _IO()
            telemetry = _Tel()

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def fake_run_patrol(_rt, cfg, *, escape_heading_fn=None, escape_bounds_fn=None):
            captured['cfg'] = cfg
            captured['esc_h'] = escape_heading_fn
            captured['esc_b'] = escape_bounds_fn
            return {'result': 'time_budget_complete'}

        with mock.patch.object(cli_mod.ClientRuntime, 'live', return_value=_FakeRT()), \
             mock.patch.object(cli_mod, 'run_patrol', side_effect=fake_run_patrol), \
             mock.patch.object(cli_mod, '_run_safe_finish', return_value={'result': 'skipped'}), \
             mock.patch.object(cli_mod, '_emit'):
            rc = cli_mod.cmd_patrol(build_parser().parse_args([
                '--after', 'none', 'patrol', '--profile', 'westfall-south', '--budget', '300',
            ]))
        self.assertEqual(rc, 0)
        cfg = captured['cfg']
        self.assertEqual(cfg.waypoints, WESTFALL_SOUTH_WAYPOINTS)
        self.assertEqual(cfg.bounds_polygon, WESTFALL_SOUTH_POLYGON)
        self.assertEqual(cfg.bounds_exclusions, WESTFALL_SOUTH_EXCLUSIONS)
        self.assertEqual(cfg.target_policy.min_level, 14)
        self.assertEqual(cfg.target_policy.max_level, 19)
        self.assertEqual(cfg.target_policy.max_health, 550)
        self.assertTrue(cfg.action_bar.prefer_frostbolt)
        self.assertIs(captured['esc_b'], westfall_south_escape_bounds)
        self.assertIs(captured['esc_h'], westfall_south_escape_heading)
        for h_val in (HASH_WILD_TURKEY, HASH_DUST_DEVIL, HASH_VULTROS, HASH_FOE_REAPER_4000, HASH_DEFIAS_PILLAGER, HASH_RIVERPAW_MYSTIC):
            self.assertIn(h_val, cfg.target_policy.excluded_name_hashes)

    def test_auto_profile_selection_enforces_westfall_until_lv20(self):
        from wowclient.auto import select_auto_profile
        self.assertEqual(select_auto_profile(18), 'westfall-south')
        self.assertEqual(select_auto_profile(19), 'westfall-south')
        self.assertEqual(select_auto_profile(20), 'duskwood-nw')
        self.assertEqual(select_auto_profile(21), 'duskwood-nw')

    def test_extract_life_threatening_events_captures_low_hp_escape_and_death(self):
        from wowclient.auto import extract_life_threatening_events
        patrol_rec = {
            'result': 'time_budget_complete',
            'start': {'max_health': 762},
            'final': {'health': 700, 'max_health': 762, 'dead': False, 'pos_x': 0.62, 'pos_y': 0.55},
            'incidents': [
                {
                    'kind': 'ambush',
                    'source': 'patrol_leg',
                    'decision': 'retreat_multi_add',
                    'actions': ['retreat'],
                    'hp_after': 240,
                    'end_pos': [0.63, 0.54],
                    'at_elapsed_s': 123.4,
                },
                {
                    'kind': 'ambush',
                    'source': 'patrol_leg',
                    'decision': 'fight_single',
                    'actions': ['fight'],
                    'hp_after': 680,
                    'end_pos': [0.62, 0.55],
                    'at_elapsed_s': 200.0,
                },
            ],
            'fights': [
                {'outcome': 'killed', 'hp_after': 650, 'at_elapsed_s': 50.0},
                {'outcome': 'low_hp_retreat', 'hp_after': 190, 'at_elapsed_s': 300.0},
            ],
        }
        recover_rec = {
            'result': 'revived_safe',
            'gear_damaged': True,
            'gear_health_check': {'drop': 200},
            'final': {'health': 350, 'max_health': 562, 'dead': False, 'pos_x': 0.60, 'pos_y': 0.52},
        }
        events = extract_life_threatening_events(patrol_rec, recover_rec, hp_threshold_pct=40.0)
        kinds = [e['kind'] for e in events]
        self.assertIn('low_hp_escape', kinds)
        self.assertIn('low_hp_fight', kinds)
        self.assertIn('gear_damaged', kinds)
        self.assertEqual(len(events), 3)

    def test_auto_leveling_state_machine_handles_bags_full_and_target_level(self):
        from wowclient.auto import AutoConfig, run_auto_leveling
        from wowclient.patrol import PatrolConfig

        now = [0.0]
        cur_state = [make_state(seq=1, level=19, xp=18000, xp_max=19300, health=762, max_health=762, bag_items=70)]

        class _FakeAutoRT:
            running = True
            command = 'run'

            @staticmethod
            def clock():
                return now[0]

            @staticmethod
            def wait_ready():
                return cur_state[0]

            @staticmethod
            def read(allow_ui_open=True):
                return cur_state[0]

        patrol_calls = []
        town_calls = []

        def build_patrol(profile, slice_s, _st):
            return PatrolConfig(time_budget_s=slice_s), (lambda _s: 0.0), (lambda _s: True)

        def fake_patrol(_rt, cfg, **_kw):
            patrol_calls.append(cfg)
            now[0] += 100.0
            if len(patrol_calls) == 1:
                cur_state[0] = make_state(seq=2, level=19, xp=19000, xp_max=19300, health=762, max_health=762, bag_items=72)
                return dict(result='bags_full', elapsed_s=100.0, xp_gain=1000, kills=8, xp_per_hour=36000.0, final=cur_state[0])
            cur_state[0] = make_state(seq=4, level=20, xp=100, xp_max=20800, health=780, max_health=780, bag_items=35)
            return dict(result='target_level_reached', elapsed_s=100.0, xp_gain=400, kills=3, xp_per_hour=14400.0, final=cur_state[0])

        def fake_town(_rt, _st, reason):
            town_calls.append(reason)
            now[0] += 60.0
            cur_state[0] = make_state(seq=3, level=19, xp=19000, xp_max=19300, health=762, max_health=762, bag_items=30)
            return dict(ok=True, final=cur_state[0])

        out = run_auto_leveling(
            _FakeAutoRT(),
            AutoConfig(profile='auto', total_budget_s=1800.0, target_level=20, bag_full_limit=72),
            build_patrol_fn=build_patrol,
            patrol_fn=fake_patrol,
            town_service_fn=fake_town,
        )
        self.assertEqual(out['result'], 'target_level_reached')
        self.assertEqual(len(patrol_calls), 2)
        self.assertEqual(town_calls, ['bags_full'])
        self.assertEqual(out['total_xp_gain'], 1400)
        self.assertEqual(out['total_kills'], 11)
        self.assertEqual(out['deaths'], 0)

    def test_auto_leveling_circuit_breaker_stops_on_max_deaths(self):
        from wowclient.auto import AutoConfig, run_auto_leveling
        from wowclient.patrol import PatrolConfig

        now = [0.0]
        cur_state = [make_state(seq=1, level=19, dead=True, health=0, max_health=762)]

        class _FakeAutoRT:
            running = True
            command = 'run'

            @staticmethod
            def clock():
                return now[0]

            @staticmethod
            def wait_ready():
                return cur_state[0]

            @staticmethod
            def read(allow_ui_open=True):
                return cur_state[0]

        recover_calls = []

        def fake_recover(_rt, _st):
            recover_calls.append(1)
            now[0] += 30.0
            # Revive succeeds first time, then dies again in patrol -> triggers circuit breaker on 2nd death.
            cur_state[0] = make_state(seq=2, level=19, dead=False, health=762, max_health=762)
            return dict(result='revived_safe', gear_damaged=False, final=cur_state[0])

        def fake_patrol(_rt, _cfg, **_kw):
            now[0] += 20.0
            cur_state[0] = make_state(seq=3, level=19, dead=True, health=0, max_health=762)
            return dict(result='player_dead', elapsed_s=20.0, xp_gain=0, kills=0, final=cur_state[0])

        out = run_auto_leveling(
            _FakeAutoRT(),
            AutoConfig(profile='westfall-south', total_budget_s=600.0, max_deaths=2),
            build_patrol_fn=lambda p, s, st: (PatrolConfig(time_budget_s=s), (lambda _s: 0.0), (lambda _s: True)),
            patrol_fn=fake_patrol,
            recover_fn=fake_recover,
        )
        self.assertEqual(out['result'], 'max_deaths_circuit_breaker')
        self.assertEqual(out['deaths'], 2)
        self.assertEqual(len(recover_calls), 1)
        self.assertTrue(any(e['kind'] == 'death' for e in out['life_threatening_events']))

    def test_ensure_safe_finish_promotes_post_logout_command_even_when_after_none(self):
        from unittest import mock
        from wowclient.recovery import ensure_safe_finish
        import wowclient.recovery as rec_mod

        now = [0.0]
        st = make_state(seq=1, combat=False, dead=False, health=700, max_health=762)

        class _FakeRT:
            handed_off = False
            command = 'logout'
            running = False
            latest = st

            @staticmethod
            def clock():
                return now[0]

            @staticmethod
            def sleep(dt):
                now[0] += dt

            @staticmethod
            def phase(_name):
                pass

            @staticmethod
            def read(allow_ui_open=True):
                return st

        ref_img = Image.new('RGB', (16, 16), (0, 0, 0))
        with mock.patch.object(rec_mod, '_read_fresh_for_safety', return_value=st), \
             mock.patch.object(rec_mod, 'logout_via_menu', return_value={'result': 'character_selection_confirmed', 'last_world_frame': st}) as m_logout:
            fin = ensure_safe_finish(_FakeRT(), after='none', selection_reference=ref_img)
        self.assertEqual(fin['after'], 'logout')
        self.assertEqual(fin['result'], 'character_selection_confirmed')
        self.assertEqual(m_logout.call_count, 1)

    def test_cli_auto_parser_wires_defaults(self):
        from wowclient.cli import build_parser, cmd_auto
        args = build_parser().parse_args([
            '--after', 'logout', 'auto', '--profile', 'auto', '--target-level', '20', '--budget', '2100',
        ])
        self.assertIs(args.func, cmd_auto)
        self.assertEqual(args.profile, 'auto')
        self.assertEqual(args.target_level, 20)
        self.assertEqual(args.budget, 2100.0)
        self.assertEqual(args.bag_full_limit, 72)
        self.assertEqual(args.max_deaths, 2)

    def test_extract_life_threatening_events_accepts_real_patrol_schema_fight_log_and_int_fights(self):
        from wowclient.auto import extract_life_threatening_events
        real_like = {
            'result': 'time_budget_complete',
            'fights': 62,
            'xp_total_gain': 5846,
            'kills_with_xp': 55,
            'fight_log': [
                {'outcome': 'killed', 'hp_after': 680, 'at_elapsed_s': 40.0},
                {'outcome': 'multiple_attackers', 'hp_after': 581, 'at_elapsed_s': 1922.9},
            ],
            'incidents': [
                {'kind': 'ambush', 'source': 'patrol_after_fight', 'decision': 'retreat', 'actions': ['retreat'], 'hp_after': 581, 'end_pos': [0.62, 0.53], 'at_elapsed_s': 1948.9},
            ],
            'final': {'health': 762, 'max_health': 762, 'dead': False, 'pos_x': 0.55, 'pos_y': 0.65},
        }
        events = extract_life_threatening_events(real_like)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['kind'], 'emergency_escape')

    def test_acquire_wilderness_attacker_waits_for_charging_mob_to_enter_spell_range(self):
        from wowclient.combat import acquire_wilderness_attacker

        now = [0.0]
        guid = '0xF13000009A002786'
        f1 = make_state(
            seq=1, game_ms=1000, combat=True, level=19, health=747, max_health=762, power=1000,
            target_guid=guid, target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=17, target_health=300, target_max_health=386,
            target_attacking_player=True, attacker_guid=guid, attacker_serial=5, attacker_at=950,
            spell_range=0,
        )
        f2 = dict(f1, sequence=2, game_ms=1200, spell_range=0)
        f3 = dict(f1, sequence=3, game_ms=1400, spell_range=1)
        frames = iter([f2, f3])
        tabs = []

        st, bound, reason = acquire_wilderness_attacker(
            f1,
            read=lambda: next(frames, f3),
            send=lambda vk, down: tabs.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            budget=1.5,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound, guid)
        self.assertEqual(reason, 'attacker_bound')
        self.assertEqual(tabs, [])

        # Elite / overleveled mob still aborts immediately on frame 1 even at spell_range==0.
        elite = dict(f1, seq=10, game_ms=2000, target_level=22)
        _st2, bound2, reason2 = acquire_wilderness_attacker(
            elite,
            read=lambda: elite,
            send=lambda vk, down: tabs.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            budget=1.5,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound2)
        self.assertEqual(reason2, 'attacker_not_eligible')

    def test_patrol_cautious_scan_sweeps_left_right_and_recenters_when_no_target(self):
        import math
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_LEFT, VK_RIGHT, VK_TAB, VK_W
        from wowclient.navigation import angle_error, heading_to
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        class _MultiTickLease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.duration = duration
                self.ticks = 0
                self.expired = self
                self._done = False

            def is_set(self):
                return self._done

            def wait(self, _dt):
                self.ticks += 1
                if self.ticks > 10:
                    self._done = True
                    return True
                return False

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *_exc):
                self.fn(False)

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            pos = [0.5540, 0.4280]
            orig_heading = heading_to(tuple(pos), WESTFALL_FIGURE8_LOOP[1])
            facing = [orig_heading]
            w_held = [False]
            key_events = []
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class _FakeBackend:
                def send_key(self, vk, down):
                    key_events.append((vk, down))
                    if vk == VK_W:
                        w_held[0] = down
                    elif vk == VK_LEFT and down:
                        facing[0] = (facing[0] + 0.96) % math.tau
                    elif vk == VK_RIGHT and down:
                        facing[0] = (facing[0] - 0.96) % math.tau

                def move_mouse_rel(self, _dx, _dy):
                    pass

                def mouse_button(self, _btn, _down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                now[0] += 0.25
                seq[0] += 1
                if w_held[0]:
                    pos[0] = min(0.5690, pos[0] + 0.0005)
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    speed=7.0 if w_held[0] else 0.0,
                    frost_armor=True,
                    arcane_intellect=True,
                    health=777,
                    max_health=777,
                    power=1200,
                    max_power=1200,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='cautious_scan_miss_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=6.0,
                    cruise_heading_tolerance=0.25,
                    enable_cautious_scan=True,
                    cautious_scan_interval_s=1.5,
                    cautious_scan_angle_rad=0.96,
                    skip_arrival_settle=True,
                )
                rec = run_patrol(rt, cfg, lease_type=_MultiTickLease)

            self.assertGreaterEqual(rec['cautious_scans'], 1, rec)
            self.assertEqual(rec['cautious_scan_hits'], 0, rec)
            pressed = [vk for vk, down in key_events if down]
            self.assertIn(VK_LEFT, pressed)
            self.assertIn(VK_RIGHT, pressed)
            self.assertIn(VK_TAB, pressed)
            # Ensure W was never held while turning during cautious scan.
            self.assertFalse(w_held[0])
            # Final heading should be recentered near the patrol leg heading (not stuck off at +-55 deg).
            self.assertLessEqual(abs(angle_error(rec['final']['facing'], orig_heading)), 0.30)

    def test_patrol_cautious_scan_aborts_on_left_hit_and_engages_immediately(self):
        import math
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_LEFT, VK_RIGHT, VK_TAB, VK_W
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )
        from wowclient.targeting import TargetPolicy

        class _MultiTickLease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.ticks = 0
                self.expired = self
                self._done = False

            def is_set(self):
                return self._done

            def wait(self, _dt):
                self.ticks += 1
                if self.ticks > 12:
                    self._done = True
                    return True
                return False

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *_exc):
                self.fn(False)

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [10]
            pos = [0.5540, 0.4280]
            facing = [0.0]
            w_held = [False]
            saw_left_turn = [False]
            tab_after_left = [False]
            mob_dead = [False]
            key_events = []
            mob_guid = '0xF13000009A009999'
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class _FakeBackend:
                def send_key(self, vk, down):
                    key_events.append((vk, down))
                    if vk == VK_W:
                        w_held[0] = down
                    elif vk == VK_LEFT and down:
                        facing[0] = (facing[0] + 0.96) % math.tau
                        saw_left_turn[0] = True
                    elif vk == VK_RIGHT and down:
                        facing[0] = (facing[0] - 0.96) % math.tau
                    elif vk == VK_TAB and down and saw_left_turn[0] and not mob_dead[0]:
                        tab_after_left[0] = True
                    elif vk in (0x31, 0x32, 0x33) and down and tab_after_left[0]:
                        mob_dead[0] = True

                def move_mouse_rel(self, _dx, _dy):
                    pass

                def mouse_button(self, _btn, _down):
                    pass

                def modifier_held(self):
                    return False

            def decode_fake(_im):
                now[0] += 0.25
                seq[0] += 1
                if w_held[0]:
                    pos[0] = min(0.5690, pos[0] + 0.0005)
                has_target = tab_after_left[0] and not mob_dead[0]
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    speed=7.0 if w_held[0] else 0.0,
                    frost_armor=True,
                    arcane_intellect=True,
                    level=20,
                    xp=200 if mob_dead[0] else 100,
                    xp_max=20800,
                    health=777,
                    max_health=777,
                    power=1200,
                    max_power=1200,
                    target_exists=has_target or mob_dead[0],
                    target_guid=mob_guid if (has_target or mob_dead[0]) else '0x0000000000000000',
                    target_attackable=has_target,
                    target_dead=mob_dead[0],
                    target_class=1,
                    target_level=17,
                    target_health=0 if mob_dead[0] else 350,
                    target_max_health=350,
                    spell_range=1 if has_target else 0,
                )

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='cautious_scan_hit_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_FakeBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=5.0,
                    cruise_heading_tolerance=6.3,  # skip initial leg turn; cautious_scan still turns by angle_rad
                    enable_cautious_scan=True,
                    cautious_scan_interval_s=1.0,
                    cautious_scan_angle_rad=0.96,
                    enable_loot=False,
                    target_policy=TargetPolicy(min_level=14, max_level=19, max_health=550),
                )
                # Use normal tolerance for cautious scan? cruise_heading_tolerance=0.25 with aligned start heading:
                # Set facing directly to heading_to(start, first_dest) so leg turn is skipped while cautious scan turns.
                from wowclient.navigation import heading_to
                facing[0] = heading_to(tuple(pos), WESTFALL_FIGURE8_LOOP[1])
                cfg.cruise_heading_tolerance = 0.25
                rec = run_patrol(rt, cfg, lease_type=_MultiTickLease)

            self.assertGreaterEqual(rec['cautious_scans'], 1, rec)
            self.assertEqual(rec['cautious_scan_hits'], 1, rec)
            self.assertGreaterEqual(rec['fights'], 1, rec)
            # Left hit should abort scan before any VK_RIGHT sweep turn.
            right_downs = [vk for vk, down in key_events if down and vk == VK_RIGHT]
            self.assertEqual(right_downs, [], key_events)

    def test_cli_cautious_scan_flag_passes_through_patrol_and_auto(self):
        from wowclient.cli import _build_patrol_spec, build_parser
        from wowclient.patrol import PatrolConfig

        self.assertFalse(PatrolConfig().enable_cautious_scan)
        self.assertEqual(PatrolConfig().cautious_scan_interval_s, 5.0)
        self.assertTrue(PatrolConfig().cautious_scan_alternating)
        self.assertAlmostEqual(PatrolConfig().cautious_scan_angle_rad, 0.96)

        p_default = build_parser().parse_args(['patrol', '--profile', 'westfall-south'])
        self.assertFalse(p_default.cautious_scan)
        p_on = build_parser().parse_args(['patrol', '--profile', 'westfall-south', '--cautious-scan'])
        self.assertTrue(p_on.cautious_scan)

        a_default = build_parser().parse_args(['auto', '--profile', 'westfall-south'])
        self.assertFalse(a_default.cautious_scan)
        a_on = build_parser().parse_args(['auto', '--profile', 'westfall-south', '--cautious-scan'])
        self.assertTrue(a_on.cautious_scan)

        cfg_off, _, _, _ = _build_patrol_spec('westfall-south', cautious_scan=False)
        cfg_on, _, _, _ = _build_patrol_spec('westfall-south', cautious_scan=True)
        self.assertFalse(cfg_off.enable_cautious_scan)
        self.assertTrue(cfg_on.enable_cautious_scan)

    def test_selection_screen_matches_handles_level_up_and_mild_drift_with_bottom_anchors(self):
        from wowclient.recovery import selection_screen_matches

        ref = Image.new('RGB', (1920, 1080), (40, 50, 60))
        # Exact match passes.
        self.assertTrue(selection_screen_matches(ref.copy(), ref))

        # Simulate Level 19 -> Level 20 change in character slot + mild background cloud drift (~3.6 <= 8.0),
        # while bottom static UI anchor buttons (AddOns / Enter World / Back) remain identical.
        lv20 = Image.new('RGB', (1920, 1080), (44, 54, 64))
        lv20.paste((120, 120, 120), (1577, 440, 1711, 485))  # character slot text changed heavily
        for box in ((62, 1005, 198, 1030), (880, 980, 1036, 1004), (1707, 1011, 1850, 1027)):
            lv20.paste((40, 50, 60), box)
        self.assertTrue(selection_screen_matches(lv20, ref))

        # Reject if bottom static anchor (e.g., Enter World button) does not match.
        bad_anchor = lv20.copy()
        bad_anchor.paste((180, 30, 30), (880, 980, 1036, 1004))
        self.assertFalse(selection_screen_matches(bad_anchor, ref))

        # Reject if full-image diff exceeds 8.0 even when bottom anchors match.
        too_different = Image.new('RGB', (1920, 1080), (60, 70, 80))
        for box in ((62, 1005, 198, 1030), (880, 980, 1036, 1004), (1707, 1011, 1850, 1027)):
            too_different.paste((40, 50, 60), box)
        self.assertFalse(selection_screen_matches(too_different, ref))

    def test_selection_screen_matches_accepts_dusk_and_night_sky_drift_with_multi_ui_anchors(self):
        from wowclient.recovery import (
            SELECTION_BOTTOM_ANCHOR_BOXES,
            SELECTION_RIGHT_UI_ANCHOR_BOXES,
            selection_screen_matches,
            selection_screen_metrics,
        )

        ref = Image.new('RGB', (1920, 1080), (40, 50, 60))
        all_anchors = SELECTION_BOTTOM_ANCHOR_BOXES + SELECTION_RIGHT_UI_ANCHOR_BOXES

        # Dusk sky drift (full_diff ~ 11) + character slot level/zone change + minor 6-anchor drift (2.0 <= 4.0).
        dusk = Image.new('RGB', (1920, 1080), (51, 61, 71))
        dusk.paste((130, 130, 130), (1577, 440, 1711, 485))
        for box in all_anchors:
            dusk.paste((42, 52, 62), box)
        self.assertTrue(selection_screen_matches(dusk, ref))
        dusk_metrics = selection_screen_metrics(dusk, ref)
        self.assertTrue(dusk_metrics['matched'], dusk_metrics)
        self.assertEqual(dusk_metrics['tier'], 'multi_ui_lighting', dusk_metrics)
        self.assertFalse(dusk_metrics['has_telemetry_strip'])
        self.assertGreaterEqual(dusk_metrics['full_diff'], 10.0)
        self.assertLessEqual(dusk_metrics['full_diff'], 12.0)
        self.assertLessEqual(dusk_metrics['max_bottom_anchor_diff'], 4.0)
        self.assertLessEqual(dusk_metrics['max_right_ui_anchor_diff'], 4.0)

        # Deep night sky drift (full_diff ~ 28) + character slot change + 6-anchor micro-drift (<= 4.0).
        night = Image.new('RGB', (1920, 1080), (12, 22, 32))
        night.paste((140, 140, 140), (1577, 440, 1711, 485))
        for box in all_anchors:
            night.paste((43, 54, 63), box)  # max channel diff = 4.0
        self.assertTrue(selection_screen_matches(night, ref))
        night_metrics = selection_screen_metrics(night, ref)
        self.assertTrue(night_metrics['matched'], night_metrics)
        self.assertEqual(night_metrics['tier'], 'multi_ui_lighting', night_metrics)
        self.assertGreaterEqual(night_metrics['full_diff'], 25.0)
        self.assertLessEqual(night_metrics['full_diff'], 30.0)

        # Exceeding max_lighting_anchor_diff on any right-column UI anchor must still be rejected.
        drifted_right = dusk.copy()
        drifted_right.paste((46, 56, 66), SELECTION_RIGHT_UI_ANCHOR_BOXES[0])
        self.assertFalse(selection_screen_matches(drifted_right, ref))

    def test_selection_screen_matches_zero_false_positive_on_world_login_and_partial_anchors(self):
        from unittest import mock
        from wowclient.recovery import (
            SELECTION_BOTTOM_ANCHOR_BOXES,
            SELECTION_RIGHT_UI_ANCHOR_BOXES,
            enter_world_from_selection,
            selection_screen_matches,
            selection_screen_metrics,
        )

        ref = Image.new('RGB', (1920, 1080), (40, 50, 60))

        # 1. Layer 0 mutual exclusion: valid live telemetry strip in DEFAULT_TELEMETRY_ROWS
        # immediately returns False even when every UI anchor matches reference pixel-for-pixel.
        world_with_strip = ref.copy()
        payload = bytearray(36)
        payload[0] = 1
        payload[1], payload[2] = 200, 0
        payload[7], payload[8] = 52, 0
        payload[9], payload[10] = 52, 0
        payload[19] = 2
        payload[20] = 1
        payload[35] = sum(payload[:35]) % 256
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)] + [(b, b, b) for b in payload]
        pitch, origin, top, height = 16.875, 28.125, 666, 12
        for idx, color in enumerate(colors):
            left = round(origin + idx * pitch)
            right = round(origin + (idx + 1) * pitch)
            world_with_strip.paste(color, (left, top, right, top + height))
        self.assertFalse(selection_screen_matches(world_with_strip, ref))
        strip_metrics = selection_screen_metrics(world_with_strip, ref)
        self.assertFalse(strip_metrics['matched'], strip_metrics)
        self.assertTrue(strip_metrics['has_telemetry_strip'], strip_metrics)
        self.assertEqual(strip_metrics['tier'], 'telemetry_strip', strip_metrics)

        # 2. Partial anchors: bottom 3 match, but right 3 UI anchors drift >= 20 -> False.
        partial = Image.new('RGB', (1920, 1080), (62, 72, 82))
        for box in SELECTION_BOTTOM_ANCHOR_BOXES:
            partial.paste((40, 50, 60), box)
        self.assertFalse(selection_screen_matches(partial, ref))
        partial_metrics = selection_screen_metrics(partial, ref)
        self.assertFalse(partial_metrics['matched'], partial_metrics)
        self.assertEqual(partial_metrics['tier'], 'mismatch', partial_metrics)
        self.assertGreaterEqual(partial_metrics['max_right_ui_anchor_diff'], 20.0)

        # 3. Full-image diff > 40.0 -> False even when all 6 UI anchors match.
        over_limit = Image.new('RGB', (1920, 1080), (90, 100, 110))
        over_limit.paste((160, 160, 160), (1577, 440, 1711, 485))
        for box in SELECTION_BOTTOM_ANCHOR_BOXES + SELECTION_RIGHT_UI_ANCHOR_BOXES:
            over_limit.paste((40, 50, 60), box)
        self.assertFalse(selection_screen_matches(over_limit, ref))
        over_metrics = selection_screen_metrics(over_limit, ref)
        self.assertFalse(over_metrics['matched'], over_metrics)
        self.assertGreater(over_metrics['full_diff'], 40.0)

        # 4. enter_world_from_selection records lightweight selection_match_metrics on miss.
        for cap_img, expected_strip, expected_tier in (
            (partial, False, 'mismatch'),
            (world_with_strip, True, 'telemetry_strip'),
        ):
            clk = [0.0]

            def tick():
                clk[0] += 0.05
                return clk[0]

            rt = mock.Mock(running=True)
            rt.clock = tick
            rt.sleep = lambda _s: None
            rt.telemetry.display_check.return_value = dict(ready=True)
            rt.telemetry.capture.return_value = cap_img.copy()
            rt.input_backend.modifier_held.return_value = False
            rt.read.side_effect = [
                dict(sequence=10, game_ms=1000, dead=False, chat_open=False, game_menu=False),
                dict(sequence=11, game_ms=1050, dead=False, chat_open=False, game_menu=False),
                dict(sequence=12, game_ms=1100, dead=False, chat_open=False, game_menu=False),
            ]
            rec = enter_world_from_selection(
                rt,
                reference_image=ref,
                desktop_check=lambda: True,
            )
            self.assertFalse(rec['on_selection_screen'], rec)
            self.assertFalse(rec['enter_sent'], rec)
            self.assertEqual(rec['result'], 'entered_alive', rec)
            self.assertIn('selection_match_metrics', rec)
            m = rec['selection_match_metrics']
            self.assertEqual(m['has_telemetry_strip'], expected_strip, m)
            self.assertEqual(m['tier'], expected_tier, m)

    def test_patrol_persists_accumulated_summary_to_runtime_report_on_capture_interrupted(self):
        import json
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.patrol import (
            PatrolConfig,
            WESTFALL_FIGURE8_LOOP,
            WESTFALL_HOTSPOT_POLYGON,
            run_patrol,
        )

        with tempfile.TemporaryDirectory() as tmp:
            rt, _, _ = self._make_resilience_runtime(
                tmp,
                read_side_effects={
                    6: RuntimeError('capture interrupted by external popup'),
                },
                drop_display_on_call=6,
            )
            with rt:
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=5.0,
                    max_transient_recoveries=2,
                )
                with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
                    run_patrol(rt, cfg, lease_type=InstantLease)

            self.assertIn('patrol', rt.report)
            pat = rt.report['patrol']
            self.assertEqual(pat['result'], 'interrupted')
            self.assertIn('capture interrupted', pat['error'])
            self.assertIn('elapsed_s', pat)
            self.assertIn('cautious_scans', pat)
            self.assertIn('cautious_scan_hits', pat)
            # Confirm persisted report.json on disk also preserved patrol summary.
            disk_report = json.loads((Path(tmp) / 'run' / 'report.json').read_text(encoding='utf-8'))
            self.assertIn('patrol', disk_report)
            self.assertEqual(disk_report['patrol']['result'], 'interrupted')

    def test_detour_layer1_jump_clears_small_ledge(self):
        from wowclient.constants import VK_S, VK_SPACE, VK_W
        from wowclient.detour import attempt_detour_unstuck

        sent = []
        pos = [0.5540, 0.4280]
        seq = [1]

        def send(vk, down):
            sent.append((vk, down))
            if vk == VK_SPACE and not down:
                # Hopped cleanly over small wooden stump / ledge.
                pos[1] -= 0.0012

        def read():
            seq[0] += 1
            return make_state(seq=seq[0], pos_x=pos[0], pos_y=pos[1], facing=0.0)

        res = attempt_detour_unstuck(
            make_state(seq=1, pos_x=pos[0], pos_y=pos[1], facing=0.0),
            goal=(0.5540, 0.4150),
            read=read,
            send=send,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['stage'], 'layer1_jump')
        self.assertEqual(res['method'], 'jump_forward')
        self.assertGreaterEqual(res['moved'], 0.0010)
        self.assertIn((VK_W, False), sent)
        self.assertIn((VK_SPACE, False), sent)
        # Never escalated to Layer 2 backoff.
        self.assertNotIn((VK_S, True), sent)
        self.assertEqual(res['attempts'], [])

    def test_detour_layer2_tree_trunk_clears_on_preferred_side(self):
        from wowclient.constants import VK_S, VK_SPACE, VK_W
        from wowclient.detour import attempt_detour_unstuck
        from wowclient.navigation import forward_vector

        sent = []
        # Player facing North (0.0) blocked directly ahead by a tree trunk at (0.5540, 0.4272).
        sim = {'x': 0.5540, 'y': 0.4280, 'facing': 0.0, 'seq': 1, 'jump_done': False}

        def send(vk, down):
            sent.append((vk, down))
            if down:
                return
            if vk == VK_SPACE:
                sim['jump_done'] = True
            elif vk == VK_S:
                fx, fy = forward_vector(sim['facing'])
                sim['x'] -= fx * 0.0007
                sim['y'] -= fy * 0.0007
            elif vk == VK_W:
                if not sim['jump_done']:
                    return  # Layer 1 jump forward blocked by trunk
                fx, fy = forward_vector(sim['facing'])
                # Blocked only when heading straight North near x=0.5540.
                if abs(sim['x'] - 0.5540) < 0.0008 and fy < -0.5:
                    return
                sim['x'] += fx * 0.0040
                sim['y'] += fy * 0.0040

        def fake_turn(goal_facing, state, **kwargs):
            sim['facing'] = goal_facing % math.tau
            return sim['facing'], []

        def read():
            sim['seq'] += 1
            return make_state(seq=sim['seq'], pos_x=sim['x'], pos_y=sim['y'], facing=sim['facing'])

        res = attempt_detour_unstuck(
            make_state(seq=1, pos_x=sim['x'], pos_y=sim['y'], facing=sim['facing']),
            goal=(0.5540, 0.4120),
            read=read,
            send=send,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
            turn_fn=fake_turn,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['stage'], 'layer2_detour')
        self.assertEqual(res['method'], 'detour_left')
        self.assertEqual(res['side'], 'left')
        self.assertLess(res['jump_moved'], 0.00020)
        self.assertGreaterEqual(res['lateral_moved'], 0.0030)
        self.assertGreaterEqual(res['rejoin_moved'], 0.0030)
        self.assertIn((VK_S, False), sent)
        self.assertEqual(len(res['attempts']), 1)
        self.assertEqual(res['attempts'][0]['outcome'], 'cleared')

    def test_detour_layer2_left_wall_switches_to_right_and_clears(self):
        from wowclient.constants import VK_S, VK_SPACE, VK_W
        from wowclient.detour import attempt_detour_unstuck
        from wowclient.navigation import forward_vector

        # Wall blocks both straight North AND anything to the West (left side, x < 0.5538).
        sim = {'x': 0.5540, 'y': 0.4280, 'facing': 0.0, 'seq': 1, 'jump_done': False}

        def send(vk, down):
            if down:
                return
            if vk == VK_SPACE:
                sim['jump_done'] = True
            elif vk == VK_S:
                fx, fy = forward_vector(sim['facing'])
                nx = sim['x'] - fx * 0.0004
                ny = sim['y'] - fy * 0.0004
                if nx >= 0.5536:
                    sim['x'], sim['y'] = nx, ny
            elif vk == VK_W:
                if not sim['jump_done']:
                    return  # jump blocked by wall
                fx, fy = forward_vector(sim['facing'])
                nx = sim['x'] + fx * 0.0040
                ny = sim['y'] + fy * 0.0040
                # Left wall blocks any westward step (fx < -0.2); straight wall blocks North when x < 0.5555.
                if fx < -0.2:
                    return
                if sim['x'] < 0.5555 and fy < -0.5:
                    return
                sim['x'], sim['y'] = nx, ny

        def fake_turn(goal_facing, state, **kwargs):
            sim['facing'] = goal_facing % math.tau
            return sim['facing'], []

        def read():
            sim['seq'] += 1
            return make_state(seq=sim['seq'], pos_x=sim['x'], pos_y=sim['y'], facing=sim['facing'])

        res = attempt_detour_unstuck(
            make_state(seq=1, pos_x=sim['x'], pos_y=sim['y'], facing=sim['facing']),
            goal=(0.5540, 0.4100),
            read=read,
            send=send,
            preferred_side='left',
            sleep=lambda _dt: None,
            lease_type=InstantLease,
            turn_fn=fake_turn,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['stage'], 'layer2_detour')
        self.assertEqual(res['method'], 'detour_right')
        self.assertEqual(res['side'], 'right')
        self.assertEqual(len(res['attempts']), 2)
        self.assertEqual(res['attempts'][0]['side'], 'left')
        self.assertEqual(res['attempts'][0]['outcome'], 'lateral_blocked')
        self.assertEqual(res['attempts'][1]['side'], 'right')
        self.assertEqual(res['attempts'][1]['outcome'], 'cleared')

    def test_detour_layer2_both_sides_blocked_returns_bounded_failure(self):
        from wowclient.detour import attempt_detour_unstuck

        seq = [1]
        turns = []

        def read():
            seq[0] += 1
            return make_state(seq=seq[0], pos_x=0.5540, pos_y=0.4280, facing=0.0)

        def fake_turn(goal_facing, state, **kwargs):
            turns.append(goal_facing)
            return goal_facing, []

        res = attempt_detour_unstuck(
            make_state(seq=1, pos_x=0.5540, pos_y=0.4280, facing=0.0),
            goal=(0.5540, 0.4100),
            read=read,
            send=lambda vk, down: None,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
            turn_fn=fake_turn,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['stage'], 'layer2_failed')
        self.assertEqual(res['method'], 'detour_blocked')
        # Strictly bounded: tried left once + right once, never looped.
        self.assertEqual(len(res['attempts']), 2)
        self.assertEqual([a['side'] for a in res['attempts']], ['left', 'right'])
        self.assertEqual([a['outcome'] for a in res['attempts']], ['lateral_blocked', 'lateral_blocked'])
        self.assertEqual(len(turns), 2)

    def test_detour_aborts_immediately_on_combat_and_stop(self):
        from wowclient.detour import attempt_detour_unstuck

        sent = []
        # Case 1: already in combat -> 0 keys, immediate abort.
        res0 = attempt_detour_unstuck(
            make_state(seq=1, pos_x=0.5540, pos_y=0.4280, combat=True),
            goal=(0.5540, 0.4100),
            read=lambda: make_state(seq=2, pos_x=0.5540, pos_y=0.4280, combat=True),
            send=lambda vk, down: sent.append((vk, down)),
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertFalse(res0['ok'])
        self.assertEqual(res0['stage'], 'aborted_gate')
        self.assertEqual(sent, [])

        # Case 2: combat starts mid-detour (during lateral move) -> aborts before rejoin.
        turns = []
        in_combat = [False]
        seq = [1]

        def send_mid(vk, down):
            sent.append((vk, down))
            if vk == 0x57 and not down and len(turns) == 1:
                in_combat[0] = True

        def read_combat_on_lateral():
            seq[0] += 1
            return make_state(seq=seq[0], pos_x=0.5540, pos_y=0.4280, combat=in_combat[0])

        def fake_turn(goal_facing, state, **kwargs):
            turns.append(goal_facing)
            return goal_facing, []

        res_mid = attempt_detour_unstuck(
            make_state(seq=1, pos_x=0.5540, pos_y=0.4280, facing=0.0),
            goal=(0.5540, 0.4100),
            read=read_combat_on_lateral,
            send=send_mid,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
            turn_fn=fake_turn,
        )
        self.assertFalse(res_mid['ok'])
        self.assertEqual(res_mid['stage'], 'aborted_gate')
        self.assertEqual(len(turns), 1)
        self.assertEqual(res_mid['attempts'][0]['outcome'], 'aborted_lateral')

        # Case 3: running() becomes False mid-detour (after tangent turn) -> immediate abort.
        running_flag = [True]
        turns2 = []

        def fake_turn_stop(goal_facing, state, **kwargs):
            turns2.append(goal_facing)
            running_flag[0] = False
            return goal_facing, []

        res_stop = attempt_detour_unstuck(
            make_state(seq=1, pos_x=0.5540, pos_y=0.4280, facing=0.0),
            goal=(0.5540, 0.4100),
            read=lambda: make_state(seq=2, pos_x=0.5540, pos_y=0.4280, facing=0.0),
            send=lambda vk, down: None,
            running=lambda: running_flag[0],
            sleep=lambda _dt: None,
            lease_type=InstantLease,
            turn_fn=fake_turn_stop,
        )
        self.assertFalse(res_stop['ok'])
        self.assertEqual(res_stop['stage'], 'aborted_gate')
        self.assertEqual(len(turns2), 1)
        self.assertEqual(res_stop['attempts'][0]['outcome'], 'aborted_tangent_turn')

    def test_detour_respects_in_bounds_and_exclusion_boxes(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.detour import attempt_detour_unstuck, pick_detour_side_order
        from wowclient.patrol import make_box_bounds

        # Facing North (0.0) near left edge x=0.5205 of box [0.520, 0.560, 0.400, 0.450]:
        # left tangent goes West (out of bounds), right tangent stays in bounds.
        box_fn = make_box_bounds(
            (0.520, 0.560, 0.400, 0.450),
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
        )
        st_left_edge = make_state(
            pos_x=0.5205, pos_y=0.4300, facing=0.0, zone_hash=HASH_ZONE_WESTFALL,
        )
        order, diag = pick_detour_side_order(
            (0.5205, 0.4300),
            0.0,
            state=st_left_edge,
            in_bounds=box_fn,
        )
        self.assertEqual(order, ['right'])
        self.assertFalse(diag['left']['eligible'])
        self.assertTrue(diag['right']['eligible'])

        # Exclusion box close to right side -> left side must be prioritized first.
        st_center = make_state(
            pos_x=0.5400, pos_y=0.4300, facing=0.0, zone_hash=HASH_ZONE_WESTFALL,
        )
        excl_right = ((0.5455, 0.5550, 0.4200, 0.4400),)
        order_excl, _ = pick_detour_side_order(
            (0.5400, 0.4300),
            0.0,
            state=st_center,
            in_bounds=box_fn,
            exclusion_boxes=excl_right,
            preferred_side='right',
        )
        self.assertEqual(order_excl[0], 'left')

        # Tight corridor where both left and right probes exit bounds -> bounded bounds_blocked.
        tiny_box = make_box_bounds(
            (0.5395, 0.5405, 0.400, 0.450),
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
        )
        res_blocked = attempt_detour_unstuck(
            st_center,
            goal=(0.5400, 0.4100),
            read=lambda: st_center,
            send=lambda vk, down: None,
            in_bounds=tiny_box,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertFalse(res_blocked['ok'])
        self.assertEqual(res_blocked['stage'], 'layer2_bounds_blocked')
        self.assertEqual(res_blocked['method'], 'detour_bounds_blocked')

    def test_walk_to_waypoint_uses_layered_detour_to_bypass_tree(self):
        from wowclient.constants import VK_S, VK_SPACE, VK_W
        from wowclient.navigation import forward_vector, walk_to_waypoint
        import wowclient.detour as detour_mod

        # Tree blocks straight North path when x in [0.5535, 0.5545] and y in [0.4220, 0.4265].
        sim = {'x': 0.5540, 'y': 0.4270, 'facing': 0.0, 'seq': 1, 'now': 0.0}

        def hits_tree(x, y):
            return 0.5535 <= x <= 0.5545 and 0.4220 <= y <= 0.4265

        def send(vk, down):
            if down:
                return
            sim['now'] += 0.1
            if vk == VK_S:
                fx, fy = forward_vector(sim['facing'])
                nx, ny = sim['x'] - fx * 0.0006, sim['y'] - fy * 0.0006
                if not hits_tree(nx, ny):
                    sim['x'], sim['y'] = nx, ny
            elif vk == VK_W:
                fx, fy = forward_vector(sim['facing'])
                step = 0.0040
                nx, ny = sim['x'] + fx * step, sim['y'] + fy * step
                # Check midpoint too so straight walk through tree is blocked.
                mx, my = sim['x'] + fx * (step * 0.5), sim['y'] + fy * (step * 0.5)
                if not hits_tree(nx, ny) and not hits_tree(mx, my):
                    sim['x'], sim['y'] = nx, ny

        def read():
            sim['seq'] += 1
            sim['now'] += 0.05
            return make_state(seq=sim['seq'], pos_x=sim['x'], pos_y=sim['y'], facing=sim['facing'])

        def fake_turn(goal_facing, state, **kwargs):
            sim['facing'] = goal_facing % math.tau
            return sim['facing'], []

        import wowclient.navigation as nav_mod
        orig_nav_turn = nav_mod.turn_to
        orig_det_turn = detour_mod.turn_to
        nav_mod.turn_to = fake_turn
        detour_mod.turn_to = fake_turn
        try:
            res = walk_to_waypoint(
                (0.5540, 0.4200),
                make_state(seq=1, pos_x=sim['x'], pos_y=sim['y'], facing=0.0),
                read=read,
                send=send,
                allowed=lambda s: not s['dead'] and not s['combat'],
                arrival_radius=0.0025,
                timeout=20.0,
                clock=lambda: sim['now'],
                sleep=lambda _dt: None,
                lease_type=InstantLease,
            )
        finally:
            nav_mod.turn_to = orig_nav_turn
            detour_mod.turn_to = orig_det_turn

        self.assertTrue(res.reached)
        self.assertEqual(res.reason, 'arrived')
        self.assertGreaterEqual(len(res.detours), 1)
        self.assertEqual(res.detours[0]['stage'], 'layer2_detour')
        self.assertTrue(res.detours[0]['ok'])

    def test_detour_steep_cliff_slide_back_escalates_to_layer2_and_arrives(self):
        """Regression from Sentinel Hill live cliff test: micro-slide + jump slide-back -> Layer 2 Detour."""
        from wowclient.constants import VK_S, VK_SPACE, VK_W
        from wowclient.navigation import forward_vector, walk_to_waypoint
        import wowclient.detour as detour_mod
        import wowclient.navigation as nav_mod

        # Steep rock cliff blocks North progress for x in [0.5595, 0.5630], y in [0.4840, 0.4900]:
        # pushing straight into it slides slightly sideways (0.00015 > 0.00008) with ~0 goal progress,
        # and jumping slides back down so net goal progress after settle is <= 0.
        sim = {'x': 0.5603, 'y': 0.4904, 'facing': 0.0, 'seq': 1, 'now': 0.0, 'jumping': False}

        def on_cliff(x, y):
            return 0.5598 <= x <= 0.5625 and 0.4868 <= y <= 0.4900

        def send(vk, down):
            if vk == VK_SPACE and down:
                sim['jumping'] = True
                return
            if down:
                return
            sim['now'] += 0.1
            if vk == VK_S:
                fx, fy = forward_vector(sim['facing'])
                sim['x'] -= fx * 0.0006
                sim['y'] -= fy * 0.0006
            elif vk == VK_W:
                fx, fy = forward_vector(sim['facing'])
                nx, ny = sim['x'] + fx * 0.0042, sim['y'] + fy * 0.0042
                mx, my = sim['x'] + fx * 0.0021, sim['y'] + fy * 0.0021
                if on_cliff(nx, ny) or on_cliff(mx, my):
                    if sim['jumping']:
                        # Jump hops then slides slightly back down the rock face.
                        sim['x'] += 0.00010
                        sim['y'] += 0.00018
                        sim['jumping'] = False
                    else:
                        # Micro-slide sideways along cliff contour (>0.00008, ~0 goal progress).
                        sim['x'] -= 0.00010
                        sim['y'] += 0.00004
                else:
                    sim['x'], sim['y'] = nx, ny
                    sim['jumping'] = False

        def read():
            sim['seq'] += 1
            sim['now'] += 0.05
            return make_state(seq=sim['seq'], pos_x=sim['x'], pos_y=sim['y'], facing=sim['facing'], speed=0.0)

        def fake_turn(goal_facing, state, **kwargs):
            sim['facing'] = goal_facing % math.tau
            return sim['facing'], []

        orig_nav_turn = nav_mod.turn_to
        orig_det_turn = detour_mod.turn_to
        nav_mod.turn_to = fake_turn
        detour_mod.turn_to = fake_turn
        try:
            res = walk_to_waypoint(
                (0.5620, 0.4830),
                make_state(seq=1, pos_x=sim['x'], pos_y=sim['y'], facing=0.0),
                read=read,
                send=send,
                allowed=lambda s: not s['dead'] and not s['combat'],
                arrival_radius=0.0025,
                timeout=20.0,
                clock=lambda: sim['now'],
                sleep=lambda _dt: None,
                lease_type=InstantLease,
            )
        finally:
            nav_mod.turn_to = orig_nav_turn
            detour_mod.turn_to = orig_det_turn

        self.assertTrue(res.reached)
        self.assertEqual(res.reason, 'arrived')
        self.assertGreaterEqual(len(res.detours), 1)
        self.assertEqual(res.detours[0]['stage'], 'layer2_detour')
        self.assertTrue(res.detours[0]['ok'])

    def test_train_at_mage_trainer_gossip_btn4_and_school_by_school_zero_skill1_clicks(self):
        from client_live_state import name_hash
        import wowclient.town as town_mod

        # Simulate Lv20 Zaldimar with 2 quests -> GossipTitleButton3 hidden spacer,
        # GossipTitleButton4 is "I am interested in mage training.", followed by
        # 2 schools after Filter: Arcane [100c, 120c], Fire [150c, 180c], then empty.
        sim = {
            'money': 5000,
            'schools': [[100, 120], [150, 180]],
            'active_school_selected': False,
            'clicks': [],
            'sleeps': [],
            'seq': 1,
        }

        class _FakeIO:
            def capture(self, *_args, **_kwargs):
                pass

        class _FakeTel:
            def capture(self):
                return None

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = _FakeIO()
                self.telemetry = _FakeTel()
                self.latest = make_state(seq=1, money=sim['money'])

            def phase(self, _name):
                pass

            def clock(self):
                return float(sim['seq']) * 0.1

            def sleep(self, dt):
                sim['sleeps'].append(dt)

            def read(self, allow_ui_open=True):
                sim['seq'] += 1
                self.latest = make_state(seq=sim['seq'], money=sim['money'])
                return self.latest

        def fake_interact(runtime, npc_name, **kwargs):
            return dict(ok=True, reason='interacted', npc_name=npc_name, state=runtime.read())

        def fake_chat(runtime, text, **kwargs):
            return dict(ok=True, reason='sent', state=runtime.read())

        def fake_click(runtime, target_xy, button_name, **kwargs):
            sim['clicks'].append(button_name)
            st = runtime.read()
            base = dict(
                button_name=button_name,
                expected_hash=name_hash(button_name),
                observed_hash=name_hash(button_name),
                cursor=[0, 0],
                target_raw=[0, 0],
                steps=1,
                state=st,
            )
            # Lv20 double-quest gossip: GossipTitleButton3 is hidden spacer, Btn4 is Train.
            if button_name == 'GossipTitleButton3':
                return dict(base, ok=False, reason='timeout', clicked=False, observed_hash=0)
            if button_name == 'GossipTitleButton4':
                return dict(base, ok=True, reason='clicked', clicked=True)
            if button_name in ('ClassTrainerFrameFilterDropDownButton', 'DropDownList1Button2', 'ClassTrainerFrameCloseButton'):
                return dict(base, ok=True, reason='clicked', clicked=True)
            if button_name == 'ClassTrainerSkill2':
                # Drop any now-empty leading school when user re-clicks Skill2.
                while sim['schools'] and not sim['schools'][0]:
                    sim['schools'].pop(0)
                if not sim['schools']:
                    # No more trainable spells left in any school.
                    sim['active_school_selected'] = False
                    return dict(base, ok=True, reason='clicked', clicked=True)
                sim['active_school_selected'] = True
                return dict(base, ok=True, reason='clicked', clicked=True)
            if button_name == 'ClassTrainerTrainButton':
                if sim['active_school_selected'] and sim['schools'] and sim['schools'][0]:
                    cost = sim['schools'][0].pop(0)
                    sim['money'] -= cost
                    if not sim['schools'][0]:
                        # Current school exhausted; next Train click yields spent == 0.
                        sim['active_school_selected'] = False
                return dict(base, ok=True, reason='clicked', clicked=True)
            return dict(base, ok=False, reason='unexpected_button', clicked=False)

        orig_interact = town_mod.interact_with_target_npc
        orig_chat = town_mod.send_chat_command
        orig_click = town_mod.click_named_button
        town_mod.interact_with_target_npc = fake_interact
        town_mod.send_chat_command = fake_chat
        town_mod.click_named_button = fake_click
        try:
            rt = _FakeRT()
            rec = town_mod.train_at_mage_trainer(rt, max_trains=10, train_interval_s=1.35)
        finally:
            town_mod.interact_with_target_npc = orig_interact
            town_mod.send_chat_command = orig_chat
            town_mod.click_named_button = orig_click

        self.assertEqual(rec['result'], 'trained')
        self.assertEqual(rec['gossip']['button_name'], 'GossipTitleButton4')
        self.assertEqual(rec['spells_trained'], 4)
        self.assertEqual(rec['total_spent'], 550)
        self.assertEqual(sim['money'], 4450)
        # Strict invariant: 0 clicks on ClassTrainerSkill1 (school header).
        self.assertEqual(sim['clicks'].count('ClassTrainerSkill1'), 0)
        # Verify exact Skill2/Train click sequence:
        #   Select Skill2 (School 1) -> Train(100) -> Train(120) -> Train(0, school1 empty)
        #   -> Select Skill2 (School 2) -> Train(150) -> Train(180) -> Train(0, school2 empty)
        #   -> Select Skill2 (empty) -> Train(0, exit)
        train_clicks = [c for c in sim['clicks'] if c.startswith('ClassTrainerSkill') or c == 'ClassTrainerTrainButton']
        self.assertEqual(
            train_clicks,
            [
                'ClassTrainerSkill2',
                'ClassTrainerTrainButton',
                'ClassTrainerTrainButton',
                'ClassTrainerTrainButton',
                'ClassTrainerSkill2',
                'ClassTrainerTrainButton',
                'ClassTrainerTrainButton',
                'ClassTrainerTrainButton',
                'ClassTrainerSkill2',
                'ClassTrainerTrainButton',
            ],
        )
        # Verify Train click interval sleeps are within 1.2-1.5s.
        train_sleeps = [dt for dt in sim['sleeps'] if 1.2 <= dt <= 1.5]
        self.assertEqual(len(train_sleeps), 7)

    def test_trainer_gossip_supports_buttons_1_to_4_and_respects_max_trains(self):
        from client_live_state import name_hash
        import wowclient.town as town_mod

        class _MinimalRT:
            running = True
            def read(self, allow_ui_open=True):
                return make_state(seq=1, money=9000)
            def clock(self):
                return 0.0
            def sleep(self, _dt):
                pass

        # Verify _open_trainer_gossip hits each of GossipTitleButton1..4 accurately
        # without ever touching GossipTitleButton4 when 1-quest GossipTitleButton3 is present.
        for active_buttons, expected_hit in (
            ({'GossipTitleButton1', 'GossipTitleButton2'}, 'GossipTitleButton1'),
            ({'GossipTitleButton1', 'GossipTitleButton3', 'GossipTitleButton4'}, 'GossipTitleButton3'),
            ({'GossipTitleButton1', 'GossipTitleButton2', 'GossipTitleButton4'}, 'GossipTitleButton4'),
            ({'GossipTitleButton2'}, 'GossipTitleButton2'),
        ):
            probed = []

            def fake_click(runtime, target_xy, button_name, **kwargs):
                probed.append(button_name)
                hit = button_name in active_buttons
                return dict(
                    ok=hit,
                    reason='clicked' if hit else 'timeout',
                    button_name=button_name,
                    expected_hash=name_hash(button_name),
                    observed_hash=name_hash(button_name) if hit else 0,
                    cursor=[0, 0],
                    target_raw=[0, 0],
                    clicked=hit,
                    state=runtime.read(),
                )

            orig_click = town_mod.click_named_button
            town_mod.click_named_button = fake_click
            try:
                res, _attempts = town_mod._open_trainer_gossip(_MinimalRT())
            finally:
                town_mod.click_named_button = orig_click

            self.assertIsNotNone(res)
            self.assertTrue(res['ok'])
            self.assertEqual(res['button_name'], expected_hit)
            if expected_hit == 'GossipTitleButton3':
                self.assertNotIn('GossipTitleButton4', probed)

        # Verify max_trains cap stops early with 0 Skill1 clicks.
        money = [5000]
        clicks = []

        class _CapRT(_MinimalRT):
            class io:
                @staticmethod
                def capture(*_a, **_kw):
                    pass
            class telemetry:
                @staticmethod
                def capture():
                    return None
            def read(self, allow_ui_open=True):
                return make_state(seq=1, money=money[0])

        def fake_click_cap(runtime, target_xy, button_name, **kwargs):
            clicks.append(button_name)
            if button_name == 'ClassTrainerTrainButton':
                money[0] -= 200
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())

        orig_click = town_mod.click_named_button
        town_mod.click_named_button = fake_click_cap
        try:
            trained, count, switches = town_mod._train_available_spells_by_school(
                _CapRT(), max_trains=2, train_interval_s=1.25,
            )
        finally:
            town_mod.click_named_button = orig_click

        self.assertEqual(count, 2)
        self.assertEqual(switches, 1)
        self.assertEqual(len(trained), 2)
        self.assertEqual(clicks, ['ClassTrainerSkill2', 'ClassTrainerTrainButton', 'ClassTrainerTrainButton'])

    def test_estimated_water_per_cast_and_conjure_water_batch_two_stacks_at_lv20(self):
        from wowclient.targeting import conjure_water_batch, estimated_water_per_cast

        self.assertEqual(estimated_water_per_cast(20), 2)
        self.assertEqual(estimated_water_per_cast(21), 4)
        self.assertEqual(estimated_water_per_cast(22), 6)
        self.assertEqual(estimated_water_per_cast(19), 20)
        self.assertEqual(estimated_water_per_cast(0), 20)

        now = [0.0]
        seq = [1]
        bar = ActionBarConfig()
        taps = []
        sim = {'power': 1600, 'has_water': False, 'casting_ticks': 0, 'drinking': False}

        class _WaterRT:
            running = True
            observed_max_power = 1600

            @staticmethod
            def clock():
                return now[0]

            @staticmethod
            def sleep(dt):
                now[0] += dt
                if sim['drinking']:
                    sim['power'] = min(1600, sim['power'] + int(dt * 300))

            @staticmethod
            def tap_key(vk):
                taps.append(vk)
                if vk == bar.conjure_water_key:
                    sim['drinking'] = False
                    sim['power'] = max(0, sim['power'] - 180)
                    sim['has_water'] = True
                    sim['casting_ticks'] = 1
                elif vk == bar.water_key:
                    sim['drinking'] = True

            @staticmethod
            def read(allow_ui_open=True):
                seq[0] += 1
                casting = sim['casting_ticks'] > 0
                if casting:
                    sim['casting_ticks'] -= 1
                return make_state(
                    seq=seq[0], level=20, health=777, max_health=777,
                    power=sim['power'], has_water=sim['has_water'],
                    casting=casting, drinking=sim['drinking'],
                    consumables_telemetry=True,
                )

        rt = _WaterRT()
        st0 = rt.read()
        st_after, casts, bottles = conjure_water_batch(
            rt, st0, action_bar=bar, target_bottles=40, deadline=120.0,
        )
        self.assertEqual(casts, 20)
        self.assertEqual(bottles, 40)
        self.assertTrue(st_after['has_water'])
        self.assertGreaterEqual(taps.count(bar.water_key), 2)
        self.assertEqual(taps.count(bar.conjure_water_key), 20)

    def test_cautious_scan_closes_in_on_flank_rng0_mob_and_engages(self):
        from unittest import mock
        import wowclient.patrol as pat_mod

        now = [0.0]
        seq = [1]
        flank_guid = '0xF13000009A004A98'
        sim = {
            'facing': 0.0,
            'pos_x': 0.610,
            'pos_y': 0.600,
            'w_down': False,
            'w_steps': 0,
            'tabbed': False,
            'engaged': [],
            'done': False,
        }

        class _ScanRT:
            running = True
            latest = None
            report = {}

            @staticmethod
            def clock():
                return now[0]

            @staticmethod
            def sleep(dt):
                now[0] += dt

            @staticmethod
            def phase(_name):
                pass

            @staticmethod
            def persist(force=False):
                pass

            @staticmethod
            def clear_attackers():
                pass

            @staticmethod
            def multiple_attackers(_s, _g):
                return False

            @staticmethod
            def send_key(vk, down):
                if vk == VK_W:
                    sim['w_down'] = down
                    if down and sim['tabbed']:
                        sim['w_steps'] += 1
                elif vk == VK_TAB and down:
                    sim['tabbed'] = True

            def read(self, allow_ui_open=True):
                seq[0] += 1
                now[0] += 0.08
                if sim['w_down'] and sim['tabbed']:
                    sim['w_steps'] += 1
                in_rng = 1 if sim['w_steps'] >= 1 else 0
                st = make_state(
                    seq=seq[0], game_ms=seq[0] * 100,
                    level=20, health=777, max_health=777, power=1400,
                    frost_armor=True, arcane_intellect=True,
                    has_water=True, has_food=True, consumables_telemetry=True,
                    zone_hash=HASH_ZONE_ELWYNN_FOREST,
                    pos_x=sim['pos_x'], pos_y=sim['pos_y'], facing=sim['facing'],
                    target_exists=sim['tabbed'] and not sim['done'],
                    target_attackable=sim['tabbed'] and not sim['done'],
                    target_dead=False,
                    target_class=1,
                    target_level=17,
                    target_health=386,
                    target_max_health=386,
                    target_guid=flank_guid if (sim['tabbed'] and not sim['done']) else ZERO_GUID,
                    spell_range=in_rng if (sim['tabbed'] and not sim['done']) else 2,
                )
                self.latest = st
                return st

            def wait_ready(self):
                return self.read()

        rt = _ScanRT()

        def fake_turn(goal_heading, st, **_kw):
            sim['facing'] = goal_heading
            return rt.read(), None

        def fake_engage(st, guid, **_kw):
            sim['engaged'].append(guid)
            sim['done'] = True
            rt.running = False
            return SimpleNamespace(after=rt.read(), outcome='out_of_combat', xp_gain=105, casts=[], facing_turns=[])

        cfg = PatrolConfig(
            waypoints=((0.610, 0.580), (0.610, 0.620)),
            bounds_box=(0.590, 0.630, 0.570, 0.630),
            time_budget_s=30.0,
            enable_cautious_scan=True,
            cautious_scan_interval_s=0.0,
            cautious_scan_close_in_s=2.0,
            target_policy=TargetPolicy(min_level=15, max_level=21, max_health=550),
        )
        with mock.patch.object(pat_mod, 'turn_to', side_effect=fake_turn), \
             mock.patch.object(pat_mod, 'engage_single_target', side_effect=fake_engage):
            out = run_patrol(rt, cfg, lease_type=InstantLease)

        self.assertEqual(sim['engaged'], [flank_guid])
        self.assertGreaterEqual(out['cautious_scans'], 1)
        self.assertGreaterEqual(out['cautious_scan_close_ins'], 1)
        self.assertGreaterEqual(out['cautious_scan_hits'], 1)


class DuskwoodFixesAndPluggableSkillsTests(unittest.TestCase):
    def test_duskwood_east_bank_river_return_from_river_and_westfall(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_ZONE_WESTFALL, VK_W
        from wowclient.navigation import (
            EAST_HEADING,
            is_duskwood_east_dry_land,
            needs_duskwood_east_bank_return,
            swim_to_duskwood_east_bank,
        )

        # River in Duskwood (x < 0.095) and crossed into Westfall both trigger east return.
        self.assertTrue(needs_duskwood_east_bank_return(
            make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.042, pos_y=0.310)
        ))
        self.assertTrue(needs_duskwood_east_bank_return(
            make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.642, pos_y=0.363)
        ))
        self.assertFalse(needs_duskwood_east_bank_return(
            make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.105, pos_y=0.310)
        ))
        self.assertTrue(is_duskwood_east_dry_land(
            make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.101, pos_y=0.310)
        ))

        # Simulate starting in Westfall east shore (36615, x=0.655), swimming east into Duskwood river,
        # and reaching Duskwood east dry land (16437, x >= 0.100).
        now = [0.0]
        seq = [1]
        sim = dict(zone=HASH_ZONE_WESTFALL, x=0.655, y=0.365, facing=math.pi / 2, speed=0.0, w_held=False)
        keys = []

        class _SwimRT:
            running = True
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def phase(self, _p):
                pass
            def send_key(self, vk, down):
                keys.append((vk, down))
                if vk in (0x25, 0x27) and not down:
                    sim['facing'] = EAST_HEADING
                elif vk == VK_W:
                    sim['w_held'] = bool(down)
                    sim['speed'] = 4.7 if down else 0.0
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.15
                if sim['w_held']:
                    if sim['zone'] == HASH_ZONE_WESTFALL:
                        sim['x'] += 0.015
                        if sim['x'] >= 0.690:
                            sim['zone'] = HASH_ZONE_DUSKWOOD
                            sim['x'] = 0.045
                    else:
                        sim['x'] += 0.018
                        if sim['x'] >= 0.100:
                            sim['speed'] = 7.0
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=sim['zone'],
                    pos_x=sim['x'],
                    pos_y=sim['y'],
                    facing=sim['facing'],
                    speed=sim['speed'],
                )

        rt = _SwimRT()
        rr = swim_to_duskwood_east_bank(rt, rt.read(), budget_s=20.0, lease_type=InstantLease)
        self.assertTrue(rr['needed'])
        self.assertTrue(rr['arrived'])
        self.assertEqual(rr['reason'], 'arrived_east_dry_land')
        self.assertEqual(rr['end_zone'], HASH_ZONE_DUSKWOOD)
        self.assertGreaterEqual(rr['end_pos'][0], 0.100)
        self.assertIn((VK_W, True), keys)

    def test_logout_via_menu_blocks_in_water_and_returns_east_before_logout(self):
        from unittest import mock
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_ZONE_ELWYNN_FOREST
        from wowclient.navigation import duskwood_nw_escape_bounds
        from wowclient.recovery import logout_via_menu
        import wowclient.recovery as rec_mod

        now = [0.0]
        seq = [1]

        class _WaterRT:
            running = True
            handed_off = False
            command = 'run'
            latest = None
            telemetry = SimpleNamespace(
                expected_player_guid=PLAYER_GUID_PROBEHUMAN,
                display_check=lambda: dict(ready=True),
                capture=lambda: None,
            )
            io = SimpleNamespace(capture=lambda *a, **k: True)
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def phase(self, _p):
                pass
            def can_send_input(self):
                return True
            def send_key(self, _vk, _down):
                pass
            def move_mouse_rel(self, _dx, _dy, require_fresh=True):
                pass
            def click_mouse(self, _btn):
                raise AssertionError('must never click logout menu while in water')
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.05
                st = make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_ELWYNN_FOREST,
                    pos_x=0.50,
                    pos_y=0.50,
                    swimming=True,
                )
                self.latest = st
                return st

        rt = _WaterRT()
        out = logout_via_menu(
            rt,
            selection_reference=object(),
            defend_on_combat=False,
            max_combat_retries=0,
            lease_type=InstantLease,
        )
        self.assertEqual(out['result'], 'logout_blocked_in_water')

        # In Duskwood NW mode, if stranded in West River (x=0.05), logout_via_menu must call
        # swim_to_duskwood_east_bank first before attempting menu clicks.
        swim_called = []

        def fake_swim(_rt, st, **_kw):
            swim_called.append(st['pos_x'])
            return dict(
                needed=True,
                arrived=False,
                reason='budget_exhausted',
                after=dict(st, pos_x=0.070, zone_hash=HASH_ZONE_DUSKWOOD, in_water=True),
            )

        class _DuskWaterRT(_WaterRT):
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.05
                st = make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    pos_x=0.050,
                    pos_y=0.310,
                )
                self.latest = st
                return st

        rt2 = _DuskWaterRT()
        with mock.patch.object(rec_mod, 'swim_to_duskwood_east_bank', side_effect=fake_swim):
            out2 = logout_via_menu(
                rt2,
                selection_reference=object(),
                escape_bounds_fn=duskwood_nw_escape_bounds,
                defend_on_combat=False,
                max_combat_retries=0,
                lease_type=InstantLease,
            )
        self.assertEqual(swim_called, [0.050])
        self.assertEqual(out2['result'], 'logout_blocked_in_water')

    def test_ensure_mage_ready_allocates_fresh_post_conjure_rest_budget_to_80pct(self):
        from wowclient.constants import VK_F4, VK_9
        from wowclient.targeting import ensure_mage_ready

        now = [0.0]
        seq = [1]
        sim = dict(power=1800, max_power=2000, has_water=False, drinking=False, water_casts=0)
        tapped = []

        class _ConjureRestRT:
            running = True
            observed_max_power = 2000
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
                if sim['drinking']:
                    sim['power'] = min(sim['max_power'], sim['power'] + int(dt * 85))
            def phase(self, _p):
                pass
            def send_key(self, _vk, _down):
                pass
            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F4:
                    # Simulate slow batch conjure consuming the initial 45s timeout and draining mana to 400
                    # (still > min_mana=260, but far below 80% = 1600!).
                    sim['water_casts'] += 1
                    sim['has_water'] = True
                    now[0] += 3.0
                    sim['power'] = max(400, sim['power'] - 140)
                elif vk == VK_9:
                    sim['drinking'] = True
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.05
                return make_state(
                    seq=seq[0],
                    level=20,
                    health=937,
                    max_health=937,
                    power=sim['power'],
                    max_power=sim['max_power'],
                    frost_armor=True,
                    arcane_intellect=True,
                    consumables_telemetry=True,
                    has_water=sim['has_water'],
                    has_food=True,
                    drinking=sim['drinking'],
                )

        rt = _ConjureRestRT()
        # Initial timeout is only 45s — batch conjure (20 casts * 3s = 60s) exhausts initial deadline,
        # yet ensure_mage_ready MUST still allocate an independent >= 35s rest budget and drink to >= 80%!
        rec = ensure_mage_ready(
            rt,
            rt.read(),
            min_hp_pct=90,
            min_mana=260,
            target_mana_pct=80,
            timeout=45.0,
            post_conjure_rest_budget_s=40.0,
            lease_type=InstantLease,
        )
        self.assertTrue(rec['ready'])
        self.assertTrue(rec['conjured_water'])
        self.assertGreaterEqual(rec['conjured_water_casts'], 1)
        self.assertTrue(rec['post_conjure_rested'])
        self.assertGreaterEqual(rec['post_conjure_rest_budget_s'], 35.0)
        self.assertIn(VK_9, tapped)
        self.assertGreaterEqual(rec['after']['power'], 1600)

    def test_cli_auto_exposes_chase_rng0_duration_and_pluggable_skills(self):
        from wowclient.cli import _build_patrol_spec, build_parser
        from wowclient.constants import VK_OEM_MINUS

        parser = build_parser()
        args = parser.parse_args([
            'auto',
            '--profile', 'duskwood-nw',
            '--duration', '1800',
            '--cautious-scan',
            '--chase-rng0',
            '--combat-skills', 'fire_blast,frostbolt',
            '--escape-skills', 'frost_nova,blink',
            '--blink-key', '-',
        ])
        self.assertEqual(args.profile, 'duskwood-nw')
        self.assertEqual(args.budget, 1800.0)
        self.assertTrue(args.cautious_scan)
        self.assertTrue(args.chase_rng0)
        self.assertEqual(args.combat_skills, 'fire_blast,frostbolt')
        self.assertEqual(args.escape_skills, 'frost_nova,blink')

        cfg, _eh, _eb, bar = _build_patrol_spec(
            args.profile,
            budget=args.budget,
            chase_rng0=args.chase_rng0,
            cautious_scan=args.cautious_scan,
            combat_skills=args.combat_skills,
            escape_skills=args.escape_skills,
            blink_key=args.blink_key,
        )
        self.assertTrue(cfg.enable_chase_rng0)
        self.assertTrue(cfg.enable_cautious_scan)
        self.assertEqual(bar.blink_key, VK_OEM_MINUS)
        self.assertEqual(bar.fire_blast_after_fireballs, 3)
        self.assertEqual(cfg.loot_budget_s, 2.0)
        self.assertEqual(bar.combat_skills, ('fire_blast', 'frostbolt'))
        self.assertEqual(bar.escape_skills, ('frost_nova', 'blink'))

    def test_pluggable_combat_rotation_fire_blast_execute_and_overkill_settle(self):
        from wowclient.constants import SPELL_FIRE_BLAST, SPELL_FROSTBOLT, VK_3, VK_8

        now = [0.0]
        seq = [1]
        ev_serial = [10]
        hp = [532]
        combat = [True]
        events = []
        keys = []

        def send(vk, down):
            if not down:
                return
            keys.append(vk)
            ev_serial[0] += 1
            if vk == VK_3:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                hp[0] = max(0, hp[0] - 85)
                # Represent elapsed cast time, rather than six instant damage events.
                now[0] += 2.5
            elif vk == VK_8:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=int(now[0] * 1000), reason=0))
                hp[0] = max(0, hp[0] - 115)
                if hp[0] <= 0:
                    combat[0] = False

        def read():
            seq[0] += 1
            now[0] += 0.25
            dead_t = hp[0] <= 0
            return make_state(
                seq=seq[0],
                level=20,
                health=937,
                max_health=937,
                power=1600,
                max_power=2000,
                combat=combat[0] and not dead_t,
                target_guid='0xDUSK_WOLF_21',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_level=21,
                target_health=hp[0],
                target_max_health=532,
                fire_blast_in_range=1,
                target_attacking_player=combat[0] and not dead_t,
                spell_range=1,
                known_spells=[116, 122, 133, 168, 1459, 2136],
                event_serial=ev_serial[0],
                events=events[-4:],
                xp=15090 if not dead_t else 15242,
            )

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            fire_blast_after_fireballs=2,
            fire_blast_execute_hp_pct=0.25,
            fire_blast_execute_hp_abs=125,
            fire_blast_cooldown_s=8.0,
            fire_blast_weave_enabled=True,
            combat_skills=('fire_blast', 'frostbolt'),
        )
        res = engage_single_target(
            read(),
            '0xDUSK_WOLF_21',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.xp_gain, 152)
        self.assertEqual(res.rotation_skills, ['fire_blast', 'frostbolt'])
        # In range: weave after two bolts, then execute once the cooldown expires.
        self.assertEqual(keys[:3], [VK_3, VK_3, VK_8])
        self.assertEqual(keys[-1], VK_8)
        self.assertEqual(res.skill_stats['fire_blast_succeeded'], 2)
        self.assertGreaterEqual(res.skill_stats['fire_blast_executes'], 1)
        self.assertEqual(res.skill_stats['frostbolt_started'], 4)

    def test_pluggable_combat_rotation_hot_swap_disable_and_frost_nova_module(self):
        from wowclient.constants import SPELL_FROSTBOLT, SPELL_FROST_NOVA, VK_3, VK_7, VK_8
        from wowclient.rotation import build_combat_rotation

        # 1) Omitting fire_blast disables Fire Blast cleanly.
        rot_fb_only = build_combat_rotation(ActionBarConfig(prefer_frostbolt=True, combat_skills=('frostbolt',)))
        self.assertEqual(rot_fb_only.names(), ['frostbolt'])

        # 2) Plugging in frost_nova ahead of frostbolt triggers melee Nova when player takes damage.
        now = [0.0]
        seq = [1]
        ev_serial = [10]
        hp = [200]
        events = []
        keys = []

        def send(vk, down):
            if not down:
                return
            keys.append(vk)
            ev_serial[0] += 1
            if vk == VK_7:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=int(now[0] * 1000), reason=0))
            elif vk == VK_3:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                hp[0] = max(0, hp[0] - 110)

        def read():
            seq[0] += 1
            now[0] += 0.2
            dead_t = hp[0] <= 0
            return make_state(
                seq=seq[0],
                level=20,
                health=937 if seq[0] <= 2 else 880,
                max_health=937,
                power=1200,
                max_power=2000,
                combat=not dead_t,
                target_guid='0xMELEE_ADD',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_health=hp[0],
                target_max_health=200,
                target_attacking_player=not dead_t,
                spell_range=1,
                known_spells=[116, 122, 133, 168, 1459, 2136],
                event_serial=ev_serial[0],
                events=events[-4:],
                xp=100 if not dead_t else 220,
            )

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            combat_skills=('frost_nova', 'frostbolt'),
        )
        res = engage_single_target(
            read(),
            '0xMELEE_ADD',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.rotation_skills, ['frost_nova', 'frostbolt'])
        self.assertEqual(keys[0], VK_7)
        self.assertNotIn(VK_8, keys)
        self.assertEqual(res.skill_stats['frost_nova_succeeded'], 1)
        self.assertGreaterEqual(res.skill_stats['frostbolt_started'], 1)

    def test_try_hotkey_blink_confirms_displacement_and_enforces_15s_cd(self):
        from wowclient.combat import try_hotkey_blink
        from wowclient.constants import HASH_ZONE_DUSKWOOD, VK_OEM_MINUS
        from wowclient.rotation import BlinkTracker

        now = [100.0]
        seq = [1]
        pos = [0.140, 0.300]
        keys = []

        def send(vk, down):
            if down:
                keys.append(vk)
                if vk == VK_OEM_MINUS:
                    # Simulate ~20yd westward Blink teleport (~0.0074 map units in Duskwood).
                    pos[0] -= 0.0075

        def read():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                level=20,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=math.pi / 2,
                power=1500,
                combat=True,
            )

        tracker = BlinkTracker(15.5)
        bar = ActionBarConfig(blink_key=VK_OEM_MINUS)
        r1 = try_hotkey_blink(
            read(),
            read=read,
            send=send,
            allowed=lambda s: not s['dead'],
            tracker=tracker,
            action_bar=bar,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertTrue(r1['submitted'])
        self.assertTrue(r1['succeeded'])
        self.assertEqual(r1['confirm'], 'displacement')
        self.assertGreaterEqual(r1['displacement_est_yd'], 15.0)
        self.assertEqual(keys, [VK_OEM_MINUS])

        # Immediate second attempt must be gated by 15.5s CD.
        r2 = try_hotkey_blink(
            read(),
            read=read,
            send=send,
            allowed=lambda s: not s['dead'],
            tracker=tracker,
            action_bar=bar,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertFalse(r2['submitted'])
        self.assertEqual(r2['reason'], 'not_ready')

        # Unbound hotkey smoothly degrades.
        r3 = try_hotkey_blink(
            read(),
            read=read,
            send=send,
            allowed=lambda s: not s['dead'],
            tracker=BlinkTracker(15.5),
            action_bar=ActionBarConfig(blink_key=None),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertFalse(r3['submitted'])
        self.assertEqual(r3['reason'], 'hotkey_unbound')

    def test_retreat_with_nova_blinks_only_after_alignment_and_skips_hard_danger(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD, VK_7, VK_OEM_MINUS, VK_W
        from wowclient.navigation import duskwood_nw_escape_bounds
        from wowclient.rotation import BlinkTracker

        now = [0.0]
        seq = [10]
        keys = []
        facing = [0.0]  # Initially facing North, escape target is West (pi/2).
        pos = [0.140, 0.300]
        combat = [True]
        ev_serial = [10]
        events = []

        def send(vk, down):
            keys.append((vk, down))
            if not down:
                if vk in (0x25, 0x27):
                    facing[0] = math.pi / 2
                return
            if vk == VK_7:
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=seq[0] * 100, reason=0))
            elif vk == VK_OEM_MINUS:
                # Blink fires ONLY after turn_and_confirm aligned facing to West (pi/2)!
                self.assertAlmostEqual(facing[0], math.pi / 2, places=2)
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=0, at=seq[0] * 100, reason=0))
                pos[0] -= 0.0075
            elif vk == VK_W:
                combat[0] = False

        def read():
            seq[0] += 1
            now[0] += 0.6
            return make_state(
                seq=seq[0],
                level=20,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=facing[0],
                combat=combat[0],
                power=1200,
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        rec = retreat_with_nova(
            read(),
            read=read,
            send=send,
            running=lambda: True,
            blink_tracker=BlinkTracker(15.5),
            heading_fn=lambda _s: math.pi / 2,
            in_bounds=duskwood_nw_escape_bounds,
            allow_nova=True,
            nova_require_close=False,
            action_bar=ActionBarConfig(frost_nova_key=VK_7, blink_key=VK_OEM_MINUS, escape_skills=('frost_nova', 'blink')),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertTrue(rec['nova']['succeeded'])
        self.assertEqual(rec['blink_count'], 1)
        self.assertTrue(rec['combat_exit_passed'])
        vk_down = [vk for vk, d in keys if d]
        self.assertLess(vk_down.index(VK_7), vk_down.index(VK_OEM_MINUS))
        self.assertLess(vk_down.index(VK_OEM_MINUS), vk_down.index(VK_W))

        # When hard danger (Forlorn Rowe exclusion) is 10-20yd straight East ahead, Blink must NOT fire.
        keys2 = []
        facing2 = [1.5 * math.pi]  # Due East straight into Forlorn Rowe (0.155..0.205, 0.300..0.365)
        combat2 = [True]

        def send2(vk, down):
            keys2.append((vk, down))
            if vk == VK_W and down:
                combat2[0] = False

        def read2():
            seq[0] += 1
            now[0] += 0.6
            return make_state(
                seq=seq[0],
                level=20,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=0.150,
                pos_y=0.330,
                facing=facing2[0],
                combat=combat2[0],
                power=1200,
            )

        rec2 = retreat_with_nova(
            read2(),
            read=read2,
            send=send2,
            running=lambda: True,
            blink_tracker=BlinkTracker(15.5),
            heading_fn=lambda _s: 1.5 * math.pi,
            in_bounds=duskwood_nw_escape_bounds,
            allow_nova=False,
            action_bar=ActionBarConfig(blink_key=VK_OEM_MINUS, escape_skills=('blink',)),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(rec2['blink_count'], 0)
        self.assertNotIn(VK_OEM_MINUS, [vk for vk, d in keys2 if d])
        self.assertTrue(any(e.get('reason') == 'hard_danger_ahead' for e in rec2['blink_events']))

    def test_patrol_duskwood_west_river_escape_auto_returns_east_before_rest(self):
        from unittest import mock
        import wowclient.patrol as pat_mod
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.patrol import DUSKWOOD_NW_BOX, DUSKWOOD_NW_EXCLUSIONS, DUSKWOOD_NW_LOOP, DUSKWOOD_NW_POLYGON

        now = [0.0]
        seq = [1]
        sim = dict(x=0.118, y=0.370, combat=True, river_returned=False, steps=0)

        class _RiverPatrolRT:
            running = True
            latest = None
            last_gain = None
            report = {}
            telemetry = SimpleNamespace(display_check=lambda: dict(ready=True), capture=lambda: None)
            io = SimpleNamespace(capture=lambda *a, **k: True)
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def phase(self, _p):
                pass
            def persist(self, force=False):
                pass
            def clear_attackers(self):
                pass
            def multiple_attackers(self, _s, _g):
                return False
            def send_key(self, _vk, _down):
                pass
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.1
                sim['steps'] += 1
                if sim['river_returned'] and sim['steps'] > 12:
                    self.running = False
                st = make_state(
                    seq=seq[0],
                    level=20,
                    map_id=0,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    pos_x=sim['x'],
                    pos_y=sim['y'],
                    facing=0.0,
                    combat=sim['combat'],
                    health=937,
                    max_health=937,
                    power=1800,
                    max_power=2000,
                    frost_armor=True,
                    arcane_intellect=True,
                    has_water=True,
                    has_food=True,
                    consumables_telemetry=True,
                )
                self.latest = st
                return st
            def wait_ready(self):
                return self.read()

        rt = _RiverPatrolRT()

        def fake_ambush(st, _origin, **_kw):
            # Simulate west-river escape dropping the character in West River (x=0.038, combat cleared) with 1 Blink!
            sim['combat'] = False
            sim['x'] = 0.038
            after = rt.read()
            return dict(
                state=after,
                actions=['retreat'],
                decision='multiple_attackers',
                retreat=dict(
                    blink_count=1,
                    blink_events=[dict(skill='blink', phase='post_turn', submitted=True, succeeded=True, displacement_est_yd=19.8)],
                    escape_skills=[dict(skill='blink', phase='post_turn', submitted=True, succeeded=True)],
                ),
            )

        def fake_swim(_rt, _st, **_kw):
            sim['x'] = 0.112
            sim['river_returned'] = True
            after = rt.read()
            return dict(
                needed=True,
                arrived=True,
                reason='arrived_east_dry_land',
                start_zone=HASH_ZONE_DUSKWOOD,
                start_pos=[0.038, 0.370],
                end_zone=HASH_ZONE_DUSKWOOD,
                end_pos=[0.112, 0.370],
                elapsed_s=6.5,
                jumps=0,
                after=after,
            )

        cfg = PatrolConfig(
            waypoints=DUSKWOOD_NW_LOOP,
            bounds_box=DUSKWOOD_NW_BOX,
            bounds_polygon=DUSKWOOD_NW_POLYGON,
            bounds_exclusions=DUSKWOOD_NW_EXCLUSIONS,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            time_budget_s=60.0,
            return_to_field_radius=0.095,
        )
        with mock.patch.object(pat_mod, 'handle_ambush', side_effect=fake_ambush), \
             mock.patch.object(pat_mod, 'swim_to_duskwood_east_bank', side_effect=fake_swim):
            out = run_patrol(rt, cfg, lease_type=InstantLease)

        # Must NOT fail with outside_patrol_bounds; must auto-return east and record Blink + river return!
        self.assertNotEqual(out['result'], 'outside_patrol_bounds')
        self.assertEqual(len(out['river_returns']), 1)
        self.assertTrue(out['river_returns'][0]['arrived'])
        self.assertEqual(out['escape_skills']['blink_succeeded'], 1)

    def test_duskwood_river_return_combat_interrupted_does_not_abort_with_combat_pause(self):
        from unittest import mock
        import wowclient.patrol as pat_mod
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_SUBZONE_THE_HUSHED_BANK
        from wowclient.patrol import (
            DUSKWOOD_NW_BOX,
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
            PatrolConfig,
            run_patrol,
        )

        sim = dict(x=0.060, y=0.370, combat=False, swim_calls=0, ambush_calls=0, steps=0)
        seq = [0]
        now = [100.0]

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.latest = None
                self.last_gain = None
                self.report = {}
                self.observed_max_power = 2000

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def clear_attackers(self):
                pass

            def multiple_attackers(self, _s, _g):
                return False

            def send_key(self, _vk, _down):
                pass

            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.1
                sim['steps'] += 1
                if sim['swim_calls'] >= 2 and sim['steps'] > 14:
                    self.running = False
                st = make_state(
                    seq=seq[0],
                    pos_x=sim['x'],
                    pos_y=sim['y'],
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    subzone_hash=HASH_SUBZONE_THE_HUSHED_BANK,
                    combat=sim['combat'],
                    health=937,
                    max_health=937,
                    power=1981,
                    max_power=2000,
                    level=20,
                    xp=15344,
                    xp_max=20800,
                    frost_armor=True,
                    arcane_intellect=True,
                    has_water=True,
                    has_food=True,
                    consumables_telemetry=True,
                )
                self.latest = st
                return st

            def wait_ready(self):
                return self.read()

        rt = _FakeRT()

        def fake_swim(_rt, _st, **_kw):
            sim['swim_calls'] += 1
            if sim['swim_calls'] == 1:
                sim['x'] = 0.092
                sim['combat'] = True
                return dict(
                    needed=True, arrived=False, reason='combat_interrupted',
                    start_zone=HASH_ZONE_DUSKWOOD, start_pos=[0.060, 0.370],
                    end_zone=HASH_ZONE_DUSKWOOD, end_pos=[0.092, 0.370],
                    elapsed_s=12.0, jumps=0, after=rt.read(),
                )
            sim['x'] = 0.112
            sim['combat'] = False
            return dict(
                needed=True, arrived=True, reason='arrived_east_dry_land',
                start_zone=HASH_ZONE_DUSKWOOD, start_pos=[0.092, 0.370],
                end_zone=HASH_ZONE_DUSKWOOD, end_pos=[0.112, 0.370],
                elapsed_s=2.0, jumps=0, after=rt.read(),
            )

        def fake_ambush(_st, _origin, **_kw):
            sim['ambush_calls'] += 1
            sim['combat'] = False
            return dict(decision='counterattack_win', actions=['fight'], state=rt.read(), xp_gain=120)

        cfg = PatrolConfig(
            waypoints=DUSKWOOD_NW_LOOP,
            bounds_box=DUSKWOOD_NW_BOX,
            bounds_polygon=DUSKWOOD_NW_POLYGON,
            bounds_exclusions=DUSKWOOD_NW_EXCLUSIONS,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            time_budget_s=60.0,
            return_to_field_radius=0.095,
        )
        with mock.patch.object(pat_mod, 'handle_ambush', side_effect=fake_ambush), \
             mock.patch.object(pat_mod, 'swim_to_duskwood_east_bank', side_effect=fake_swim):
            out = run_patrol(rt, cfg, lease_type=InstantLease)

        self.assertNotEqual(out['result'], 'combat_pause')
        self.assertNotEqual(out['result'], 'outside_patrol_bounds')
        self.assertGreaterEqual(sim['ambush_calls'], 1)
        self.assertTrue(any(r.get('arrived') for r in out['river_returns']))

    def test_duskwood_peaceful_river_return_resets_ambush_budget_for_next_fight(self):
        from unittest import mock
        import wowclient.patrol as pat_mod
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_SUBZONE_THE_HUSHED_BANK
        from wowclient.patrol import (
            DUSKWOOD_NW_BOX,
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
            PatrolConfig,
            run_patrol,
        )

        sim = dict(x=0.112, y=0.370, combat=True, phase=0, steps=0)
        seq = [0]
        now = [100.0]
        seen_ambush_flags = []

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.latest = None
                self.last_gain = None
                self.report = {}
                self.observed_max_power = 2000
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def phase(self, _p):
                pass
            def persist(self, force=False):
                pass
            def clear_attackers(self):
                pass
            def multiple_attackers(self, _s, _g):
                return False
            def send_key(self, _vk, _down):
                pass
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.1
                sim['steps'] += 1
                if sim['phase'] >= 2 and sim['steps'] > 14:
                    self.running = False
                st = make_state(
                    seq=seq[0], pos_x=sim['x'], pos_y=sim['y'],
                    zone_hash=HASH_ZONE_DUSKWOOD, subzone_hash=HASH_SUBZONE_THE_HUSHED_BANK,
                    combat=sim['combat'], health=937, max_health=937, power=1981, max_power=2000,
                    level=20, xp=15593, xp_max=20800,
                    frost_armor=True, arcane_intellect=True, has_water=True, has_food=True,
                    consumables_telemetry=True,
                )
                self.latest = st
                return st
            def wait_ready(self):
                return self.read()

        rt = _FakeRT()

        def fake_ambush(_st, _origin, **kw):
            amb = kw['ambush_state']
            seen_ambush_flags.append((amb.fight_used, amb.retreat_used))
            if sim['phase'] == 0:
                sim['phase'] = 1
                amb.fight_used = True
                amb.retreat_used = True
                sim['x'] = 0.040
                sim['combat'] = False
                return dict(decision='retreat', actions=['retreat'], state=rt.read(), xp_gain=0)
            sim['phase'] = 2
            sim['combat'] = False
            return dict(decision='counterattack_win', actions=['fight'], state=rt.read(), xp_gain=120)

        def fake_swim(_rt, _st, **_kw):
            now[0] += 19.0  # Peaceful 19s swim back across West River, then fresh mob aggros!
            sim['x'] = 0.092 if sim['phase'] == 1 else 0.112
            if sim['phase'] == 1:
                sim['combat'] = True
                return dict(
                    needed=True, arrived=False, reason='combat_interrupted',
                    start_zone=HASH_ZONE_DUSKWOOD, start_pos=[0.040, 0.370],
                    end_zone=HASH_ZONE_DUSKWOOD, end_pos=[0.092, 0.370],
                    elapsed_s=19.0, jumps=0, after=rt.read(),
                )
            sim['combat'] = False
            return dict(
                needed=True, arrived=True, reason='arrived_east_dry_land',
                start_zone=HASH_ZONE_DUSKWOOD, start_pos=[0.092, 0.370],
                end_zone=HASH_ZONE_DUSKWOOD, end_pos=[0.112, 0.370],
                elapsed_s=2.0, jumps=0, after=rt.read(),
            )

        cfg = PatrolConfig(
            waypoints=DUSKWOOD_NW_LOOP, bounds_box=DUSKWOOD_NW_BOX,
            bounds_polygon=DUSKWOOD_NW_POLYGON, bounds_exclusions=DUSKWOOD_NW_EXCLUSIONS,
            zone_hash=HASH_ZONE_DUSKWOOD, allowed_subzones=None,
            time_budget_s=60.0, return_to_field_radius=0.095,
        )
        with mock.patch.object(pat_mod, 'handle_ambush', side_effect=fake_ambush), \
             mock.patch.object(pat_mod, 'swim_to_duskwood_east_bank', side_effect=fake_swim):
            out = run_patrol(rt, cfg, lease_type=InstantLease)

        self.assertNotEqual(out['result'], 'combat_pause')
        self.assertEqual(len(seen_ambush_flags), 2)
        self.assertEqual(seen_ambush_flags[1], (False, False))


class Phase012IcyVeinsBar2EvocationKeyChordTests(unittest.TestCase):
    def test_probe_v19_free_bits_blink_icy_veins_evocation_and_buff_bit7(self):
        from pathlib import Path
        from client_live_state import SPELL_BIT_ORDER, SPELL_BITS, V19_OFFSETS, _base_state, _decode_v8

        # Protocol v19 spell_bits free bits 8, 9, 10 map to Blink(1953), Icy Veins(12472), Evocation(12051).
        self.assertEqual(SPELL_BIT_ORDER[8], 1953)
        self.assertEqual(SPELL_BIT_ORDER[9], 12472)
        self.assertEqual(SPELL_BIT_ORDER[10], 12051)
        self.assertEqual(SPELL_BITS[1953], 'Blink')
        self.assertEqual(SPELL_BITS[12472], 'Icy Veins')
        self.assertEqual(SPELL_BITS[12051], 'Evocation')

        buf = bytearray(194)
        sb_off, sb_sz = V19_OFFSETS['spell_bits']
        bits_val = (1 << 0) | (1 << 8) | (1 << 9) | (1 << 10)
        buf[sb_off:sb_off + sb_sz] = bits_val.to_bytes(sb_sz, 'little')
        buff_off = V19_OFFSETS['frost_armor'][0]
        # bit0=frost_armor(1), bit1=ai(2), bit4=has_water(16), bit6=cap(64), bit7=icy_veins(128)
        buf[buff_off] = 1 | 2 | 16 | 64 | 128

        st = _decode_v8(bytes(buf))
        self.assertIn(116, st['known_spells'])
        self.assertIn(1953, st['known_spells'])
        self.assertIn(12472, st['known_spells'])
        self.assertIn(12051, st['known_spells'])
        self.assertTrue(st['frost_armor'])
        self.assertTrue(st['arcane_intellect'])
        self.assertTrue(st['has_water'])
        self.assertTrue(st['consumables_telemetry'])
        self.assertTrue(st['icy_veins'])

        buf[buff_off] = 1 | 2 | 16 | 64
        st2 = _base_state(bytes(buf), V19_OFFSETS)
        self.assertFalse(st2['icy_veins'])

        # The v19 decoder remains compatible; current Lua emits v22 and retains the original bits.
        lua_text = (Path(__file__).resolve().parent.parent / 'probes' / 'WowProbeWotLK' / 'WowProbeLive.lua').read_text(encoding='utf-8')
        self.assertIn('local PROTOCOL = 22', lua_text)
        self.assertIn('local DATA_BYTES = 225', lua_text)
        self.assertIn('[1953]  = 8', lua_text)
        self.assertIn('[12472] = 9', lua_text)
        self.assertIn('[12051] = 10', lua_text)
        self.assertIn('has_icy_veins() * 128', lua_text)
        self.assertIn('UnitChannelInfo', lua_text)

    def test_icy_veins_0gcd_fallthrough_haste_window_and_session_180s_cd(self):
        from wowclient.constants import (
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            SPELL_ICY_VEINS,
            VK_3,
            VK_8,
            VK_OEM_PLUS,
        )
        from wowclient.rotation import IcyVeinsTracker, build_combat_rotation

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            fire_blast_after_fireballs=2,
            fire_blast_execute_hp_pct=0.25,
            fire_blast_execute_hp_abs=125,
        )
        rot = build_combat_rotation(bar)
        self.assertEqual(rot.names(), ['icy_veins', 'fire_blast', 'frostbolt', 'fireball'])

        now = [100.0]
        seq = [1]
        ev_serial = [10]
        events = []
        keys = []
        iv_buff_until = [-1e9]
        session_cd = {'icy_veins': IcyVeinsTracker(cooldown_s=180.0, duration_s=20.0)}

        def run_one_fight(guid, start_hp, lvl=20, known=(116, 122, 133, 168, 1459, 2136, 12472)):
            hp = [start_hp]
            combat = [False]

            def send(vk, down):
                if not down:
                    return
                keys.append((guid, vk, round(now[0], 2)))
                ev_serial[0] += 1
                if vk == bar.icy_veins_key:
                    iv_buff_until[0] = now[0] + 20.0
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_ICY_VEINS, at=int(now[0] * 1000), reason=0))
                elif vk == VK_3:
                    combat[0] = True
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                    hp[0] = max(0, hp[0] - 120)
                    if hp[0] <= 0:
                        combat[0] = False
                elif vk == VK_8:
                    combat[0] = True
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=int(now[0] * 1000), reason=0))
                    hp[0] = max(0, hp[0] - 130)
                    if hp[0] <= 0:
                        combat[0] = False

            def read():
                seq[0] += 1
                now[0] += 0.05
                dead_t = hp[0] <= 0
                return make_state(
                    seq=seq[0],
                    level=lvl,
                    health=937,
                    max_health=937,
                    power=1500,
                    max_power=2000,
                    combat=combat[0] and not dead_t,
                    icy_veins=(now[0] < iv_buff_until[0]),
                    target_guid=guid,
                    target_exists=not dead_t,
                    target_attackable=not dead_t,
                    target_dead=dead_t,
                    target_level=21,
                    target_health=hp[0],
                    target_max_health=start_hp,
                    target_attacking_player=combat[0] and not dead_t,
                    spell_range=1,
                    known_spells=list(known),
                    event_serial=ev_serial[0],
                    events=events[-4:],
                    xp=15090 if not dead_t else 15242,
                )

            return engage_single_target(
                read(),
                guid,
                read=read,
                send=send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                action_bar=bar,
                session_cooldowns=session_cd,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )

        # Fight 1: Frostbolt #1 confirms combat & castability first, then Icy Veins pops 0-GCD
        # (fallthrough) -> Frostbolt #2 starts in the same tick!
        r1 = run_one_fight('0xMOB1', 480)
        self.assertEqual(r1.skill_stats['icy_veins_succeeded'], 1)
        f1_keys = [vk for g, vk, _t in keys if g == '0xMOB1']
        self.assertEqual(f1_keys[:3], [VK_3, bar.icy_veins_key, VK_3], f1_keys)
        self.assertTrue(session_cd['icy_veins'].is_active({}, now[0]))

        # Fight 2 (30s later, well inside 180s CD): must NOT press VK_OEM_PLUS again!
        now[0] += 30.0
        r2 = run_one_fight('0xMOB2', 480)
        self.assertEqual(r2.skill_stats['icy_veins_attempts'], 0)
        f2_keys = [vk for g, vk, _t in keys if g == '0xMOB2']
        self.assertNotIn(bar.icy_veins_key, f2_keys)

        # Fight 3 (190s after Fight 1, off CD, but low-HP mob 140 < 180 min_target_hp_abs): must NOT waste CD!
        now[0] += 190.0
        r3 = run_one_fight('0xMOB3_LOW', 140)
        self.assertEqual(r3.skill_stats['icy_veins_attempts'], 0)

        # Fight 4 (still off CD, healthy 480 HP mob): pops Icy Veins again!
        r4 = run_one_fight('0xMOB4', 480)
        self.assertEqual(r4.skill_stats['icy_veins_succeeded'], 1)

    def test_bar2_action_bar_defaults_and_spellbook_multibar_bottom_left(self):
        from wowclient.constants import (
            VK_0,
            VK_3,
            VK_7,
            VK_8,
            VK_9,
            VK_F1,
            VK_F2,
            VK_F3,
            VK_F4,
            VK_F5,
            VK_F6,
            VK_OEM_MINUS,
            VK_OEM_PLUS,
        )
        from wowclient.spellbook import (
            ACTION_BUTTON_POINTS,
            MULTI_BAR_BOTTOM_LEFT_POINTS,
            action_bar_slot_target,
            bind_spells_to_bar,
        )

        bar = ActionBarConfig()
        # Bar 1 untouched
        self.assertEqual(bar.frostbolt_key, VK_3)
        self.assertEqual(bar.frost_nova_key, VK_7)
        self.assertEqual(bar.fire_blast_key, VK_8)
        self.assertEqual(bar.water_key, VK_9)
        self.assertEqual(bar.food_key, VK_0)
        self.assertEqual(bar.blink_key, VK_OEM_MINUS)
        self.assertEqual(bar.icy_veins_key, 0x34)
        # Bar 2 mapped to F1..F6
        self.assertEqual(bar.evocation_key, VK_F1)
        self.assertEqual(bar.frost_armor_key, VK_F2)
        self.assertEqual(bar.arcane_intellect_key, VK_F3)
        self.assertEqual(bar.conjure_water_key, VK_F4)
        self.assertEqual(bar.conjure_food_key, VK_F5)
        self.assertEqual(bar.fireball_key, VK_F6)

        # Slot resolver supports Bar 1 (1..12) and Bar 2 (61..72 or bar=2, 1..12)
        n1, h1, xy1 = action_bar_slot_target(12)
        self.assertEqual(n1, 'ActionButton12')
        self.assertEqual(h1, name_hash('ActionButton12'))
        self.assertEqual(xy1, ACTION_BUTTON_POINTS[12])

        n2, h2, xy2 = action_bar_slot_target(61)
        self.assertEqual(n2, 'MultiBarBottomLeftButton1')
        self.assertEqual(h2, name_hash('MultiBarBottomLeftButton1'))
        self.assertEqual(xy2, MULTI_BAR_BOTTOM_LEFT_POINTS[1])

        n2b, h2b, xy2b = action_bar_slot_target(6, bar=2)
        self.assertEqual(n2b, 'MultiBarBottomLeftButton6')
        self.assertEqual(h2b, name_hash('MultiBarBottomLeftButton6'))
        self.assertEqual(xy2b, MULTI_BAR_BOTTOM_LEFT_POINTS[6])

        with self.assertRaises(ValueError):
            action_bar_slot_target(99)

        # Closed-loop bind_spells_to_bar drags to MultiBarBottomLeftButton1 (slot=61)
        from unittest import mock
        from wowclient.cursor import CursorResult

        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            img = Image.new('RGB', (16, 16), (10, 10, 10))
            captured_hashes = []

            class DummyBackend:
                def send_key(self, *_a): pass
                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _i: (seq.__setitem__(0, seq[0] + 1) or now.__setitem__(0, now[0] + 0.1) or make_state(seq=seq[0], game_ms=int(now[0] * 1000))),
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='bind_bar2_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=DummyBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                def fake_aim_click(_pt, **kw):
                    return CursorResult(ok=True, reason='clicked', state=make_state(seq=10), steps=1)

                def fake_drag(_src, _dst, **kw):
                    # Verify end_focus_check accepts MultiBarBottomLeftButton1 hash and rejects ActionButton1
                    self.assertTrue(kw['end_focus_check'](make_state(mouse_focus_hash=name_hash('MultiBarBottomLeftButton1'))))
                    self.assertFalse(kw['end_focus_check'](make_state(mouse_focus_hash=name_hash('ActionButton1'))))
                    captured_hashes.append('MultiBarBottomLeftButton1')
                    return CursorResult(ok=True, reason='dragged', state=make_state(seq=11), steps=2)

                with mock.patch('wowclient.spellbook.aim_and_click', side_effect=fake_aim_click), \
                     mock.patch('wowclient.spellbook.drag_ui_to_ui', side_effect=fake_drag):
                    rec = bind_spells_to_bar(rt, [dict(tab=2, spell_button=3, slot=61)])
            self.assertEqual(rec['result'], 'bound')
            self.assertEqual(rec['bindings'][0]['dst_frame'], 'MultiBarBottomLeftButton1')
            self.assertEqual(captured_hashes, ['MultiBarBottomLeftButton1'])

    def test_evocation_out_of_combat_rest_240s_cd_and_water_topoff(self):
        from wowclient.constants import SPELL_EVOCATION, VK_9, VK_F1
        from wowclient.rotation import EvocationTracker
        from wowclient.targeting import rest_until_ready

        now = [100.0]
        mp = [200]       # 10% of 2000 (<= 35% threshold!)
        casting_until = [-1e9]
        drinking = [False]
        tapped = []
        evo_tracker = EvocationTracker(cooldown_s=240.0)

        class _EvoRT:
            running = True
            observed_max_power = 2000

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if now[0] < casting_until[0]:
                    # Evocation restores 60% max mana over 8s (~150 mp/s -> +1200 total: 200 -> 1400)
                    mp[0] = min(1400, mp[0] + int(dt * 160))
                if drinking[0]:
                    mp[0] = min(2000, mp[0] + int(dt * 90))

            def phase(self, _p):
                pass

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_F1:
                    casting_until[0] = now[0] + 8.0
                elif vk == VK_9:
                    drinking[0] = True

            def read(self):
                return make_state(
                    level=20,
                    health=937,
                    max_health=937,
                    power=mp[0],
                    max_power=2000,
                    casting=(now[0] < casting_until[0]),
                    drinking=drinking[0],
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=True,
                    known_spells=[116, 122, 133, 168, 1459, 1953, 2136, 12472, SPELL_EVOCATION],
                )

        rt = _EvoRT()
        # Rest 1: at 10% mana (200/2000) -> pops Evocation (VK_F1) first to 1400 (70%), then drinks VK_9 to >= 1600 (80%)!
        after1 = rest_until_ready(rt, min_hp_pct=90, min_mana=260, target_mana_pct=80, evocation_tracker=evo_tracker)
        self.assertGreaterEqual(after1['power'], 1600)
        self.assertEqual(tapped[0], VK_F1)
        self.assertIn(VK_9, tapped)
        self.assertEqual(evo_tracker.successes, 1)

        # Rest 2 (40s later, still inside 240s CD, mana=250/2000): must NOT tap VK_F1, goes straight to VK_9!
        now[0] += 40.0
        mp[0] = 250
        drinking[0] = False
        tapped.clear()
        after2 = rest_until_ready(rt, min_hp_pct=90, min_mana=260, target_mana_pct=80, evocation_tracker=evo_tracker)
        self.assertGreaterEqual(after2['power'], 1600)
        self.assertNotIn(VK_F1, tapped)
        self.assertEqual(tapped, [VK_9])

        # Rest 3 (250s later, off CD, mana=1220/2000 = 61% > 58% threshold): skips Evocation!
        now[0] += 250.0
        mp[0] = 1220
        drinking[0] = False
        tapped.clear()
        after3 = rest_until_ready(rt, min_hp_pct=90, min_mana=1300, target_mana_pct=80, evocation_tracker=evo_tracker)
        self.assertGreaterEqual(after3['power'], 1600)
        self.assertNotIn(VK_F1, tapped)

        # Rest 4 (still off CD, mana=1100/2000 = 55% <= 58% threshold): triggers Evocation!
        mp[0] = 1100
        drinking[0] = False
        tapped.clear()
        after4 = rest_until_ready(rt, min_hp_pct=90, min_mana=1200, target_mana_pct=80, evocation_tracker=evo_tracker)
        self.assertGreaterEqual(after4['power'], 1600)
        self.assertIn(VK_F1, tapped)

    def test_key_chord_parsing_forbidden_chords_send_key_and_release_all(self):
        from wowclient.cli import build_parser, _action_key_vk
        from wowclient.constants import (
            FORBIDDEN_CHORDS,
            KeyChord,
            MOVEMENT_KEYS,
            VK_CONTROL,
            VK_ESCAPE,
            VK_F1,
            VK_F4,
            VK_F12,
            VK_MENU,
            VK_OEM_MINUS,
            VK_OEM_PLUS,
            VK_SHIFT,
            VK_SPACE,
            VK_TAB,
            VK_Z,
            is_forbidden_chord,
            parse_key_spec,
        )

        # Plain keys and extended F1..F12 + Shift/Ctrl chords
        self.assertEqual(parse_key_spec('3'), 0x33)
        self.assertEqual(parse_key_spec('0'), 0x30)
        self.assertEqual(parse_key_spec('-'), VK_OEM_MINUS)
        self.assertEqual(parse_key_spec('='), VK_OEM_PLUS)
        self.assertEqual(parse_key_spec('F1'), VK_F1)
        self.assertEqual(parse_key_spec('f12'), VK_F12)
        self.assertEqual(parse_key_spec('none'), None)
        self.assertEqual(parse_key_spec('Shift+F1'), KeyChord(VK_F1, (VK_SHIFT,)))
        self.assertEqual(parse_key_spec('ctrl+f12'), KeyChord(VK_F12, (VK_CONTROL,)))

        # Forbidden chords rejected by both is_forbidden_chord and parse_key_spec
        self.assertIn(KeyChord(VK_F4, (VK_MENU,)), FORBIDDEN_CHORDS)
        for bad in ('Alt+F4', 'Alt+Tab', 'Alt+Space', 'Alt+Z', 'Ctrl+Esc', 'Ctrl+Alt+F4'):
            with self.assertRaises(ValueError, msg=bad):
                parse_key_spec(bad)
        self.assertTrue(is_forbidden_chord(KeyChord(VK_Z, (VK_MENU,))))
        self.assertTrue(is_forbidden_chord(KeyChord(VK_ESCAPE, (VK_CONTROL,))))
        self.assertFalse(is_forbidden_chord(KeyChord(VK_F1, (VK_SHIFT,))))

        # ClientRuntime.send_key expands KeyChord cleanly & releases (Shift, Ctrl, Alt) in release_all_keys
        with tempfile.TemporaryDirectory() as tmp:
            now = [0.0]
            seq = [1]
            sent = []
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class RecBackend:
                def send_key(self, vk, down):
                    sent.append((vk, down))
                def move_mouse_rel(self, *_a): pass
                def mouse_button(self, *_a): pass
                def modifier_held(self): return False

            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _i: (seq.__setitem__(0, seq[0] + 1) or now.__setitem__(0, now[0] + 0.1) or make_state(seq=seq[0], game_ms=int(now[0] * 1000))),
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='chord_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=RecBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rt.wait_ready()
                chord = parse_key_spec('Shift+F1')
                rt.send_key(chord, True)
                rt.send_key(chord, False)
                self.assertEqual(sent, [
                    (VK_SHIFT, True),
                    (VK_F1, True),
                    (VK_F1, False),
                    (VK_SHIFT, False),
                ])
                with self.assertRaises(ValueError):
                    rt.send_key(KeyChord(VK_F4, (VK_MENU,)), True)
                sent.clear()
                rt.release_all_keys()
                released_vks = [vk for vk, down in sent if not down]
                for vk in MOVEMENT_KEYS + (VK_SHIFT, VK_CONTROL, VK_MENU):
                    self.assertIn(vk, released_vks)

        # CLI accepts --icy-veins-key, --evocation-key, and KeyChord specs; rejects Alt+F4
        args = build_parser().parse_args([
            'auto', '--profile', 'duskwood-nw', '--icy-veins-key', '=',
            '--evocation-key', 'F1', '--blink-key', 'Shift+F2',
        ])
        self.assertEqual(_action_key_vk(args.icy_veins_key), VK_OEM_PLUS)
        self.assertEqual(_action_key_vk(args.evocation_key), VK_F1)
        self.assertEqual(_action_key_vk(args.blink_key), KeyChord(VK_F2, (VK_SHIFT,)))
        with self.assertRaises(SystemExit):
            _action_key_vk('Alt+F4')


class DuskwoodEfficiencyFixTests(unittest.TestCase):
    def test_fire_blast_ignores_probe_unknown_sentinel_and_triggers_weave_oor_and_execute(self):
        from wowclient.constants import (
            EVENT_CAST_START,
            EVENT_CAST_SUCCEEDED,
            EVENT_UI_ERROR,
            REASON_RANGE,
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            VK_3,
            VK_8,
        )
        from wowclient.rotation import CombatContext, FireBlastCombatSkill, SkillSpec

        # 1. Unit check on trigger_mode(): 6552.6 / 6553.5 / 0.0 are unknown sentinels -> must trigger;
        #    real finite 25.0 yd > 20.0 yd must still be skipped.
        spec = SkillSpec(
            name='fire_blast', kind='instant_target', key=VK_8, spell_id=SPELL_FIRE_BLAST,
            slot=8, cooldown_s=8.5, min_mana=46, max_range_yd=20.0,
            min_primary_casts=2, execute_hp_pct=0.25, execute_hp_abs=125, execute_min_casts=1,
        )
        skill = FireBlastCombatSkill(spec)
        ctx = CombatContext(guid='0xMOB', start_hp=937, deadline=30.0)
        ctx.casts.append(dict(spell='frostbolt', result='started'))
        for dist in (0.0, 6552.6, 6553.5):
            st_low = make_state(
                combat=True, power=1200, target_health=110, target_max_health=532,
                target_distance=dist,
            )
            self.assertEqual(skill.trigger_mode(st_low, ctx, 10.0), 'execute', f'dist={dist}')
        st_far = make_state(
            combat=True, power=1200, target_health=110, target_max_health=532,
            target_distance=25.0,
        )
        self.assertIsNone(skill.trigger_mode(st_far, ctx, 10.0))
        self.assertIsNone(skill.trigger_mode(dict(st_low, fire_blast_in_range=0), ctx, 10.0))

        # 2. End-to-end engage_single_target with live probe target_distance=6552.6:
        #    Frostbolt x2 -> Fire Blast OOR (falls through to Frostbolt #3) -> Fire Blast weave ->
        #    Frostbolt #4/#5 -> low-HP Fire Blast execute!
        now = [0.0]
        seq = [1]
        ev_serial = [10]
        hp = [532]
        combat = [True]
        fb_calls = [0]
        events = []
        keys = []

        def send(vk, down):
            if not down:
                return
            keys.append(vk)
            ev_serial[0] += 1
            if vk == VK_3:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                hp[0] = max(1, hp[0] - 82)
            elif vk == VK_8:
                fb_calls[0] += 1
                if fb_calls[0] == 1:
                    # First mid-fight attempt is >20yd -> UI range error; must backoff & fallthrough to Frostbolt.
                    events.append(dict(serial=ev_serial[0], kind=EVENT_UI_ERROR, spell=0, at=int(now[0] * 1000), reason=REASON_RANGE))
                else:
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=int(now[0] * 1000), reason=0))
                    hp[0] = max(0, hp[0] - 115)
                    if hp[0] <= 0:
                        combat[0] = False

        def read():
            seq[0] += 1
            now[0] += 0.15
            dead_t = hp[0] <= 0
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                level=20,
                health=937,
                max_health=937,
                power=1500,
                max_power=1800,
                combat=combat[0] and not dead_t,
                target_guid='0xDUSK_SPIDER_20',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_level=20,
                target_health=hp[0],
                target_max_health=532,
                target_distance=6552.6 if not dead_t else 0.0,
                target_attacking_player=combat[0] and not dead_t,
                spell_range=1,
                known_spells=[116, 122, 133, 168, 1459, 2136],
                event_serial=ev_serial[0],
                events=events[-4:],
                xp=20615 if not dead_t else 20760,
            )

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            fire_blast_after_fireballs=2,
            fire_blast_execute_hp_pct=0.25,
            fire_blast_execute_hp_abs=125,
            fire_blast_execute_min_casts=1,
            fire_blast_cooldown_s=8.5,
            fire_blast_weave_enabled=True,
            fire_blast_weave_require_close=False,
            combat_skills=('fire_blast', 'frostbolt'),
        )
        res = engage_single_target(
            read(),
            '0xDUSK_SPIDER_20',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.xp_gain, 145)
        self.assertEqual(res.skill_stats['fire_blast_attempts'], 3)
        self.assertEqual(res.skill_stats['fire_blast_out_of_range'], 1)
        self.assertEqual(res.skill_stats['fire_blast_succeeded'], 2)
        self.assertEqual(res.skill_stats['fire_blast_executes'], 2)
        # After the OOR backoff, the target is already in execute territory.
        self.assertEqual(keys[:7], [VK_3, VK_3, VK_8, VK_3, VK_3, VK_3, VK_8])
        self.assertEqual(keys[-1], VK_8)

    def test_acquire_wilderness_attacker_binds_flank_ambusher_and_charging_mob_without_binding_timeout(self):
        from wowclient.combat import acquire_wilderness_attacker
        from wowclient.constants import VK_TAB

        # Part A: Single ordinary ambusher on +90 deg flank (absent at 0 and 180 deg) binds cleanly.
        now = [0.0]
        seq = [1]
        facing = [0.0]
        target_guid = [ZERO_GUID]
        turn_steps = [0]

        def send(vk, down):
            if vk in (0x25, 0x27) and not down:
                turn_steps[0] += 1
                if turn_steps[0] == 1:
                    facing[0] = math.pi
                else:
                    facing[0] = math.pi / 2
            elif vk == VK_TAB and down:
                if abs(facing[0] - (math.pi / 2)) < 0.35:
                    target_guid[0] = '0xFLANK_WOLF'

        def read():
            seq[0] += 1
            now[0] += 0.08
            has_t = target_guid[0] != ZERO_GUID
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                level=20,
                health=937,
                max_health=937,
                power=1600,
                facing=facing[0],
                combat=True,
                target_guid=target_guid[0],
                target_exists=has_t,
                target_attackable=has_t,
                target_dead=False,
                target_class=1 if has_t else 0,
                target_level=20 if has_t else 0,
                target_health=494 if has_t else 0,
                target_max_health=494 if has_t else 0,
                target_attacking_player=has_t,
                spell_range=1 if has_t else 2,
            )

        _st, bound, reason = acquire_wilderness_attacker(
            read(),
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            budget=3.6,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound, '0xFLANK_WOLF')
        self.assertEqual(reason, 'attacker_bound_after_flank')

        # Part B: Bound charging mob at spell_range==0 gets bounded grace past base budget.
        now2 = [0.0]
        seq2 = [1]

        def read_charging():
            seq2[0] += 1
            now2[0] += 0.25
            in_rng = 1 if now2[0] >= 1.6 else 0
            return make_state(
                seq=seq2[0],
                game_ms=int(now2[0] * 1000),
                level=20,
                health=937,
                max_health=937,
                power=1500,
                combat=True,
                target_guid='0xCHARGE_SPIDER',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=21,
                target_health=532,
                target_max_health=532,
                target_attacking_player=True,
                spell_range=in_rng,
            )

        _st2, bound2, reason2 = acquire_wilderness_attacker(
            read_charging(),
            read=read_charging,
            send=lambda _vk, _down: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            budget=1.0,
            clock=lambda: now2[0],
            sleep=lambda dt: now2.__setitem__(0, now2[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound2, '0xCHARGE_SPIDER')
        self.assertEqual(reason2, 'attacker_bound')

        # Part C: Multi-attacker still aborts immediately on frame 1 even with 3.6s budget.
        st_multi = make_state(
            seq=1, game_ms=1000, level=20, health=937, max_health=937, power=1500,
            combat=True, attacker_guid='0xADD_1', attacker_serial=2, attacker_at=950,
        )
        _st3, bound3, reason3 = acquire_wilderness_attacker(
            st_multi,
            read=lambda: st_multi,
            send=lambda _vk, _down: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            budget=3.6,
            clock=lambda: 0.0,
            sleep=lambda _dt: None,
            lease_type=InstantLease,
        )
        self.assertIsNone(bound3)
        self.assertEqual(reason3, 'multiple_attackers')

    def test_duskwood_east_bank_return_steers_ene_to_avoid_sw_mob_pack(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_ZONE_WESTFALL, VK_W
        from wowclient.navigation import (
            DUSKWOOD_XY_RATIO,
            EAST_HEADING,
            _duskwood_east_bank_return_heading,
            forward_vector,
            swim_to_duskwood_east_bank,
        )

        # 1. Heading checks: Westfall SW shore (y=0.464) & Duskwood SW river (y=0.420) steer ENE (dx>0, dy<0).
        h_wf_sw = _duskwood_east_bank_return_heading(make_state(zone_hash=HASH_ZONE_WESTFALL, pos_x=0.656, pos_y=0.464))
        dx, dy = forward_vector(h_wf_sw, xy_ratio=DUSKWOOD_XY_RATIO)
        self.assertGreater(dx, 0.0)
        self.assertLess(dy, -0.35)

        h_dw_sw = _duskwood_east_bank_return_heading(make_state(zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.075, pos_y=0.418))
        dx2, dy2 = forward_vector(h_dw_sw, xy_ratio=DUSKWOOD_XY_RATIO)
        self.assertGreater(dx2, 0.0)
        self.assertLess(dy2, -0.35)

        # Safe inner band (y=0.375) goes due East; Sven's Camp (y=0.340) biases slightly SE.
        self.assertAlmostEqual(
            _duskwood_east_bank_return_heading(make_state(zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.075, pos_y=0.375)),
            EAST_HEADING,
            places=4,
        )
        h_sven = _duskwood_east_bank_return_heading(make_state(zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.075, pos_y=0.340))
        self.assertGreater(forward_vector(h_sven, xy_ratio=DUSKWOOD_XY_RATIO)[1], 0.1)

        # 2. End-to-end crossing from Westfall SW shore (0.656, 0.464) lands inside safe Duskwood inner loop y <= 0.39.
        now = [0.0]
        seq = [1]
        sim = dict(zone=HASH_ZONE_WESTFALL, x=0.656, y=0.464, facing=math.pi / 2, speed=0.0, w_held=False)

        class _SwSwimRT:
            running = True
            def clock(self):
                return now[0]
            def sleep(self, dt):
                now[0] += dt
            def phase(self, _p):
                pass
            def send_key(self, vk, down):
                if vk in (0x25, 0x27) and not down:
                    sim['facing'] = _duskwood_east_bank_return_heading(
                        make_state(zone_hash=sim['zone'], pos_x=sim['x'], pos_y=sim['y'])
                    )
                elif vk == VK_W:
                    sim['w_held'] = bool(down)
                    sim['speed'] = 4.7 if down else 0.0
            def read(self, allow_ui_open=False):
                seq[0] += 1
                now[0] += 0.2
                if sim['w_held']:
                    vx, vy = forward_vector(sim['facing'], xy_ratio=DUSKWOOD_XY_RATIO)
                    sim['x'] += vx * 0.012
                    sim['y'] += vy * 0.012
                    if sim['zone'] == HASH_ZONE_WESTFALL and sim['x'] >= 0.690:
                        sim['zone'] = HASH_ZONE_DUSKWOOD
                        sim['x'] = 0.045
                        sim['y'] = max(0.28, sim['y'] - 0.042)
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=sim['zone'],
                    pos_x=sim['x'],
                    pos_y=sim['y'],
                    facing=sim['facing'],
                    speed=sim['speed'],
                )

        rt = _SwSwimRT()
        rr = swim_to_duskwood_east_bank(rt, rt.read(), budget_s=30.0, lease_type=InstantLease)
        self.assertTrue(rr['arrived'])
        self.assertEqual(rr['end_zone'], HASH_ZONE_DUSKWOOD)
        self.assertGreaterEqual(rr['end_pos'][0], 0.100)
        self.assertLessEqual(rr['end_pos'][1], 0.390)


class DuskwoodTimeWasteOptimizationTests(unittest.TestCase):
    def test_patrol_retreat_stops_in_water_once_combat_drops_when_cross_water_disabled(self):
        from wowclient.combat import retreat_with_nova
        from wowclient.constants import ActionBarConfig, HASH_ZONE_DUSKWOOD, VK_W
        from wowclient.navigation import duskwood_nw_escape_bounds, duskwood_nw_escape_heading

        now = [0.0]
        seq = [1]
        pos = [0.095, 0.295]
        w_held = [False]

        def read():
            seq[0] += 1
            now[0] += 0.25
            if w_held[0]:
                pos[0] -= 0.0008
            # Combat drops after 3.0s (once in water x < 0.092).
            in_combat = now[0] < 3.0
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=math.pi / 2,
                combat=in_combat,
                speed=4.7 if w_held[0] else 0.0,
            )

        def send(vk, down):
            if vk == VK_W:
                w_held[0] = bool(down)

        class _MultiLease:
            def __init__(self, send_fn, duration):
                self._send = send_fn
                self.expired = _MultiEvent()
            def __enter__(self):
                self._send(True)
                return self
            def __exit__(self, *a):
                self._send(False)

        class _MultiEvent:
            def __init__(self):
                self._calls = 0
            def wait(self, _dt):
                self._calls += 1
                return self._calls > 60

        rec = retreat_with_nova(
            make_state(
                seq=1,
                game_ms=0,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=0.095,
                pos_y=0.295,
                facing=math.pi / 2,
                combat=True,
            ),
            read=read,
            send=send,
            running=lambda: True,
            heading_fn=duskwood_nw_escape_heading,
            in_bounds=duskwood_nw_escape_bounds,
            action_bar=ActionBarConfig(frost_nova_key=None, blink_key=None),
            max_run_s=35.0,
            cross_water_to_westfall=False,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=_MultiLease,
        )
        # Stops promptly once combat clears (< 10s), NOT burning full 35s budget across river!
        self.assertTrue(rec['combat_exit_passed'])
        self.assertNotIn('budget_stop', rec)
        self.assertLess(now[0], 10.0)
        self.assertGreater(rec['after']['pos_x'], 0.060)

    def test_duskwood_nw_loop_trims_east_multi_add_pocket_and_sets_tuned_defaults(self):
        from wowclient.cli import _build_patrol_spec
        from wowclient.constants import ActionBarConfig
        from wowclient.patrol import DUSKWOOD_NW_EXCLUSIONS, DUSKWOOD_NW_LOOP, DUSKWOOD_NW_POLYGON, make_polygon_bounds
        from wowclient.rotation import _default_combat_specs

        in_field = make_polygon_bounds(
            DUSKWOOD_NW_POLYGON,
            zone_hash=16437,
            allowed_subzones=None,
            exclusion_boxes=DUSKWOOD_NW_EXCLUSIONS,
        )
        for pt in DUSKWOOD_NW_LOOP:
            self.assertLessEqual(pt[0], 0.225, pt)
            self.assertTrue(in_field(make_state(map_id=0, zone_hash=16437, pos_x=pt[0], pos_y=pt[1])), pt)
        cfg, _eh, _eb, bar = _build_patrol_spec('duskwood-nw', budget=1500.0)
        self.assertEqual(bar.fire_blast_after_fireballs, 3)
        self.assertEqual(cfg.loot_budget_s, 2.0)
        self.assertEqual(ActionBarConfig().evocation_trigger_mana_pct, 0.58)
        self.assertEqual(_default_combat_specs(bar)['fire_blast'].range_retry_s, 4.5)

    def test_loot_corpse_fast_empty_receipt_and_loot_shown_extension(self):
        from wowclient.targeting import loot_corpse_by_guid

        def _run_case(loot_shown_after):
            now = [0.0]
            seq = [1]
            clicked = [False]
            bag = [10]

            class _LootRT:
                running = True
                latest = None
                def can_send_input(self):
                    return True
                def phase(self, _p):
                    pass
                def clock(self):
                    return now[0]
                def sleep(self, dt):
                    now[0] += dt
                def move_mouse_rel(self, dx, dy, require_fresh=True):
                    now[0] += 0.01
                def click_mouse(self, btn, shift=False, hold_s=0.05):
                    clicked[0] = True
                    now[0] += hold_s
                def tap_key(self, vk):
                    pass
                def read(self):
                    seq[0] += 1
                    if clicked[0] and loot_shown_after and now[0] >= 0.95:
                        bag[0] = 11
                    st = make_state(
                        seq=seq[0],
                        bag_items=bag[0],
                        money=100,
                        mouseover_guid='0xF130000000000001',
                        mouseover_exists=True,
                        mouseover_dead=True,
                        loot_shown=(clicked[0] and loot_shown_after),
                    )
                    self.latest = st
                    return st

            rt = _LootRT()
            rec = loot_corpse_by_guid(rt, '0xF130000000000001', candidate_points=((0.5, 0.5),), auto_loot=True, budget=2.4)
            return rec, now[0]

        rec_empty, t_empty = _run_case(False)
        self.assertEqual(rec_empty['result'], 'clicked_no_slot_or_money_delta')
        self.assertLess(t_empty, 1.05)

        rec_drop, t_drop = _run_case(True)
        self.assertEqual(rec_drop['result'], 'success_receipt')
        self.assertEqual(rec_drop['bag_delta'], 1)


class P0P1P2DuskwoodOptimizationTests(unittest.TestCase):
    def test_p0_auto_no_loot_and_lazy_cautious_scan_13s(self):
        from wowclient.cli import _build_patrol_spec, build_parser
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_LEFT, VK_RIGHT, VK_TAB, VK_W
        from wowclient.navigation import heading_to
        from wowclient.patrol import PatrolConfig, WESTFALL_FIGURE8_LOOP, WESTFALL_HOTSPOT_POLYGON, run_patrol

        args = build_parser().parse_args([
            'auto', '--profile', 'duskwood-nw', '--duration', '2100',
            '--cautious-scan', '--chase-rng0', '--no-loot',
        ])
        self.assertTrue(args.no_loot)
        self.assertTrue(args.cautious_scan)
        self.assertTrue(args.chase_rng0)
        cfg_nl, _, _, _ = _build_patrol_spec(
            'duskwood-nw',
            budget=1800.0,
            no_loot=args.no_loot,
            cautious_scan=args.cautious_scan,
            chase_rng0=args.chase_rng0,
        )
        self.assertFalse(cfg_nl.enable_loot)
        self.assertTrue(cfg_nl.enable_cautious_scan)
        self.assertEqual(cfg_nl.cautious_scan_interval_s, 5.0)
        self.assertTrue(cfg_nl.cautious_scan_alternating)

        # Alternating cautious_scan must NOT trigger before 5.0s,
        # and MUST trigger once continuous empty patrol reaches >=5.0s.
        def _run_empty_patrol(budget_s):
            now = [0.0]
            seq = [1]
            pos = [0.5540, 0.4280]
            facing = [heading_to((0.5540, 0.4280), WESTFALL_FIGURE8_LOOP[1])]
            w_held = [False]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class _Lease:
                def __init__(self, fn, duration):
                    self.fn = fn
                    self.end = now[0] + duration
                    self.expired = self

                def is_set(self):
                    return now[0] >= self.end

                def wait(self, _dt):
                    return now[0] >= self.end

                def __enter__(self):
                    self.fn(True)
                    return self

                def __exit__(self, *_exc):
                    self.fn(False)

            class _Backend:
                def send_key(self, vk, down):
                    if vk == VK_W:
                        w_held[0] = down
                    elif vk == VK_LEFT and down:
                        facing[0] = (facing[0] + 0.96) % math.tau
                    elif vk == VK_RIGHT and down:
                        facing[0] = (facing[0] - 0.96) % math.tau
                    elif vk == VK_TAB and down:
                        pass

                def move_mouse_rel(self, _dx, _dy):
                    pass

                def mouse_button(self, _b, _d):
                    pass

                def modifier_held(self):
                    return False

            def decode(_im):
                seq[0] += 1
                now[0] += 0.25
                if w_held[0]:
                    dx = WESTFALL_FIGURE8_LOOP[1][0] - pos[0]
                    dy = WESTFALL_FIGURE8_LOOP[1][1] - pos[1]
                    d = math.hypot(dx, dy)
                    if d > 0.004:
                        pos[0] += (dx / d) * 0.00015
                        pos[1] += (dy / d) * 0.00015
                return make_state(
                    seq=seq[0],
                    map_id=0,
                    zone_hash=HASH_ZONE_WESTFALL,
                    pos_x=pos[0],
                    pos_y=pos[1],
                    facing=facing[0],
                    speed=7.0 if w_held[0] else 0.0,
                    frost_armor=True,
                    arcane_intellect=True,
                    level=21,
                    health=800,
                    max_health=800,
                    power=1200,
                    max_power=1200,
                )

            with tempfile.TemporaryDirectory() as tmp:
                tel = TelemetryReader(
                    capture=lambda: img,
                    display_check=lambda: dict(ready=True),
                    decode_fn=decode,
                    clock=lambda: now[0],
                )
                with ClientRuntime(
                    run_name='lazy_cautious_test',
                    run_dir=Path(tmp) / 'run',
                    telemetry=tel,
                    input_backend=_Backend(),
                    clock=lambda: now[0],
                    sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                ) as rt:
                    with self.assertRaises(RuntimeError):
                        rt.read()
                    rt.read()
                    cfg = PatrolConfig(
                        waypoints=WESTFALL_FIGURE8_LOOP,
                        bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                        zone_hash=HASH_ZONE_WESTFALL,
                        allowed_subzones=None,
                        time_budget_s=budget_s,
                        cruise_heading_tolerance=0.25,
                        enable_cautious_scan=True,
                        skip_arrival_settle=True,
                    )
                    return run_patrol(rt, cfg, lease_type=_Lease)

        short_rec = _run_empty_patrol(3.5)
        self.assertEqual(short_rec['cautious_scans'], 0, short_rec)
        long_rec = _run_empty_patrol(7.5)
        self.assertGreaterEqual(long_rec['cautious_scans'], 1, long_rec)

    def test_p1_duskwood_core_loop_pruned_inside_polygon_and_south_of_lupos(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.patrol import (
            DUSKWOOD_NW_EXCLUSIONS,
            DUSKWOOD_NW_LOOP,
            DUSKWOOD_NW_POLYGON,
            make_polygon_bounds,
        )

        self.assertLessEqual(len(DUSKWOOD_NW_LOOP), 12)
        in_field = make_polygon_bounds(
            DUSKWOOD_NW_POLYGON,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            exclusion_boxes=DUSKWOOD_NW_EXCLUSIONS,
        )
        n = len(DUSKWOOD_NW_LOOP)
        for i, pt in enumerate(DUSKWOOD_NW_LOOP):
            # Strictly south of Lupos buffer (y <= 0.273) and trims barren SW tail (y > 0.36).
            self.assertGreater(pt[1], 0.273, pt)
            self.assertLessEqual(pt[1], 0.360, pt)
            self.assertLessEqual(pt[0], 0.225, pt)
            nxt = DUSKWOOD_NW_LOOP[(i + 1) % n]
            for step in range(11):
                t = step / 10.0
                sx = pt[0] + (nxt[0] - pt[0]) * t
                sy = pt[1] + (nxt[1] - pt[1]) * t
                self.assertGreater(sy, 0.273, (i, sx, sy))
                self.assertTrue(
                    in_field(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=sx, pos_y=sy)),
                    (i, sx, sy),
                )

    def test_p1_multi_attacker_harvest_high_hp_low_target_and_safety_guards(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_SUCCEEDED,
            SPELL_FIRE_BLAST,
            VK_8,
        )

        # Case A: Player HP=85% (>=70%), ordinary Lv21 target at 18% HP (90/500), multiple_attackers=True
        # -> fires 1 instant Fire Blast, kills target for full XP, exits with outcome='multi_harvest_kill'!
        now = [0.0]
        seq = [1]
        ev_serial = [10]
        target_hp = [90]
        xp = [1000]
        events = []
        keys = []

        def send_ok(vk, down):
            if not down:
                return
            keys.append(vk)
            if vk == VK_8:
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=int(now[0] * 1000), reason=0))
                target_hp[0] = 0
                xp[0] += 140

        def read_ok():
            seq[0] += 1
            now[0] += 0.10
            dead_t = target_hp[0] <= 0
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                level=21,
                health=850,
                max_health=1000,
                power=1200,
                max_power=1800,
                combat=True,
                target_guid='0xWOLF_LOW',
                target_exists=not dead_t,
                target_attackable=not dead_t,
                target_dead=dead_t,
                target_class=1,
                target_level=21,
                target_health=target_hp[0],
                target_max_health=500,
                target_attacking_player=not dead_t,
                spell_range=1,
                xp=xp[0],
                event_serial=ev_serial[0],
                events=events[-4:],
            )

        res_ok = engage_single_target(
            read_ok(),
            '0xWOLF_LOW',
            read=read_ok,
            send=send_ok,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            action_bar=ActionBarConfig(prefer_frostbolt=True, fire_blast_key=VK_8, fire_blast_execute_hp_abs=125),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res_ok.outcome, 'multi_harvest_kill')
        self.assertEqual(res_ok.xp_gain, 140)
        self.assertEqual(res_ok.skill_stats['multi_harvest_attempts'], 1)
        self.assertEqual(res_ok.skill_stats['multi_harvest_kills'], 1)
        self.assertEqual(keys, [VK_8])

        # Case B/C/D: Safety guards MUST block harvest and immediately return 'multiple_attackers':
        #   - HP < 70% (600/1000) or < 30% (250/1000)
        #   - Elite target (target_class=2)
        #   - Overleveled target (target_level=23 vs player level=21)
        for label, overrides in (
            ('hp_60pct', dict(health=600, max_health=1000, target_class=1, target_level=21)),
            ('hp_25pct', dict(health=250, max_health=1000, target_class=1, target_level=21)),
            ('elite', dict(health=950, max_health=1000, target_class=2, target_level=21)),
            ('overlevel', dict(health=950, max_health=1000, target_class=1, target_level=23)),
        ):
            t_keys = []
            t_seq = [1]
            def _read(ov=overrides, s_box=t_seq):
                s_box[0] += 1
                return make_state(
                    seq=s_box[0],
                    level=21,
                    power=1200,
                    max_power=1800,
                    combat=True,
                    target_guid='0xGUARD_MOB',
                    target_exists=True,
                    target_attackable=True,
                    target_dead=False,
                    target_health=80,
                    target_max_health=500,
                    target_attacking_player=True,
                    spell_range=1,
                    **ov,
                )
            r = engage_single_target(
                _read(),
                '0xGUARD_MOB',
                read=_read,
                send=lambda vk, down, k=t_keys: k.append(vk) if down else None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                action_bar=ActionBarConfig(prefer_frostbolt=True, fire_blast_key=VK_8),
                clock=lambda: 0.0,
                sleep=lambda _dt: None,
                lease_type=InstantLease,
            )
            self.assertEqual(r.outcome, 'multiple_attackers', label)
            self.assertEqual(r.skill_stats['multi_harvest_attempts'], 0, label)
            self.assertEqual(t_keys, [], label)

    def test_p1_near_river_east_bank_parallel_escape_and_river_fallback(self):
        from wowclient.constants import DUSKWOOD_XY_RATIO, HASH_ZONE_DUSKWOOD
        from wowclient.navigation import duskwood_nw_escape_heading, forward_vector

        # Near West River (0.100 <= x < 0.135): MUST jump perpendicularly into West River
        # (NEVER run parallel south along the riverbank into unknown mobs!), clearing Sven's
        # Camp tents WSW at y=0.340.
        for pt in ((0.112, 0.305), (0.120, 0.380)):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=pt[0], pos_y=pt[1], swimming=False, in_water=False)
            h0 = duskwood_nw_escape_heading(st, attempt=0)
            vx0, vy0 = forward_vector(h0, DUSKWOOD_XY_RATIO)
            self.assertLess(vx0, -0.60, (pt, vx0, vy0))
            self.assertAlmostEqual(vy0, 0.0, places=3)

        # Sven's Camp tent band (y=0.340): jumps WSW into West River clearing tents (vx < 0, vy > 0).
        st_sven = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.108, pos_y=0.340, swimming=False, in_water=False)
        h_sven = duskwood_nw_escape_heading(st_sven, attempt=0)
        vx_s, vy_s = forward_vector(h_sven, DUSKWOOD_XY_RATIO)
        self.assertLess(vx_s, 0.0, (vx_s, vy_s))
        self.assertGreater(vy_s, 0.0, (vx_s, vy_s))
        # The trajectory must pass south of the tents before crossing their eastern edge.
        self.assertGreater(0.340 + (0.108 - 0.096) * vy_s / -vx_s, 0.3580)

        # Already in water (x < 0.100 or swimming=True): keeps immediate West River crossing.
        st_wet = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.094, pos_y=0.380, swimming=True)
        h_wet = duskwood_nw_escape_heading(st_wet, attempt=0)
        vx_w, _vy_w = forward_vector(h_wet, DUSKWOOD_XY_RATIO)
        self.assertLess(vx_w, -0.55)

    def test_p2_auto_cross_slice_aggregates_laps_evocation_and_stall_detours(self):
        from wowclient.auto import AutoConfig, run_auto_leveling
        from wowclient.patrol import PatrolConfig

        now = [0.0]

        class _AutoRT:
            running = True
            command = None
            phase_seconds = {'patrol_leg': 120.5, 'patrol_fight': 480.2, 'rest': 45.0}

            def clock(self):
                return now[0]

            def wait_ready(self):
                return make_state(level=21, xp=15000, xp_max=22400, health=900, max_health=900, bag_items=40)

            def read(self, allow_ui_open=False):
                return self.wait_ready()

        slice_outputs = [
            dict(
                result='time_budget_complete',
                elapsed_s=300.0,
                xp_total_gain=1200,
                kills_with_xp=8,
                xp_per_hour=14400.0,
                laps=2,
                fights=9,
                ambush_fights=1,
                evocation=dict(attempts=2, succeeded=2),
                incidents=[dict(kind='stall_detour', corner=4, ok=True, at_elapsed_s=110.0)],
                combat_skills=dict(fire_blast_attempts=10, fire_blast_succeeded=9, fire_blast_out_of_range=1),
                escape_skills=dict(nova_casts=1, blink_attempts=1, blink_succeeded=1, blink_events=[dict(succeeded=True)]),
                river_returns=[],
                level_up_milestones=[],
                fight_log=[dict(xp=150, ttk_s=12.0), dict(xp=150, ttk_s=14.0)],
                final=make_state(level=21, xp=16200, xp_max=22400, health=900, max_health=900, bag_items=40),
            ),
            dict(
                result='time_budget_complete',
                elapsed_s=300.0,
                xp_total_gain=1500,
                kills_with_xp=10,
                xp_per_hour=18000.0,
                laps=3,
                fights=10,
                ambush_fights=0,
                evocation=dict(attempts=1, succeeded=1),
                incidents=[dict(kind='stall_detour', corner=7, ok=True, at_elapsed_s=210.0)],
                combat_skills=dict(fire_blast_attempts=12, fire_blast_succeeded=11, fire_blast_out_of_range=1),
                escape_skills=dict(nova_casts=0, blink_attempts=0, blink_succeeded=0, blink_events=[]),
                river_returns=[],
                level_up_milestones=[dict(level=22, elapsed_s=250.0)],
                fight_log=[dict(xp=150, ttk_s=10.0)],
                final=make_state(level=22, xp=500, xp_max=23900, health=950, max_health=950, bag_items=40),
            ),
        ]
        idx = [0]

        def fake_patrol(_rt, _cfg, **_kw):
            out = slice_outputs[idx[0]]
            idx[0] += 1
            now[0] += 300.0
            return out

        rec = run_auto_leveling(
            _AutoRT(),
            AutoConfig(profile='duskwood-nw', total_budget_s=600.0, slice_budget_s=300.0),
            build_patrol_fn=lambda _p, _s, _st: (PatrolConfig(), None, None),
            patrol_fn=fake_patrol,
        )
        self.assertEqual(len(rec['slices']), 2)
        self.assertEqual(rec['slices'][0]['laps'], 2)
        self.assertEqual(rec['slices'][1]['laps'], 3)
        self.assertEqual(rec['laps'], 5)
        self.assertEqual(rec['evocation'], dict(attempts=3, succeeded=3))
        self.assertEqual(len(rec['stall_detours']), 2)
        self.assertEqual(rec['combat_skills']['fire_blast_succeeded'], 20)
        self.assertEqual(rec['escape_skills']['blink_succeeded'], 1)
        self.assertEqual(len(rec['level_up_milestones']), 1)
        self.assertIn('patrol_fight', rec['phase_seconds'])

    def test_innkeeper_registry_profiles_and_registration(self):
        from wowclient.town import (
            INNKEEPER_PROFILES,
            InnkeeperSpec,
            get_innkeeper_profile,
            list_innkeeper_profiles,
            register_innkeeper_profile,
        )

        gs = get_innkeeper_profile('goldshire')
        self.assertEqual(gs.key, 'goldshire')
        self.assertEqual(gs.npc_name, 'Innkeeper Farley')
        self.assertEqual(gs.inn_name, "Lion's Pride Inn")
        self.assertEqual(gs.zone, 'elwynn')
        self.assertTrue(gs.outdoor_approach)
        self.assertTrue(gs.indoor_approach)
        self.assertTrue(gs.walk_out)
        self.assertIn('goldshire', list_innkeeper_profiles())
        # Case-insensitive lookup.
        self.assertIs(get_innkeeper_profile('Goldshire'), gs)

        # Registering a new innkeeper profile dynamically works cleanly without altering core code.
        custom = InnkeeperSpec(
            key='darkshire_test',
            npc_name='Innkeeper Trelayne',
            inn_name='Scarlet Raven Tavern',
            zone='duskwood',
            stand_xy=(0.738, 0.442),
            face_heading=1.57,
        )
        try:
            register_innkeeper_profile(custom)
            self.assertIs(get_innkeeper_profile('darkshire_test'), custom)
            self.assertIn('darkshire_test', list_innkeeper_profiles())
        finally:
            INNKEEPER_PROFILES.pop('darkshire_test', None)

        with self.assertRaises(KeyError):
            get_innkeeper_profile('nonexistent_inn')
        with self.assertRaises(ValueError):
            register_innkeeper_profile('not_a_spec')

    def test_innkeeper_uiparent_center_scaling_and_goldshire_route_continuity(self):
        from wowclient.constants import UI_BASE_HEIGHT, UI_BASE_WIDTH_16_9
        from wowclient.navigation import (
            GOLDSHIRE_INN_DOOR_TO_FARLEY,
            GOLDSHIRE_INN_FARLEY_TO_ROAD,
            GOLDSHIRE_ROAD_TO_INN_DOOR,
            GOLDSHIRE_ROAD_TO_INN_FARLEY,
        )
        from wowclient.town import INNKEEPER_FARLEY_SCAN_POINTS, _uiparent_center_to_raw_ui

        # Scaling check across ui_height=768 (uiScale=1.0) vs ui_height=1080 (uiScale=0.711).
        rx1, ry1 = _uiparent_center_to_raw_ui(-67, 212, {'ui_height': 768})
        self.assertAlmostEqual(rx1, UI_BASE_WIDTH_16_9 / 2.0 - 67.0, places=1)
        self.assertAlmostEqual(ry1, UI_BASE_HEIGHT - 212.0, places=1)

        rx2, ry2 = _uiparent_center_to_raw_ui(-67, 212, {'ui_height': 1080})
        scale2 = 768.0 / 1080.0
        self.assertAlmostEqual(rx2, UI_BASE_WIDTH_16_9 / 2.0 - 67.0 * scale2, places=1)
        self.assertAlmostEqual(ry2, UI_BASE_HEIGHT - 212.0 * scale2, places=1)
        self.assertGreater(rx2, rx1)  # Smaller uiScale pulls Accept button closer to center.

        # All Farley scan points strictly stay above the y=664..672 telemetry strip.
        for _sx, sy in INNKEEPER_FARLEY_SCAN_POINTS:
            self.assertLessEqual(sy, 600)

        # Goldshire route continuity: road -> door -> Farley -> road.
        self.assertEqual(GOLDSHIRE_ROAD_TO_INN_FARLEY, GOLDSHIRE_ROAD_TO_INN_DOOR + GOLDSHIRE_INN_DOOR_TO_FARLEY)
        self.assertEqual(GOLDSHIRE_INN_FARLEY_TO_ROAD[-1], (0.430, 0.650))

    def test_bind_hearthstone_at_innkeeper_happy_path_and_audit(self):
        import wowclient.town as town_mod

        sim = {'clicks': [], 'chats': [], 'seq': 1, 'popup_open': False}

        class _FakeIO:
            def capture(self, *_args, **_kwargs):
                pass

        class _FakeTel:
            def capture(self):
                return None

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = _FakeIO()
                self.telemetry = _FakeTel()
                self.latest = make_state(seq=1, ui_height=1080)

            def phase(self, _name):
                pass

            def clock(self):
                return float(sim['seq']) * 0.1

            def sleep(self, _dt):
                pass

            def read(self, allow_ui_open=True):
                sim['seq'] += 1
                focus = HASH_STATIC_POPUP_BUTTON1 if sim['popup_open'] else 0
                self.latest = make_state(seq=sim['seq'], ui_height=1080, mouse_focus_hash=focus)
                return self.latest

        def fake_interact(runtime, npc_name, **kwargs):
            return dict(ok=True, reason='interacted', npc_name=npc_name, state=runtime.read())

        def fake_chat(runtime, text, **kwargs):
            sim['chats'].append(text)
            return dict(ok=True, reason='sent', state=runtime.read())

        def fake_click(runtime, target_xy, button_name, **kwargs):
            sim['clicks'].append(button_name)
            st = runtime.read()
            base = dict(
                button_name=button_name,
                expected_hash=name_hash(button_name),
                observed_hash=name_hash(button_name),
                cursor=[0, 0],
                target_raw=list(target_xy),
                steps=1,
                state=st,
            )
            if button_name == 'GossipTitleButton1':
                sim['popup_open'] = True
                return dict(base, ok=True, reason='clicked', clicked=True)
            if button_name == 'StaticPopup1Button1':
                sim['popup_open'] = False
                return dict(base, ok=True, reason='clicked', clicked=True)
            if button_name == 'GossipFrameCloseButton':
                return dict(base, ok=False, reason='timeout', clicked=False, observed_hash=0)
            return dict(base, ok=False, reason='unexpected', clicked=False)

        orig_interact = town_mod.interact_with_target_npc
        orig_chat = town_mod.send_chat_command
        orig_click = town_mod.click_named_button
        town_mod.interact_with_target_npc = fake_interact
        town_mod.send_chat_command = fake_chat
        town_mod.click_named_button = fake_click
        try:
            rec = town_mod.bind_hearthstone_at_innkeeper(_FakeRT(), inn='goldshire', audit_bind_location=True)
        finally:
            town_mod.interact_with_target_npc = orig_interact
            town_mod.send_chat_command = orig_chat
            town_mod.click_named_button = orig_click

        self.assertEqual(rec['result'], 'bound')
        self.assertEqual(rec['inn_key'], 'goldshire')
        self.assertEqual(rec['npc_name'], 'Innkeeper Farley')
        self.assertTrue(rec['popup']['ok'])
        self.assertTrue(rec['popup_dismissed'])
        self.assertEqual(sim['clicks'], ['GossipTitleButton1', 'StaticPopup1Button1', 'GossipFrameCloseButton'])
        self.assertEqual(sim['chats'], ['/run print("BIND",GetBindLocation())'])

    def test_bind_hearthstone_gossip_fallback_and_popup_cancel_guard(self):
        import wowclient.town as town_mod

        class _FakeIO:
            def capture(self, *_args, **_kwargs):
                pass

        class _FakeTel:
            def capture(self):
                return None

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = _FakeIO()
                self.telemetry = _FakeTel()
                self.seq = 1
                self.latest = make_state(seq=1, ui_height=768)

            def phase(self, _name):
                pass

            def clock(self):
                return float(self.seq) * 0.1

            def sleep(self, _dt):
                pass

            def read(self, allow_ui_open=True):
                self.seq += 1
                self.latest = make_state(seq=self.seq, ui_height=768)
                return self.latest

        orig_interact = town_mod.interact_with_target_npc
        orig_click = town_mod.click_named_button
        try:
            # Case A: GossipTitleButton1 hidden -> falls back cleanly to GossipTitleButton2,
            # but StaticPopup1Button1 never receives focus (only Cancel button visible) -> refuses to click Cancel.
            clicks_a = []
            cancel_hash = name_hash('StaticPopup1Button2')

            def fake_click_a(runtime, target_xy, button_name, **kwargs):
                clicks_a.append(button_name)
                st = runtime.read()
                base = dict(
                    button_name=button_name,
                    expected_hash=name_hash(button_name),
                    observed_hash=0,
                    cursor=[0, 0],
                    target_raw=list(target_xy),
                    steps=1,
                    state=st,
                )
                if button_name == 'GossipTitleButton2':
                    return dict(base, ok=True, reason='clicked', clicked=True, observed_hash=name_hash(button_name))
                if button_name == 'StaticPopup1Button1':
                    return dict(base, ok=False, reason='timeout', clicked=False, observed_hash=cancel_hash)
                if button_name == 'GossipFrameCloseButton':
                    return dict(base, ok=True, reason='clicked', clicked=True, observed_hash=name_hash(button_name))
                return dict(base, ok=False, reason='timeout', clicked=False)

            town_mod.interact_with_target_npc = lambda rt, npc, **kw: dict(ok=True, reason='interacted', npc_name=npc, state=rt.read())
            town_mod.click_named_button = fake_click_a
            rec_a = town_mod.bind_hearthstone_at_innkeeper(
                _FakeRT(),
                inn='goldshire',
                popup_candidates=(('uiparent_center', (-67, 212)), ('uiparent_center', (-67, 224))),
            )
            self.assertEqual(rec_a['result'], 'popup_not_focused')
            self.assertEqual(rec_a['gossip']['button_name'], 'GossipTitleButton2')
            self.assertEqual(len(rec_a['popup_attempts']), 2)
            self.assertTrue(all(a['observed_hash'] == cancel_hash and not a['ok'] for a in rec_a['popup_attempts']))
            self.assertNotIn('StaticPopup1Button2', clicks_a)
            self.assertTrue(rec_a['close']['ok'])

            # Case B: NPC interact failure propagates cleanly without attempting gossip/popup clicks.
            clicks_b = []
            town_mod.interact_with_target_npc = lambda rt, npc, **kw: dict(ok=False, reason='npc_hover_not_found', state=rt.read())
            town_mod.click_named_button = lambda *a, **kw: clicks_b.append(a)
            rec_b = town_mod.bind_hearthstone_at_innkeeper(_FakeRT(), inn='goldshire')
            self.assertEqual(rec_b['result'], 'interact_npc_hover_not_found')
            self.assertEqual(clicks_b, [])
        finally:
            town_mod.interact_with_target_npc = orig_interact
            town_mod.click_named_button = orig_click

    def test_cli_bind_hearthstone_parser_and_walk_routes(self):
        from wowclient.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(['bind-hearthstone', '--inn', 'goldshire', '--enter-first', '--audit'])
        self.assertEqual(args.inn, 'goldshire')
        self.assertTrue(args.enter_first)
        self.assertTrue(args.audit)
        self.assertFalse(args.skip_walk_in)
        self.assertFalse(args.skip_walk_out)

        walk_args = parser.parse_args(['walk', '--route', 'goldshire-innkeeper'])
        self.assertEqual(walk_args.route, 'goldshire-innkeeper')
        walk_out = parser.parse_args(['walk', '--route', 'innkeeper-road'])
        self.assertEqual(walk_out.route, 'innkeeper-road')


class Top123EfficiencyOptimizationTests(unittest.TestCase):
    def test_top1_rest_hp_only_drinks_opportunistically_and_exits_at_hp_target(self):
        from wowclient.constants import VK_0, VK_9, VK_F1, VK_F4
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        tapped = []
        hp = [780]   # 78% < 85% triggers HP-only rest
        mp = [1500]  # Enough mana to pull, but HR-008 permits simultaneous drinking.
        eating = [False]

        class _HpOnlyRT:
            running = True
            observed_max_power = 2000

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if eating[0]:
                    hp[0] = min(1000, hp[0] + 40)

            def phase(self, _name):
                pass

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_0:
                    eating[0] = True

            def read(self):
                return make_state(
                    health=hp[0],
                    max_health=1000,
                    power=mp[0],
                    max_power=2000,
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=True,
                    drinking=False,
                    eating=eating[0],
                )

        after = rest_until_ready(_HpOnlyRT(), rest_sync_mode='decoupled', target_hp_pct=87)
        self.assertIn(VK_0, tapped)
        self.assertIn(VK_9, tapped)
        self.assertNotIn(VK_F1, tapped)
        self.assertNotIn(VK_F4, tapped)
        # Stops right after reaching >= 87% HP without waiting to drink to 80% mana (1600)
        self.assertGreaterEqual(after['health'], 870)
        self.assertLess(after['health'], 950)
        self.assertEqual(after['power'], 1500)

    def test_top1_rest_low_mana_under_45pct_still_drinks_to_80pct(self):
        from wowclient.constants import VK_0, VK_9
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        tapped = []
        hp = [740]  # 74% < 80% triggers rest
        mp = [800]  # 40% of 2000 (< 45% mp_trigger_pct -> MUST drink to 80% = 1600!)
        eating = [False]
        drinking = [False]

        class _LowMpRT:
            running = True
            observed_max_power = 2000

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if eating[0]:
                    hp[0] = min(1000, hp[0] + 50)
                if drinking[0]:
                    mp[0] = min(2000, mp[0] + 150)

            def phase(self, _name):
                pass

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_0:
                    eating[0] = True
                elif vk == VK_9:
                    drinking[0] = True

            def read(self):
                return make_state(
                    health=hp[0],
                    max_health=1000,
                    power=mp[0],
                    max_power=2000,
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=True,
                    drinking=drinking[0],
                    eating=eating[0],
                )

        after = rest_until_ready(_LowMpRT())
        self.assertIn(VK_9, tapped)
        self.assertIn(VK_0, tapped)
        self.assertGreaterEqual(after['power'], 1600)
        self.assertGreaterEqual(after['health'], 800)

    def test_top1_default_min_hp_80_and_conjure_water_batch_20_bottles(self):
        from wowclient.cli import _build_patrol_spec, build_parser
        from wowclient.targeting import conjure_water_batch

        pat_args = build_parser().parse_args(['patrol', '--profile', 'duskwood-nw'])
        auto_args = build_parser().parse_args(['auto', '--profile', 'duskwood-nw'])
        self.assertEqual(pat_args.min_hp_pct, 85)
        self.assertEqual(auto_args.min_hp_pct, 85)
        self.assertEqual(pat_args.min_mana_pct, 70)
        self.assertEqual(auto_args.min_mana_pct, 70)
        cfg, _, _, _ = _build_patrol_spec('duskwood-nw')
        self.assertEqual(cfg.target_policy.min_player_hp_pct, 85)
        self.assertEqual(cfg.target_policy.min_player_mana_pct, 48)

        # At Lv22 (6 bottles/cast), default conjure_water_batch (target_bottles=20) casts 4 times (24 bottles).
        now = [0.0]
        seq = [1]
        bar = ActionBarConfig()
        sim = {'power': 1800, 'has_water': False, 'casting_ticks': 0}

        class _Lv22WaterRT:
            running = True
            observed_max_power = 1800

            @staticmethod
            def clock():
                return now[0]

            @staticmethod
            def sleep(dt):
                now[0] += dt

            @staticmethod
            def tap_key(vk):
                if vk == bar.conjure_water_key:
                    sim['power'] = max(0, sim['power'] - 180)
                    sim['has_water'] = True
                    sim['casting_ticks'] = 1

            @staticmethod
            def read(allow_ui_open=True):
                seq[0] += 1
                casting = sim['casting_ticks'] > 0
                if casting:
                    sim['casting_ticks'] -= 1
                return make_state(
                    seq=seq[0], level=22, health=967, max_health=967,
                    power=sim['power'], has_water=sim['has_water'],
                    casting=casting, consumables_telemetry=True,
                )

        rt = _Lv22WaterRT()
        _st, casts, bottles = conjure_water_batch(rt, rt.read(), action_bar=bar, deadline=60.0)
        self.assertEqual(casts, 4)
        self.assertEqual(bottles, 24)

    def test_top2_fire_blast_range_suppression_first_two_casts_and_melee_execute(self):
        from wowclient.cli import _build_patrol_spec
        from wowclient.rotation import CombatContext, build_combat_rotation

        _cfg, _, _, bar = _build_patrol_spec('duskwood-nw', budget=1200.0)
        self.assertEqual(bar.fire_blast_execute_hp_abs, 155)
        self.assertEqual(bar.fire_blast_execute_min_casts, 3)
        self.assertEqual(bar.fire_blast_weave_close_casts, 4)

        rot = build_combat_rotation(bar)
        fb = rot.get('fire_blast')
        ctx = CombatContext(guid='0xWOLF', start_hp=967, deadline=30.0)

        # After 2 Frostbolts (mob still closing from 30yd, player undamaged): suppressed even at 150 HP!
        ctx.casts = [dict(spell='frostbolt', result='started')] * 2
        st_far_low = make_state(level=22, health=967, max_health=967, power=1500, combat=True,
                                target_health=150, target_max_health=500, target_distance=6552.6)
        self.assertIsNone(fb.trigger_mode(st_far_low, ctx, 5.0))

        # If player took melee hit (closed to melee), execute fires immediately even at 2 casts!
        st_melee_low = make_state(level=22, health=920, max_health=967, power=1500, combat=True,
                                  target_health=150, target_max_health=500, target_distance=6552.6)
        self.assertEqual(fb.trigger_mode(st_melee_low, ctx, 5.0), 'execute')

        # After 3 Frostbolts: undamaged + target still 240 HP (>155) -> weave suppressed until close or 4th cast!
        ctx.casts = [dict(spell='frostbolt', result='started')] * 3
        st_far_mid = make_state(level=22, health=967, max_health=967, power=1500, combat=True,
                                target_health=240, target_max_health=500, target_distance=6552.6)
        self.assertIsNone(fb.trigger_mode(st_far_mid, ctx, 7.0))

        # After 3 Frostbolts: target <= 155 HP -> execute fires!
        self.assertEqual(fb.trigger_mode(st_far_low, ctx, 7.0), 'execute')

        # Default Scheme B (`fire_blast_weave_enabled=False`): suppresses non-execute, non-shatter
        # mid-HP weave even at close range or melee hit, while preserving execute & shatter_combo!
        ctx.casts = [dict(spell='frostbolt', result='started')] * 4
        self.assertFalse(bar.fire_blast_weave_enabled)
        self.assertIsNone(fb.trigger_mode(st_far_mid, ctx, 9.5))
        st_melee_mid = dict(st_far_mid, health=920)
        self.assertIsNone(fb.trigger_mode(st_melee_mid, ctx, 9.5))
        st_known_close_mid = dict(st_far_mid, target_distance=18.5)
        self.assertIsNone(fb.trigger_mode(st_known_close_mid, ctx, 9.5))
        # Execute (<=155 HP) still triggers even without taking a melee hit!
        self.assertEqual(fb.trigger_mode(st_far_low, ctx, 9.5), 'execute')

        # Opt-in weave (`fire_blast_weave_enabled=True`): Duskwood weave_require_close still
        # suppresses blind weave OOR probes, while melee hit or known <=20yd triggers weave!
        bar_weave = ActionBarConfig(**{**vars(bar), 'fire_blast_weave_enabled': True})
        fb_weave = build_combat_rotation(bar_weave).get('fire_blast')
        self.assertIsNone(fb_weave.trigger_mode(st_far_mid, ctx, 9.5))
        self.assertEqual(fb_weave.trigger_mode(st_melee_mid, ctx, 9.5), 'weave')
        self.assertEqual(fb_weave.trigger_mode(st_known_close_mid, ctx, 9.5), 'weave')
        self.assertEqual(fb_weave.trigger_mode(st_far_low, ctx, 9.5), 'execute')

    def test_top2_multi_harvest_65pct_hp_and_155hp_execute_threshold(self):
        from wowclient.combat import _can_multi_attacker_harvest
        from wowclient.constants import ActionBarConfig, VK_8
        from wowclient.rotation import CombatContext

        bar = ActionBarConfig(prefer_frostbolt=True, fire_blast_key=VK_8, fire_blast_execute_hp_abs=155)
        ctx = CombatContext(guid='0xGHOUL', start_hp=967, deadline=30.0)
        ctx.casts = [dict(spell='frostbolt', result='started')] * 4

        # 66% HP + 4 Frostbolts + target at 150/500 HP -> harvest allowed!
        st_ok = make_state(level=22, health=640, max_health=967, power=900, combat=True,
                           target_guid='0xGHOUL', target_exists=True, target_attackable=True,
                           target_dead=False, target_class=1, target_level=22,
                           target_health=150, target_max_health=500, spell_range=1)
        self.assertTrue(_can_multi_attacker_harvest(st_ok, '0xGHOUL', ctx, bar))

        # 60% HP (< 65%) -> strictly blocked!
        st_low_hp = dict(st_ok, health=580)
        self.assertFalse(_can_multi_attacker_harvest(st_low_hp, '0xGHOUL', ctx, bar))

    def test_top2_smart_overkill_wait_skips_high_hp_after_inflated_observed_hit(self):
        from wowclient.constants import ActionBarConfig
        from wowclient.rotation import CombatContext, build_combat_rotation

        def _run_primary_step(target_hp, observed_hit):
            now = [0.0]
            casting = [False]
            t_hp = [target_hp]
            ctx = CombatContext(guid='0xWOLF', start_hp=967, deadline=30.0, last_target_hp=target_hp)
            ctx.record_damage_sample(130)
            ctx.record_damage_sample(observed_hit)
            rot = build_combat_rotation(ActionBarConfig(prefer_frostbolt=True, combat_skills=('frostbolt',)))
            fb_mod = rot.get('frostbolt')

            def read():
                now[0] += 0.05
                # Cast finishes after 0.25s; HP stays unchanged to simulate in-flight projectile.
                c_flag = casting[0] and now[0] < 0.25
                return make_state(
                    level=22, health=967, max_health=967, power=1500, combat=True,
                    casting=c_flag, target_guid='0xWOLF', target_exists=True,
                    target_attackable=True, target_dead=False, target_health=t_hp[0],
                    target_max_health=532, spell_range=1,
                )

            def cast_exec(_st, _sp, _ctx):
                casting[0] = True
                st = read()
                return 'started', [dict(spell='frostbolt', result='started')], [], st

            executors = dict(
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                read=read,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                can_act=lambda _s: True,
                primary_cast=cast_exec,
                facing_correct=lambda st, _sp: ('ok', st),
            )
            fb_mod.execute(read(), ctx, executors)
            return ctx.skill_counts['overkill_waits'], now[0]

        # Even if observed_hit=220 (crit/FB combo), target at 180 HP (>115) skips overkill_wait with zero pause!
        waits_hi, elapsed_hi = _run_primary_step(target_hp=180, observed_hit=220)
        self.assertEqual(waits_hi, 0)

        # Target at 105 HP (<=115) waits for in-flight bolt!
        waits_lo, elapsed_lo = _run_primary_step(target_hp=105, observed_hit=220)
        self.assertEqual(waits_lo, 1)
        self.assertGreater(elapsed_lo, elapsed_hi + 0.25)

    def test_top3_duskwood_pruned_8_waypoint_loop_and_fast_patrol_tuning(self):
        from wowclient.cli import _build_patrol_spec
        from wowclient.patrol import DUSKWOOD_NW_LOOP
        from wowclient.targeting import effective_max_target_level

        self.assertEqual(len(DUSKWOOD_NW_LOOP), 8)
        for pt in DUSKWOOD_NW_LOOP:
            self.assertGreaterEqual(pt[0], 0.114, pt)
            self.assertLessEqual(pt[0], 0.215, pt)
            self.assertGreater(pt[1], 0.273, pt)
            self.assertLessEqual(pt[1], 0.330, pt)

        cfg, _, _, _ = _build_patrol_spec('duskwood-nw', budget=1200.0, cautious_scan=True, chase_rng0=True, no_loot=True)
        self.assertAlmostEqual(cfg.cruise_heading_tolerance, 0.34, places=3)
        self.assertAlmostEqual(cfg.tab_interval_s, 0.42, places=3)
        self.assertAlmostEqual(cfg.critter_tab_interval_s, 0.22, places=3)
        self.assertAlmostEqual(cfg.cautious_scan_interval_s, 5.0, places=3)
        self.assertEqual(cfg.target_policy.max_level, 23)
        self.assertEqual(effective_max_target_level(cfg.target_policy.max_level, 22), 23)
        self.assertEqual(effective_max_target_level(cfg.target_policy.max_level, 20), 22)
        self.assertEqual(effective_max_target_level(cfg.target_policy.max_level, 20, max_level_delta=1), 21)


class DuskwoodExpandedNorthLoopTests(unittest.TestCase):
    def test_duskwood_north_15_waypoint_geometry_exclusions_and_west_buffer(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.navigation import (
            duskwood_north_escape_bounds,
            duskwood_north_safe_start_corridor,
        )
        from wowclient.patrol import (
            DUSKWOOD_NORTH_BOX,
            DUSKWOOD_NORTH_EXCLUSIONS,
            DUSKWOOD_NORTH_LOOP,
            DUSKWOOD_NORTH_POLYGON,
            make_polygon_bounds,
        )

        self.assertTrue(12 <= len(DUSKWOOD_NORTH_LOOP) <= 16, len(DUSKWOOD_NORTH_LOOP))
        poly_bounds = make_polygon_bounds(
            DUSKWOOD_NORTH_POLYGON,
            zone_hash=HASH_ZONE_DUSKWOOD,
            allowed_subzones=None,
            exclusion_boxes=DUSKWOOD_NORTH_EXCLUSIONS,
        )
        bx0, bx1, by0, by1 = DUSKWOOD_NORTH_BOX
        n = len(DUSKWOOD_NORTH_LOOP)
        for i, pt in enumerate(DUSKWOOD_NORTH_LOOP):
            # West edge buffer x >= 0.114 strictly preserved on every waypoint.
            self.assertGreaterEqual(pt[0], 0.114, pt)
            nxt = DUSKWOOD_NORTH_LOOP[(i + 1) % n]
            for step in range(21):
                t = step / 20.0
                px = pt[0] + (nxt[0] - pt[0]) * t
                py = pt[1] + (nxt[1] - pt[1]) * t
                self.assertTrue(bx0 <= px <= bx1 and by0 <= py <= by1, (i, step, px, py))
                st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=px, pos_y=py)
                self.assertTrue(poly_bounds(st), (i, step, px, py))
                self.assertTrue(duskwood_north_escape_bounds(st), (i, step, px, py))
                for ex0, ex1, ey0, ey1 in DUSKWOOD_NORTH_EXCLUSIONS:
                    self.assertFalse(ex0 <= px <= ex1 and ey0 <= py <= ey1, (i, step, px, py))

        # Known start point (0.1287, 0.2756) must be valid inside bounds and start corridor.
        st_cur = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.1287, pos_y=0.2756)
        self.assertTrue(poly_bounds(st_cur))
        self.assertTrue(duskwood_north_safe_start_corridor(st_cur))

        # All major Lv24+/Elite danger spots must be strictly outside bounds & marked hard_danger.
        danger_pts = (
            (0.1690, 0.3340),  # Morbent Fel (Lv32 Elite)
            (0.1755, 0.3593),  # Mor'Ladim (Lv30 Elite)
            (0.2811, 0.3146),  # Abercrombie shack
            (0.3086, 0.3250),  # Black Widow Hatchling (Lv24-25)
            (0.3502, 0.3235),  # Black Widow Hatchling (Lv24-25)
            (0.4539, 0.3956),  # Twilight Grove / Taerar
            (0.0820, 0.3400),  # Sven's Camp
        )
        for dx, dy in danger_pts:
            st_d = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=dx, pos_y=dy)
            self.assertFalse(poly_bounds(st_d), (dx, dy))
            self.assertFalse(duskwood_north_escape_bounds(st_d), (dx, dy))
            self.assertTrue(duskwood_north_escape_bounds.hard_danger_fn(st_d), (dx, dy))

    def test_duskwood_north_escape_heading_never_tilts_north_and_clears_dangers(self):
        from wowclient.constants import DUSKWOOD_XY_RATIO, HASH_ZONE_DUSKWOOD
        from wowclient.navigation import (
            duskwood_north_escape_bounds,
            duskwood_north_escape_heading,
            forward_vector,
        )
        from wowclient.patrol import DUSKWOOD_NORTH_LOOP

        # Every Duskwood North escape heading must clear all land redlines (Raven Hill,
        # Black Widows, Abercrombie, Forlorn Rowe, Sven's Camp, Twilight Grove); points
        # near the North Nazferiti River jump perpendicularly North into the river instead
        # of running parallel down the unknown shore!
        for pt in DUSKWOOD_NORTH_LOOP:
            st = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=pt[0], pos_y=pt[1])
            prev_h = None
            for attempt in range(4):
                h = duskwood_north_escape_heading(st, attempt=attempt, prev_heading=prev_h)
                vx, vy = forward_vector(h, DUSKWOOD_XY_RATIO)
                for step_d in (0.006, 0.014):
                    probe = dict(st, pos_x=pt[0] + vx * step_d, pos_y=pt[1] + vy * step_d)
                    self.assertFalse(duskwood_north_escape_bounds.hard_danger_fn(probe), (pt, attempt, h, probe['pos_x'], probe['pos_y']))
                prev_h = h

        # Near North Nazferiti River (e.g. P9 0.372,0.208): jumps perpendicularly North (vy < -0.75).
        st_nr = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.372, pos_y=0.208)
        h_nr = duskwood_north_escape_heading(st_nr, attempt=0)
        _vx_nr, vy_nr = forward_vector(h_nr, DUSKWOOD_XY_RATIO)
        self.assertLess(vy_nr, -0.75, (h_nr, vy_nr))

    def test_duskwood_north_cli_profile_and_close_range_fire_blast_weave(self):
        from wowclient.cli import _build_patrol_spec, build_parser
        from wowclient.navigation import duskwood_north_escape_bounds, duskwood_north_escape_heading
        from wowclient.patrol import DUSKWOOD_NORTH_LOOP
        from wowclient.rotation import CombatContext, build_combat_rotation
        from wowclient.targeting import effective_max_target_level

        pat_args = build_parser().parse_args(['patrol', '--profile', 'duskwood-north'])
        auto_args = build_parser().parse_args(['auto', '--profile', 'duskwood-north'])
        self.assertEqual(pat_args.profile, 'duskwood-north')
        self.assertEqual(auto_args.profile, 'duskwood-north')

        cfg, esc_h, esc_b, bar = _build_patrol_spec('duskwood-north', budget=1500.0, cautious_scan=True, chase_rng0=True, no_loot=True)
        self.assertEqual(cfg.waypoints, DUSKWOOD_NORTH_LOOP)
        self.assertIs(esc_h, duskwood_north_escape_heading)
        self.assertIs(esc_b, duskwood_north_escape_bounds)
        self.assertEqual(cfg.target_policy.min_level, 19)
        self.assertEqual(cfg.target_policy.max_level, 23)
        self.assertEqual(effective_max_target_level(cfg.target_policy.max_level, 22), 23)
        self.assertFalse(bar.fire_blast_weave_enabled)
        self.assertTrue(bar.fire_blast_weave_require_close)
        self.assertEqual(bar.fire_blast_execute_hp_abs, 155)

        rot = build_combat_rotation(bar)
        fb = rot.get('fire_blast')
        ctx = CombatContext(guid='0xWOLF', start_hp=967, deadline=30.0)
        ctx.casts = [dict(spell='frostbolt', result='started')] * 5

        # Default Scheme B (`fire_blast_weave_enabled=False`): suppresses non-execute, non-shatter
        # mid-HP weave even at <=20yd or melee hit; <=155 HP execute & frozen shatter still fire!
        st_blind = make_state(level=22, health=967, max_health=967, power=1500, combat=True,
                              target_health=220, target_max_health=530, target_distance=6552.6)
        self.assertIsNone(fb.trigger_mode(st_blind, ctx, 12.0))
        self.assertIsNone(fb.trigger_mode(dict(st_blind, target_distance=19.0), ctx, 12.0))
        self.assertIsNone(fb.trigger_mode(dict(st_blind, target_distance=24.0), ctx, 12.0))
        self.assertIsNone(fb.trigger_mode(dict(st_blind, health=900), ctx, 12.0))
        self.assertEqual(fb.trigger_mode(dict(st_blind, target_distance=19.0, target_frozen=True), ctx, 12.0), 'shatter_combo')
        # <=155 HP execute -> triggers even if undamaged!
        self.assertEqual(fb.trigger_mode(dict(st_blind, target_health=150), ctx, 12.0), 'execute')

        # Opt-in weave (`fire_blast_weave_enabled=True`): close-range gating preserved!
        fb_optin = build_combat_rotation(ActionBarConfig(**{**vars(bar), 'fire_blast_weave_enabled': True})).get('fire_blast')
        self.assertIsNone(fb_optin.trigger_mode(st_blind, ctx, 12.0))
        self.assertEqual(fb_optin.trigger_mode(dict(st_blind, target_distance=19.0), ctx, 12.0), 'weave')
        self.assertIsNone(fb_optin.trigger_mode(dict(st_blind, target_distance=24.0), ctx, 12.0))
        self.assertEqual(fb_optin.trigger_mode(dict(st_blind, health=900), ctx, 12.0), 'weave')
        self.assertEqual(fb_optin.trigger_mode(dict(st_blind, target_health=150), ctx, 12.0), 'execute')


class ColdStartManaAndConjureWaterTests(unittest.TestCase):
    def test_cold_start_mana_floor_and_conjure_water_min_mana_helpers(self):
        from wowclient.targeting import (
            effective_conjure_water_min_mana,
            effective_max_power,
            estimated_mage_max_power_floor,
        )

        self.assertEqual(estimated_mage_max_power_floor(0), 0)
        self.assertEqual(estimated_mage_max_power_floor(12), 0)
        self.assertGreaterEqual(estimated_mage_max_power_floor(20), 1100)
        self.assertGreaterEqual(estimated_mage_max_power_floor(22), 1200)
        self.assertGreater(estimated_mage_max_power_floor(23), estimated_mage_max_power_floor(22))
        self.assertGreaterEqual(estimated_mage_max_power_floor(30), 1800)

        self.assertEqual(effective_conjure_water_min_mana(12, 60), 60)
        self.assertGreaterEqual(effective_conjure_water_min_mana(20, 60), 430)
        self.assertGreaterEqual(effective_conjure_water_min_mana(22, 60), 430)
        self.assertGreaterEqual(effective_conjure_water_min_mana(30, 60), 790)

        class _RT:
            observed_max_power = 350

        rt = _RT()
        # v19 telemetry omits max_power (0) -> Lv22 cold start uses >= 1200 floor instead of 350!
        st_v19 = make_state(level=22, power=350, max_power=0)
        self.assertGreaterEqual(effective_max_power(rt, st_v19), 1200)
        # Explicit max_power (> 0) is respected directly without floor inflation.
        st_explicit = make_state(level=22, power=350, max_power=900)
        self.assertEqual(effective_max_power(rt, st_explicit), 900)
        # Once observed_max_power exceeds floor, true observed max wins.
        rt.observed_max_power = 1950
        self.assertEqual(effective_max_power(rt, st_v19), 1950)

    def test_cold_start_low_mana_no_water_triggers_evocation_then_conjures_and_drinks(self):
        from wowclient.constants import SPELL_EVOCATION, VK_9, VK_F1, VK_F4
        from wowclient.rotation import EvocationTracker
        from wowclient.targeting import ensure_mage_ready

        now = [0.0]
        seq = [1]
        sim = dict(
            power=350,
            true_max_power=1950,
            has_water=False,
            has_food=True,
            drinking=False,
            evo_until=-1e9,
            conjure_ticks=0,
        )
        tapped = []
        premature_conjure_mp = []
        evo_tracker = EvocationTracker(cooldown_s=240.0)

        class _ColdStartRT:
            running = True
            observed_max_power = 350

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if now[0] < sim['evo_until']:
                    # Evocation channels 8s -> +1200 MP total (350 -> 1550)
                    sim['power'] = min(sim['true_max_power'], sim['power'] + int(dt * 155))
                elif sim['drinking']:
                    sim['power'] = min(sim['true_max_power'], sim['power'] + int(dt * 95))
                if sim['power'] > self.observed_max_power:
                    self.observed_max_power = sim['power']

            def phase(self, _p):
                pass

            def send_key(self, _vk, _down):
                pass

            def tap_key(self, vk):
                tapped.append((vk, sim['power']))
                if vk == VK_F1:
                    sim['drinking'] = False
                    sim['evo_until'] = now[0] + 8.0
                elif vk == VK_F4:
                    sim['drinking'] = False
                    if sim['power'] < 420:
                        # Conjure Water R3 real cost ~420 MP: fails silently if cast OOM!
                        premature_conjure_mp.append(sim['power'])
                    else:
                        sim['power'] = max(0, sim['power'] - 420)
                        sim['has_water'] = True
                        sim['conjure_ticks'] = 1
                elif vk == VK_9 and sim['has_water']:
                    sim['drinking'] = True

            def read(self, allow_ui_open=False):
                seq[0] += 1
                casting = (now[0] < sim['evo_until']) or (sim['conjure_ticks'] > 0)
                if sim['conjure_ticks'] > 0:
                    sim['conjure_ticks'] -= 1
                if sim['power'] > self.observed_max_power:
                    self.observed_max_power = sim['power']
                # v19 telemetry omits max_power (0)!
                return make_state(
                    seq=seq[0],
                    level=22,
                    health=912,
                    max_health=967,
                    power=sim['power'],
                    max_power=0,
                    frost_armor=True,
                    arcane_intellect=True,
                    consumables_telemetry=True,
                    has_water=sim['has_water'],
                    has_food=sim['has_food'],
                    casting=casting,
                    drinking=sim['drinking'],
                    known_spells=[116, 122, 133, 168, 1459, 1953, 2136, 12472, SPELL_EVOCATION],
                )

        rt = _ColdStartRT()
        rec = ensure_mage_ready(
            rt,
            rt.read(),
            min_hp_pct=80,
            min_mana=260,
            target_mana_pct=80,
            evocation_tracker=evo_tracker,
            timeout=120.0,
            lease_type=InstantLease,
        )
        self.assertTrue(rec['ready'])
        self.assertTrue(rec['conjured_water'])
        self.assertEqual(premature_conjure_mp, [])
        self.assertEqual(evo_tracker.successes, 1)
        # Evocation MUST fire FIRST before any water conjure attempt, and channel past the 1220 floor!
        self.assertGreaterEqual(len(tapped), 3)
        self.assertEqual(tapped[0][0], VK_F1)
        f4_mps = [mp for vk, mp in tapped if vk == VK_F4]
        self.assertGreaterEqual(len(f4_mps), 4)
        self.assertTrue(all(mp >= 430 for mp in f4_mps), f4_mps)
        self.assertTrue(rec['after']['has_water'])
        self.assertIn(VK_9, [vk for vk, _ in tapped])
        self.assertGreaterEqual(rt.observed_max_power, 1500)
        self.assertGreaterEqual(rec['after']['power'], int(rt.observed_max_power * 0.80))

    def test_cold_start_low_mana_evocation_on_cd_waits_for_430mp_without_locking_water_unavailable(self):
        from wowclient.constants import SPELL_EVOCATION, VK_9, VK_F1, VK_F4
        from wowclient.rotation import EvocationTracker
        from wowclient.targeting import rest_until_ready

        now = [100.0]
        seq = [1]
        sim = dict(
            power=350.0,
            true_max_power=1800.0,
            has_water=False,
            drinking=False,
            conjure_ticks=0,
        )
        tapped = []
        evo_tracker = EvocationTracker(cooldown_s=240.0)
        evo_tracker.record_success(90.0)  # On cooldown!

        class _ColdCdRT:
            running = True
            observed_max_power = 350

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                rate = 95.0 if sim['drinking'] else 10.0  # Passive spirit regen when not drinking
                sim['power'] = min(sim['true_max_power'], sim['power'] + dt * rate)
                if int(sim['power']) > self.observed_max_power:
                    self.observed_max_power = int(sim['power'])

            def phase(self, _p):
                pass

            def tap_key(self, vk):
                tapped.append((vk, int(sim['power'])))
                if vk == VK_F4:
                    sim['drinking'] = False
                    if sim['power'] >= 420:
                        sim['power'] = max(0.0, sim['power'] - 420.0)
                        sim['has_water'] = True
                        sim['conjure_ticks'] = 1
                elif vk == VK_9 and sim['has_water']:
                    sim['drinking'] = True

            def read(self):
                seq[0] += 1
                casting = sim['conjure_ticks'] > 0
                if casting:
                    sim['conjure_ticks'] -= 1
                return make_state(
                    seq=seq[0],
                    level=22,
                    health=912,
                    max_health=967,
                    power=int(sim['power']),
                    max_power=0,
                    consumables_telemetry=True,
                    has_water=sim['has_water'],
                    has_food=True,
                    casting=casting,
                    drinking=sim['drinking'],
                    known_spells=[116, 122, 133, 168, 1459, 1953, 2136, 12472, SPELL_EVOCATION],
                )

        rt = _ColdCdRT()
        after = rest_until_ready(
            rt,
            min_hp_pct=80,
            min_mana=260,
            target_mana_pct=80,
            evocation_tracker=evo_tracker,
            timeout=95.0,
        )
        self.assertNotIn(VK_F1, [vk for vk, _ in tapped])
        f4_mps = [mp for vk, mp in tapped if vk == VK_F4]
        self.assertGreaterEqual(len(f4_mps), 1)
        # Never prematurely tapped Conjure Water R3 below 430 MP!
        self.assertTrue(all(mp >= 430 for mp in f4_mps), f4_mps)
        self.assertTrue(after['has_water'])
        self.assertIn(VK_9, [vk for vk, _ in tapped])
        self.assertGreaterEqual(after['power'], int(1220 * 0.80))


class CombatSafetyAndTwoMobKiteTests(unittest.TestCase):
    def test_pull_thresholds_mp_under_70_must_rest_and_hp_under_85_mp_ge_70_hp_only(self):
        from wowclient.constants import SPELL_EVOCATION, VK_0, VK_9, VK_F1, VK_F4
        from wowclient.targeting import TargetPolicy, player_ready_to_pull, rest_until_ready

        pol = TargetPolicy(min_level=19, max_level=23, max_health=620)
        self.assertEqual(pol.min_player_hp_pct, 85)
        self.assertEqual(pol.min_player_mana_pct, 70)

        # 1) MP < 70% (65% = 1300/2000) with 95% HP: NOT ready to pull -> MUST drink water to >= 80%.
        st_low_mp = make_state(level=22, health=950, max_health=1000, power=1300, max_power=2000)
        self.assertFalse(player_ready_to_pull(st_low_mp, pol, max_power=2000))

        now = [0.0]
        tapped = []
        sim = {'hp': 950, 'mp': 1300, 'drinking': False, 'eating': False}

        class _LowMpRestRT:
            running = True
            observed_max_power = 2000

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if sim['drinking']:
                    sim['mp'] = min(2000, sim['mp'] + 160)
                if sim['eating']:
                    sim['hp'] = min(1000, sim['hp'] + 60)

            def phase(self, _name):
                pass

            def tap_key(self, vk):
                tapped.append(vk)
                if vk == VK_9:
                    sim['drinking'] = True
                elif vk == VK_0:
                    sim['eating'] = True

            def read(self):
                return make_state(
                    level=22,
                    health=sim['hp'],
                    max_health=1000,
                    power=sim['mp'],
                    max_power=2000,
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=True,
                    drinking=sim['drinking'],
                    eating=sim['eating'],
                )

        after_mp = rest_until_ready(_LowMpRestRT(), min_mana_pct=70, mp_trigger_pct=70)
        self.assertIn(VK_9, tapped)
        self.assertGreaterEqual(after_mp['power'], 1600)

        # 2) MP >= 70% (75% = 1500/2000) and HP < 85% (80% = 800/1000): NOT ready to pull,
        #    rest recovers HP, drinks opportunistically, and does not invoke Evocation!
        st_hp_only = make_state(level=22, health=800, max_health=1000, power=1500, max_power=2000)
        self.assertFalse(player_ready_to_pull(st_hp_only, pol, max_power=2000))

        now2 = [0.0]
        tapped2 = []
        sim2 = {'hp': 800, 'mp': 1500, 'eating': False}

        class _HpOnlyRestRT:
            running = True
            observed_max_power = 2000

            def clock(self):
                return now2[0]

            def sleep(self, dt):
                now2[0] += dt
                if sim2['eating']:
                    sim2['hp'] = min(1000, sim2['hp'] + 45)

            def phase(self, _name):
                pass

            def tap_key(self, vk):
                tapped2.append(vk)
                if vk == VK_0:
                    sim2['eating'] = True

            def read(self):
                return make_state(
                    level=22,
                    health=sim2['hp'],
                    max_health=1000,
                    power=sim2['mp'],
                    max_power=2000,
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=True,
                    drinking=False,
                    eating=sim2['eating'],
                    known_spells=[116, 122, 133, 168, 1459, 1953, 2136, SPELL_EVOCATION],
                )

        after_hp = rest_until_ready(_HpOnlyRestRT())
        self.assertIn(VK_0, tapped2)
        self.assertIn(VK_9, tapped2)
        self.assertNotIn(VK_F1, tapped2)
        self.assertNotIn(VK_F4, tapped2)
        self.assertGreaterEqual(after_hp['health'], 870)
        self.assertEqual(after_hp['power'], 1500)

        # 3) HP >= 85% and MP >= 70%: ready to pull!
        st_ready = make_state(level=22, health=860, max_health=1000, power=1400, max_power=2000)
        self.assertTrue(player_ready_to_pull(st_ready, pol, max_power=2000))

    def test_two_mob_add_nova_turn_cleared_trail_run_blink_turn_back_kill_primary(self):
        from unittest.mock import patch
        from wowclient.combat import NovaTracker, engage_single_target
        from wowclient.constants import (
            DUSKWOOD_XY_RATIO,
            HASH_ZONE_DUSKWOOD,
            SPELL_BLINK,
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            SPELL_FROST_NOVA,
            VK_2,
            VK_7,
            VK_8,
            VK_W,
        )
        from wowclient.navigation import ClearedTrail, duskwood_north_escape_bounds, forward_vector
        from wowclient.rotation import BlinkTracker

        bar = ActionBarConfig(prefer_frostbolt=True, fire_blast_execute_hp_abs=155)
        blink_vk = bar.blink_key
        fb_vk = bar.frostbolt_key
        fblast_vk = bar.fire_blast_key
        nova_vk = bar.frost_nova_key

        # Populate cleared_trail running East: (0.260, 0.274) -> (0.280, 0.274) -> (0.300, 0.274)
        # Player is now at (0.300, 0.274) facing East (1.5*pi) fighting primary 0xMOB1 when 0xMOB2 ADDs!
        trail = ClearedTrail()
        for px in (0.260, 0.272, 0.284, 0.296):
            trail.record(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=px, pos_y=0.274), force=True)

        now = [10.0]
        seq = [1]
        ev_serial = [10]
        events = []
        action_order = []
        sim = dict(
            pos_x=0.300,
            pos_y=0.274,
            facing=1.5 * math.pi,  # Facing East toward mobs
            health=820,
            max_health=967,
            power=1400,
            combat=True,
            target_guid='0xMOB1',
            target_health=240,
            target_max_health=500,
            target_dead=False,
            xp=13000,
            casting=False,
            w_held=False,
            add_active=True,
            kited=False,
            speed=0.0,
        )

        def send(vk, down):
            if vk == VK_W:
                sim['w_held'] = bool(down)
                sim['speed'] = 7.0 if down else 0.0
                if down:
                    action_order.append(('run_w', round(sim['facing'], 2)))
                    vx, vy = forward_vector(sim['facing'], DUSKWOOD_XY_RATIO)
                    sim['pos_x'] += vx * 0.005
                    sim['pos_y'] += vy * 0.005
                return
            if not down:
                return
            if vk == nova_vk:
                action_order.append(('frost_nova', round(sim['facing'], 2)))
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=int(now[0] * 1000), reason=0))
            elif vk == blink_vk:
                action_order.append(('blink', round(sim['facing'], 2)))
                vx, vy = forward_vector(sim['facing'], DUSKWOOD_XY_RATIO)
                sim['pos_x'] += vx * 0.015  # 20yd Blink along cleared trail!
                sim['pos_y'] += vy * 0.015
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_BLINK, at=int(now[0] * 1000), reason=0))
                sim['kited'] = True
            elif vk == fblast_vk:
                action_order.append(('fire_blast', round(sim['facing'], 2)))
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, at=int(now[0] * 1000), reason=0))
                sim['target_health'] = max(0, sim['target_health'] - 130)
                if sim['target_health'] == 0:
                    sim['target_dead'] = True
                    sim['xp'] += 140
            elif vk == fb_vk:
                action_order.append(('frostbolt', round(sim['facing'], 2)))
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                sim['target_health'] = max(0, sim['target_health'] - 130)
                if sim['target_health'] == 0:
                    sim['target_dead'] = True
                    sim['xp'] += 140

        def read():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                xp=sim['xp'],
                xp_max=24000,
                health=sim['health'],
                max_health=sim['max_health'],
                power=sim['power'],
                combat=sim['combat'],
                speed=sim['speed'],
                casting=sim['casting'],
                pos_x=sim['pos_x'],
                pos_y=sim['pos_y'],
                facing=sim['facing'],
                target_guid=sim['target_guid'],
                target_exists=True,
                target_attackable=not sim['target_dead'],
                target_dead=sim['target_dead'],
                target_class=1,
                target_level=20,
                target_health=sim['target_health'],
                target_max_health=sim['target_max_health'],
                spell_range=1,
                attacker_guid='0xMOB2' if sim['add_active'] else '0xMOB1',
                attacker_at=int(now[0] * 1000),
                attacker_serial=50,
                event_serial=ev_serial[0],
                event_kind=events[-1]['kind'] if events else 0,
                event_spell=events[-1]['spell'] if events else 0,
                events=events[-4:],
                known_spells=[116, 122, 133, 168, 1459, 1953, 2136, 12051, 12472],
            )

        def fake_turn(goal, st_in, **_kw):
            action_order.append(('turn', round(goal % math.tau, 2)))
            sim['facing'] = goal % math.tau
            return dict(st_in, facing=sim['facing']), [dict(key=37, duration=0.05)]

        bar = ActionBarConfig(prefer_frostbolt=True, fire_blast_execute_hp_abs=155)
        with patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            res = engage_single_target(
                read(),
                '0xMOB1',
                read=read,
                send=send,
                running=lambda: True,
                multiple=lambda _s, _g: sim['add_active'],
                attacker_count=lambda _s, _g: 2 if sim['add_active'] else 1,
                action_bar=bar,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.5),
                cleared_trail=trail,
                in_bounds=duskwood_north_escape_bounds,
                enable_two_mob_kite=True,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )

        self.assertEqual(res.outcome, 'two_mob_primary_killed')
        self.assertEqual(res.xp_gain, 140)
        self.assertEqual(res.skill_stats['two_mob_kite_attempts'], 1)
        self.assertEqual(res.skill_stats['two_mob_kite_succeeded'], 1)
        self.assertEqual(res.skill_stats['two_mob_primary_kills'], 1)
        self.assertEqual(res.skill_stats['kite_blink_succeeded'], 1)

        # Verify strict tactical order: Frost Nova -> Turn West (cleared trail) -> Run W -> Blink -> Turn East -> Kill!
        names = [a[0] for a in action_order]
        self.assertEqual(names[:6], ['frost_nova', 'turn', 'run_w', 'blink', 'run_w', 'turn'], action_order)
        # First turn faces West (~pi/2 = 1.57) along cleared_trail; second turn faces back East (~4.71)!
        self.assertAlmostEqual(action_order[1][1], round(math.pi / 2, 2), delta=0.15)
        self.assertAlmostEqual(action_order[2][1], round(math.pi / 2, 2), delta=0.15)
        self.assertAlmostEqual(action_order[3][1], round(math.pi / 2, 2), delta=0.15)
        self.assertAlmostEqual(action_order[5][1], round(1.5 * math.pi, 2), delta=0.15)
        # Player moved West along cleared_trail (0.300 - (0.005 + 0.015) * 0.6667 = 0.2867)!
        self.assertLess(sim['pos_x'], 0.288)

    def test_two_mob_after_primary_hp_over_60_kites_second_and_hp_le_60_retreats(self):
        from unittest.mock import patch
        from wowclient.combat import FightResult, NovaTracker, engage_single_target
        from wowclient.constants import (
            HASH_ZONE_DUSKWOOD,
            SPELL_FROSTBOLT,
            SPELL_FROST_NOVA,
            VK_2,
            VK_7,
            VK_W,
        )
        from wowclient.navigation import ClearedTrail, duskwood_north_escape_bounds, forward_vector
        from wowclient.patrol import DUSKWOOD_NORTH_BOX, DUSKWOOD_NORTH_EXCLUSIONS, DUSKWOOD_NORTH_POLYGON, PatrolConfig, run_patrol
        from wowclient.rotation import BlinkTracker
        from wowclient.targeting import TargetPolicy

        # Part A: Verify `kite_mode=True` on Mob #2 uses Frost Nova + retreat-distance discipline
        # when Mob #2 lands a melee hit instead of face-tanking!
        trail = ClearedTrail()
        trail.record(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.250, pos_y=0.274), force=True)
        now = [20.0]
        seq = [1]
        ev_serial = [20]
        events = []
        k_sim = dict(
            pos_x=0.280,
            pos_y=0.274,
            facing=1.5 * math.pi,
            health=720,  # Starts at 72% HP (> 60%), drops on first tick to trigger melee hit!
            max_health=1000,
            power=1100,
            target_health=220,
            target_dead=False,
            combat=True,
            xp=13140,
            reads=0,
        )

        k_bar = ActionBarConfig(prefer_frostbolt=True)

        def k_send(vk, down):
            if not down:
                return
            if vk == k_bar.frost_nova_key:
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FROST_NOVA, at=int(now[0] * 1000), reason=0))
            elif vk == k_bar.frostbolt_key:
                ev_serial[0] += 1
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                k_sim['target_health'] = max(0, k_sim['target_health'] - 220)
                if k_sim['target_health'] == 0:
                    k_sim['target_dead'] = True
                    k_sim['combat'] = False
                    k_sim['xp'] += 140
            elif vk == VK_W:
                vx, vy = forward_vector(k_sim['facing'], 0.6667)
                k_sim['pos_x'] += vx * 0.008
                k_sim['pos_y'] += vy * 0.008

        def k_read():
            seq[0] += 1
            k_sim['reads'] += 1
            now[0] += 0.05
            # Simulate melee hit from Mob #2 right after fight starts.
            if k_sim['reads'] == 2:
                k_sim['health'] = 670
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                xp=k_sim['xp'],
                xp_max=24000,
                health=k_sim['health'],
                max_health=k_sim['max_health'],
                power=k_sim['power'],
                combat=k_sim['combat'],
                pos_x=k_sim['pos_x'],
                pos_y=k_sim['pos_y'],
                facing=k_sim['facing'],
                target_guid='0xMOB2',
                target_exists=True,
                target_attackable=not k_sim['target_dead'],
                target_dead=k_sim['target_dead'],
                target_class=1,
                target_level=20,
                target_health=k_sim['target_health'],
                target_max_health=480,
                spell_range=1,
                attacker_guid='0xMOB2',
                attacker_at=int(now[0] * 1000),
                attacker_serial=60,
                target_attacking_player=True,
                event_serial=ev_serial[0],
                event_kind=events[-1]['kind'] if events else 0,
                event_spell=events[-1]['spell'] if events else 0,
                events=events[-4:],
                known_spells=[116, 122, 133, 168, 1459, 1953, 2136],
            )

        with patch('wowclient.combat.turn_and_confirm', side_effect=lambda g, s, **_kw: (dict(s, facing=g % math.tau), [])):
            res2 = engage_single_target(
                k_read(),
                '0xMOB2',
                read=k_read,
                send=k_send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                action_bar=ActionBarConfig(prefer_frostbolt=True),
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.5),
                cleared_trail=trail,
                in_bounds=duskwood_north_escape_bounds,
                kite_mode=True,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )
        self.assertEqual(res2.skill_stats['second_mob_kites'], 1)
        self.assertEqual(res2.skill_stats['frost_nova_succeeded'], 1)
        self.assertEqual(res2.xp_gain, 140)

        from wowclient.config import CombatKiteConfig
        k_sim.update(pos_x=0.280, pos_y=0.274, facing=1.5 * math.pi,
                     health=720, target_health=220, target_dead=False, combat=True, xp=13140, reads=0)
        events.clear()
        sent = []
        def dense_send(vk, down):
            if down:
                sent.append(vk)
            k_send(vk, down)
        with patch('wowclient.combat.turn_and_confirm', side_effect=lambda g, s, **_kw: (dict(s, facing=g % math.tau), [])):
            dense = engage_single_target(
                k_read(), '0xMOB2', read=k_read, send=dense_send,
                running=lambda: True, multiple=lambda *_: False,
                action_bar=k_bar, nova_tracker=NovaTracker(25.0), blink_tracker=BlinkTracker(15.5),
                cleared_trail=trail, in_bounds=duskwood_north_escape_bounds,
                kite_mode=True, combat_config=CombatKiteConfig(dense_mob_mode=True),
                clock=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0] + dt), lease_type=InstantLease,
            )
        self.assertEqual(dense.xp_gain, 140)
        self.assertEqual(dense.skill_stats['second_mob_kites'], 0)
        self.assertNotIn(VK_W, sent)
        self.assertNotIn(k_bar.frost_nova_key, sent)
        self.assertNotIn(k_bar.blink_key, sent)

        # Part B: Verify `run_patrol` post-primary routing with configurable policy:
        #   - HP >= 60% & MP >= 100 -> kite_mode=True, force_retreat=False
        #   - HP >= 40% with Nova/Blink ready -> kite_mode=True, force_retreat=False
        #   - HP < 60% with NO kite tools (and Mob #2 not in execute) OR OOM -> force_retreat=True
        from wowclient.config import BotPolicyConfig, CombatKiteConfig
        no_kite_policy = BotPolicyConfig(
            combat=CombatKiteConfig(
                second_mob_engage_min_hp_pct=60,
                kite_nova_enabled=False,
                kite_blink_enabled=False,
            )
        )
        for label, hp_after, mp_after, pol_cfg, expect_force_retreat, expect_kite_mode in (
            ('hp_72pct_ok_mp', 720, 900, BotPolicyConfig(), False, True),
            ('hp_exact_60pct_engages', 600, 900, no_kite_policy, False, True),
            ('hp_45pct_with_kite_tools_engages', 450, 900, BotPolicyConfig(), False, True),
            ('hp_45pct_without_kite_tools_retreats', 450, 900, no_kite_policy, True, False),
            ('hp_80pct_oom_retreats', 800, 50, BotPolicyConfig(), True, False),
        ):
            p_now = [0.0]
            p_seq = [1]
            ambush_calls = []

            class _PostPrimaryRT:
                running = True
                observed_max_power = 1800
                report = {}

                def __init__(self):
                    self.attackers = {'0xMOB1': 0.0, '0xMOB2': 0.0}
                    self.latest = None

                def clock(self):
                    return p_now[0]

                def sleep(self, dt):
                    p_now[0] += dt

                def phase(self, _name):
                    pass

                def persist(self, force=False):
                    pass

                def clear_attackers(self):
                    self.attackers.clear()

                def remove_attacker(self, g):
                    self.attackers.pop(g, None)

                def attacker_count(self, _st=None, _pg=None):
                    return len(self.attackers)

                def multiple_attackers(self, _st, g):
                    return any(k != g for k in self.attackers)

                def send_key(self, _vk, _down):
                    pass

                def wait_ready(self, **_kw):
                    return self.read()

                def read(self):
                    p_seq[0] += 1
                    p_now[0] += 0.1
                    st = make_state(
                        seq=p_seq[0],
                        game_ms=int(p_now[0] * 1000),
                        map_id=0,
                        zone_hash=HASH_ZONE_DUSKWOOD,
                        level=22,
                        health=950,
                        max_health=1000,
                        power=1600,
                        max_power=1800,
                        combat=False,
                        pos_x=0.286,
                        pos_y=0.274,
                        frost_armor=True,
                        arcane_intellect=True,
                        has_water=True,
                        has_food=True,
                        consumables_telemetry=True,
                        target_guid='0xMOB1',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=20,
                        target_health=500,
                        target_max_health=500,
                        spell_range=1,
                    )
                    self.latest = st
                    return st

            rt = _PostPrimaryRT()
            after_primary_st = make_state(
                seq=50,
                game_ms=5000,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                xp=13140,
                health=hp_after,
                max_health=1000,
                power=mp_after,
                max_power=1800,
                combat=True,
                pos_x=0.270,
                pos_y=0.274,
                attacker_guid='0xMOB2',
            )

            def fake_engage(st, guid, **_kw):
                rt.attackers = {'0xMOB1': p_now[0], '0xMOB2': p_now[0]}
                return FightResult('two_mob_primary_killed', guid, 140, st, after_primary_st)

            def fake_ambush(st, source, **kw):
                ambush_calls.append(dict(source=source, force_retreat=kw.get('force_retreat'), kite_mode=kw.get('kite_mode')))
                rt.running = False
                return dict(state=dict(st, combat=False), actions=['retreat' if kw.get('force_retreat') else 'fight'], decision='mocked')

            cfg = PatrolConfig(
                waypoints=((0.286, 0.274), (0.332, 0.280)),
                bounds_box=DUSKWOOD_NORTH_BOX,
                bounds_polygon=DUSKWOOD_NORTH_POLYGON,
                bounds_exclusions=DUSKWOOD_NORTH_EXCLUSIONS,
                zone_hash=HASH_ZONE_DUSKWOOD,
                allowed_subzones=None,
                time_budget_s=10.0,
                enable_loot=False,
                target_policy=TargetPolicy(min_level=19, max_level=23, max_health=620, min_player_hp_pct=85, min_player_mana_pct=70),
                policy_config=pol_cfg,
            )
            with patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                 patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush):
                run_patrol(rt, cfg, escape_bounds_fn=duskwood_north_escape_bounds, lease_type=InstantLease)

            self.assertEqual(len(ambush_calls), 1, label)
            self.assertEqual(ambush_calls[0]['force_retreat'], expect_force_retreat, label)
            self.assertEqual(ambush_calls[0]['kite_mode'], expect_kite_mode, label)

    def test_three_plus_mob_add_retreats_immediately_without_hard_fighting(self):
        from unittest.mock import patch
        from wowclient.combat import NovaTracker, engage_single_target, handle_ambush
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.navigation import ClearedTrail, duskwood_north_escape_bounds
        from wowclient.rotation import BlinkTracker

        now = [0.0]
        seq = [1]
        sent_keys = []
        trail = ClearedTrail()
        trail.record(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.250, pos_y=0.274), force=True)

        def read():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                health=920,
                max_health=967,
                power=1500,
                combat=True,
                pos_x=0.286,
                pos_y=0.274,
                facing=1.5 * math.pi,
                target_guid='0xMOB1',
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=20,
                target_health=120,  # Even if primary is low HP, 3+ mobs must NOT hard-fight!
                target_max_health=500,
                spell_range=1,
                known_spells=[116, 122, 133, 168, 1459, 1953, 2136],
            )

        res = engage_single_target(
            read(),
            '0xMOB1',
            read=read,
            send=lambda vk, down: sent_keys.append((vk, down)),
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 3,  # 3+ mobs!
            nova_tracker=NovaTracker(25.0),
            blink_tracker=BlinkTracker(15.5),
            cleared_trail=trail,
            in_bounds=duskwood_north_escape_bounds,
            enable_two_mob_kite=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.outcome, 'multiple_attackers_3plus')
        self.assertEqual(res.skill_stats['two_mob_kite_attempts'], 0)
        self.assertEqual(res.skill_stats['multi_harvest_attempts'], 0)
        self.assertEqual(sent_keys, [])

        # Confirm handle_ambush(force_retreat=True) goes straight to retreat_with_nova without fighting.
        ambush = AmbushResponse(clock=lambda: now[0])
        ret_called = []

        def fake_retreat(st, **kw):
            ret_called.append(kw.get('cleared_trail'))
            return dict(after=dict(st, combat=False), retreat_mode='cleared_trail_backtrack', combat_exit_passed=True)

        with patch('wowclient.combat.retreat_with_nova', side_effect=fake_retreat):
            out = handle_ambush(
                read(),
                'patrol_3plus_add_retreat',
                ambush_state=ambush,
                read=read,
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                cleared_trail=trail,
                force_retreat=True,
                clock=lambda: now[0],
                sleep=lambda _dt: None,
                lease_type=InstantLease,
            )
        self.assertEqual(out['actions'], ['retreat'])
        self.assertEqual(out['decision'], 'forced_safe_retreat')
        self.assertEqual(len(ret_called), 1)
        self.assertIs(ret_called[0], trail)

    def test_retreat_direction_cleared_trail_vs_perpendicular_river_and_no_forward_blink(self):
        from unittest.mock import patch
        from client_forward_escape import angle_error
        from wowclient.combat import NovaTracker, retreat_with_nova
        from wowclient.constants import (
            DUSKWOOD_XY_RATIO,
            HASH_ZONE_DUSKWOOD,
            HASH_ZONE_ELWYNN_FOREST,
            HASH_ZONE_WESTFALL,
            VK_W,
        )
        blink_vk = ActionBarConfig().blink_key
        from wowclient.navigation import (
            ClearedTrail,
            _duskwood_east_bank_return_heading,
            choose_safe_retreat_decision,
            duskwood_north_escape_bounds,
            forward_vector,
            needs_duskwood_east_bank_return,
        )
        from wowclient.rotation import BlinkTracker

        # 1) Inland with cleared_trail behind player (facing East 1.5*pi toward mob):
        #    MUST choose Option A (`cleared_trail_backtrack`), turning 180 deg West away from mob!
        trail = ClearedTrail()
        for px in (0.260, 0.280, 0.300, 0.320):
            trail.record(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=px, pos_y=0.278), force=True)
        st_inland = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.332, pos_y=0.280, facing=1.5 * math.pi, combat=True)
        dec_trail = choose_safe_retreat_decision(
            st_inland,
            cleared_trail=trail,
            in_bounds=duskwood_north_escape_bounds,
            avoid_forward_facing=True,
        )
        self.assertEqual(dec_trail['mode'], 'cleared_trail_backtrack')
        vx_t, _vy_t = forward_vector(dec_trail['heading'], DUSKWOOD_XY_RATIO)
        self.assertLess(vx_t, -0.60)  # Backtracks West along cleared trail, NOT East into mobs!
        self.assertGreater(abs(angle_error(dec_trail['heading'], 1.5 * math.pi)), 2.5)

        # 2) Near North Nazferiti River bank (0.372, 0.208) facing East along shore:
        #    MUST choose Option B (`river_perpendicular_jump`, `north_nazferiti_river`) -> jump North!
        st_north_bank = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.372, pos_y=0.208, facing=1.5 * math.pi, combat=True)
        dec_north = choose_safe_retreat_decision(
            st_north_bank,
            cleared_trail=ClearedTrail(),
            in_bounds=duskwood_north_escape_bounds,
            avoid_forward_facing=True,
        )
        self.assertEqual(dec_north['mode'], 'river_perpendicular_jump')
        self.assertEqual(dec_north['river_bank'], 'north_nazferiti_river')
        _vx_n, vy_n = forward_vector(dec_north['heading'], DUSKWOOD_XY_RATIO)
        self.assertLess(vy_n, -0.75)

        # 3) Near West River bank (0.112, 0.305) facing South along shore:
        #    MUST choose Option B (`river_perpendicular_jump`, `west_river`) -> jump due West (NOT parallel south)!
        st_west_bank = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.112, pos_y=0.305, facing=math.pi, combat=True)
        dec_west = choose_safe_retreat_decision(
            st_west_bank,
            cleared_trail=ClearedTrail(),
            in_bounds=duskwood_north_escape_bounds,
            avoid_forward_facing=True,
        )
        self.assertEqual(dec_west['mode'], 'river_perpendicular_jump')
        self.assertEqual(dec_west['river_bank'], 'west_river')
        self.assertAlmostEqual(angle_error(dec_west['heading'], math.pi / 2), 0.0, delta=0.05)

        # 4) Redline guard: a trail point inside Raven Hill / Black Widows is NEVER selected!
        bad_trail = ClearedTrail()
        bad_trail.points.append((0.350, 0.330, HASH_ZONE_DUSKWOOD, 0, True))  # Black Widow Hatchlings
        bad_trail.points.append((0.175, 0.360, HASH_ZONE_DUSKWOOD, 0, True))  # Mor'Ladim / Raven Hill
        self.assertIsNone(bad_trail.backtrack_candidate(st_inland, in_bounds=duskwood_north_escape_bounds))

        # 5) Turn-before-Blink & Turn-before-Run invariant: if `turn_and_confirm` fails,
        #    `retreat_with_nova` MUST abort without pressing W or Blink!
        sent_fail = []
        now_f = [0.0]
        seq_f = [1]

        def read_f():
            seq_f[0] += 1
            now_f[0] += 0.05
            return make_state(
                seq=seq_f[0],
                game_ms=int(now_f[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                health=600,
                max_health=967,
                power=1200,
                combat=True,
                pos_x=0.332,
                pos_y=0.280,
                facing=1.5 * math.pi,
                known_spells=[116, 122, 133, 168, 1953],
            )

        with patch('wowclient.combat.turn_and_confirm', return_value=(None, [])):
            rec_fail = retreat_with_nova(
                read_f(),
                read=read_f,
                send=lambda vk, down: sent_fail.append((vk, down)),
                running=lambda: True,
                nova_tracker=NovaTracker(25.0),
                blink_tracker=BlinkTracker(15.5),
                cleared_trail=trail,
                in_bounds=duskwood_north_escape_bounds,
                clock=lambda: now_f[0],
                sleep=lambda dt: now_f.__setitem__(0, now_f[0] + dt),
                lease_type=InstantLease,
            )
        self.assertEqual(rec_fail.get('reason'), 'turn_unconfirmed')
        self.assertEqual(rec_fail.get('retreat_mode'), 'cleared_trail_backtrack')
        self.assertNotIn(VK_W, [vk for vk, _ in sent_fail])
        self.assertNotIn(blink_vk, [vk for vk, _ in sent_fail])

        # 6) Bidirectional river return: North Nazferiti River / Elwynn swims due South (pi),
        #    West River / Westfall swims East (1.5*pi).
        st_in_north_river = make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.360, pos_y=0.165, swimming=True)
        self.assertTrue(needs_duskwood_east_bank_return(st_in_north_river))
        self.assertAlmostEqual(_duskwood_east_bank_return_heading(st_in_north_river), math.pi, places=4)
        st_elwynn = make_state(map_id=0, zone_hash=HASH_ZONE_ELWYNN_FOREST, pos_x=0.360, pos_y=0.920)
        self.assertTrue(needs_duskwood_east_bank_return(st_elwynn))
        self.assertAlmostEqual(_duskwood_east_bank_return_heading(st_elwynn), math.pi, places=4)
        st_westfall = make_state(map_id=0, zone_hash=HASH_ZONE_WESTFALL, pos_x=0.665, pos_y=0.350)
        self.assertAlmostEqual(_duskwood_east_bank_return_heading(st_westfall), 1.5 * math.pi, places=4)


class PolicyConfigAndSecondMobExecuteTests(unittest.TestCase):
    """Tests for JSON-serializable BotPolicyConfig, rest_sync_mode, and second-mob kite/execute commit."""

    def test_policy_config_json_serialization_and_cli_overrides(self):
        import tempfile
        from pathlib import Path
        from wowclient.cli import _build_patrol_spec, _resolve_policy_config_from_args, build_parser
        from wowclient.config import BotPolicyConfig, CombatKiteConfig, RestPolicyConfig, RetreatPolicyConfig

        cfg_orig = BotPolicyConfig(
            rest=RestPolicyConfig(
                min_hp_pct=82,
                min_mana=300,
                min_mana_pct=65,
                target_hp_pct=90,
                target_mana_pct=85,
                rest_sync_mode='sync_both',
                any_floor_pct=80,
            ),
            combat=CombatKiteConfig(
                max_adds_to_fight=2,
                second_mob_engage_min_hp_pct=40,
                second_mob_engage_min_mana=120,
                second_mob_execute_target_hp_pct=38,
                second_mob_execute_player_min_hp_pct=28,
                kite_nova_enabled=True,
                kite_blink_enabled=False,
            ),
            retreat=RetreatPolicyConfig(
                retreat_low_hp_pct=32,
                avoid_forward_facing=True,
                prefer_cleared_trail=True,
            ),
        )
        as_dict = cfg_orig.to_dict()
        reloaded = BotPolicyConfig.from_dict(as_dict)
        self.assertEqual(reloaded.to_dict(), as_dict)

        with self.assertRaises(ValueError):
            RestPolicyConfig(rest_sync_mode='invalid_mode')

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'policy.json'
            cfg_orig.save_to_file(p)
            from_file = BotPolicyConfig.load_from_file(p)
            self.assertEqual(from_file.to_dict(), as_dict)

            parser = build_parser()
            # 1) --policy-config alone must NOT be clobbered by argparse defaults (85/260/70).
            args_file_only = parser.parse_args(['patrol', '--profile', 'duskwood-north', '--policy-config', str(p)])
            resolved_file = _resolve_policy_config_from_args(args_file_only)
            self.assertEqual(resolved_file.rest.min_hp_pct, 82)
            self.assertEqual(resolved_file.rest.min_mana, 300)
            self.assertEqual(resolved_file.rest.min_mana_pct, 65)
            self.assertEqual(resolved_file.rest.rest_sync_mode, 'sync_both')
            self.assertEqual(resolved_file.combat.second_mob_engage_min_hp_pct, 40)
            self.assertFalse(resolved_file.combat.kite_blink_enabled)
            self.assertEqual(resolved_file.retreat.retreat_low_hp_pct, 32)

            # 2) Explicit CLI flags cleanly override values loaded from --policy-config.
            args_override = parser.parse_args([
                'patrol', '--profile', 'duskwood-north', '--policy-config', str(p),
                '--min-hp-pct', '88', '--rest-sync-mode', 'any_floor', '--any-floor-pct', '86',
                '--second-mob-min-hp-pct', '50', '--retreat-low-hp-pct', '25', '--no-kite-nova',
            ])
            resolved_ov = _resolve_policy_config_from_args(args_override)
            self.assertEqual(resolved_ov.rest.min_hp_pct, 88)
            self.assertEqual(resolved_ov.rest.min_mana_pct, 65)  # preserved from file
            self.assertEqual(resolved_ov.rest.rest_sync_mode, 'any_floor')
            self.assertEqual(resolved_ov.rest.any_floor_pct, 86)
            self.assertEqual(resolved_ov.combat.second_mob_engage_min_hp_pct, 50)
            self.assertFalse(resolved_ov.combat.kite_nova_enabled)
            self.assertEqual(resolved_ov.retreat.retreat_low_hp_pct, 25)

            pat_cfg, _, _, _ = _build_patrol_spec('duskwood-north', policy_config=resolved_ov)
            self.assertEqual(pat_cfg.target_policy.min_player_hp_pct, 88)
            self.assertEqual(pat_cfg.target_policy.rest_sync_mode, 'any_floor')
            self.assertEqual(pat_cfg.policy_config.combat.second_mob_engage_min_hp_pct, 50)

    def test_rest_sync_modes_decoupled_sync_both_and_any_floor(self):
        from wowclient.config import RestPolicyConfig
        from wowclient.constants import ActionBarConfig
        from wowclient.targeting import TargetPolicy, player_ready_to_pull, rest_until_ready

        bar = ActionBarConfig()

        def _make_rest_rt(init_hp, init_mp, *, max_hp=1000, max_mp=2000):
            now = [0.0]
            hp = [init_hp]
            mp = [init_mp]
            taps = []
            eating = [False]
            drinking = [False]

            class _RT:
                running = True
                observed_max_power = max_mp

                def clock(self):
                    return now[0]

                def sleep(self, dt):
                    now[0] += dt
                    if eating[0]:
                        hp[0] = min(max_hp, hp[0] + 60)
                    if drinking[0]:
                        mp[0] = min(max_mp, mp[0] + 100)

                def phase(self, _name):
                    pass

                def tap_key(self, vk):
                    taps.append(vk)
                    if vk == bar.food_key:
                        eating[0] = True
                    if vk == bar.water_key:
                        drinking[0] = True

                def read(self):
                    return make_state(
                        level=22,
                        health=hp[0],
                        max_health=max_hp,
                        power=mp[0],
                        max_power=max_mp,
                        consumables_telemetry=True,
                        has_water=True,
                        has_food=True,
                        eating=eating[0],
                        drinking=drinking[0],
                    )

            return _RT(), taps

        # 1) decoupled: HP=70% (<85%), MP=75% (>=70%) -> eats to target_hp_pct (87%), with free drinking.
        rt_dec, taps_dec = _make_rest_rt(700, 1500)
        rc_dec = RestPolicyConfig(min_hp_pct=85, min_mana_pct=70, target_hp_pct=87, target_mana_pct=80, rest_sync_mode='decoupled')
        st_dec = rest_until_ready(rt_dec, rest_config=rc_dec, action_bar=bar, timeout=30.0)
        self.assertGreaterEqual(st_dec['health'], 870)
        self.assertIn(bar.food_key, taps_dec)
        self.assertIn(bar.water_key, taps_dec)

        # 2) sync_both: HP=70% (<85%), MP=75% (below target_mana_pct=80%) -> eats AND drinks until HP>=87% AND MP>=80%!
        rt_sync, taps_sync = _make_rest_rt(700, 1500)
        rc_sync = RestPolicyConfig(min_hp_pct=85, min_mana_pct=70, target_hp_pct=87, target_mana_pct=80, rest_sync_mode='sync_both')
        st_sync = rest_until_ready(rt_sync, rest_config=rc_sync, action_bar=bar, timeout=30.0)
        self.assertGreaterEqual(st_sync['health'], 870)
        self.assertGreaterEqual(st_sync['power'], 1600)
        self.assertIn(bar.food_key, taps_sync)
        self.assertIn(bar.water_key, taps_sync)

        # 3) any_floor (any_floor_pct=85):
        rc_any = RestPolicyConfig(min_hp_pct=85, min_mana_pct=70, rest_sync_mode='any_floor', any_floor_pct=85)
        tp_any = TargetPolicy(min_player_hp_pct=85, min_player_mana_pct=70, rest_sync_mode='any_floor', any_floor_pct=85)
        # 3a) HP=90% (>=85%), MP=60% (1200 >= 260) -> ready immediately without resting!
        st_hi_hp = make_state(level=22, health=900, max_health=1000, power=1200, max_power=2000)
        self.assertTrue(player_ready_to_pull(st_hi_hp, tp_any, max_power=2000, rest_config=rc_any))
        rt_any_ok, taps_any_ok = _make_rest_rt(900, 1200)
        rest_until_ready(rt_any_ok, rest_config=rc_any, action_bar=bar, timeout=20.0)
        self.assertEqual(taps_any_ok, [])
        # 3b) HP=60% (>=40% safety floor), MP=90% (>=85%) -> ready immediately!
        st_hi_mp = make_state(level=22, health=600, max_health=1000, power=1800, max_power=2000)
        self.assertTrue(player_ready_to_pull(st_hi_mp, tp_any, max_power=2000, rest_config=rc_any))
        # 3c) HP=25% (<40% safety floor), MP=95% -> NOT ready (never pulls near death)!
        st_crit_hp = make_state(level=22, health=250, max_health=1000, power=1900, max_power=2000)
        self.assertFalse(player_ready_to_pull(st_crit_hp, tp_any, max_power=2000, rest_config=rc_any))
        # 3d) HP=70%, MP=65% (both < 85%) -> NOT ready; rests until at least one crosses 85%!
        st_both_low = make_state(level=22, health=700, max_health=1000, power=1300, max_power=2000)
        self.assertFalse(player_ready_to_pull(st_both_low, tp_any, max_power=2000, rest_config=rc_any))
        rt_any_rest, taps_any_rest = _make_rest_rt(700, 1300)
        st_after_any = rest_until_ready(rt_any_rest, rest_config=rc_any, action_bar=bar, timeout=20.0)
        self.assertTrue(st_after_any['health'] >= 850 or st_after_any['power'] >= 1700)
        self.assertGreater(len(taps_any_rest), 0)

    def test_custom_second_mob_engage_min_hp_pct_40_and_decision_rules(self):
        from wowclient.combat import NovaTracker, decide_second_mob_action
        from wowclient.config import CombatKiteConfig
        from wowclient.rotation import BlinkTracker

        now = 100.0
        # Trackers on cooldown to isolate HP/execute rules cleanly.
        nova_cd = NovaTracker(25.0)
        nova_cd.last_cast_mono = now - 5.0
        blink_cd = BlinkTracker(15.5)
        blink_cd.last_cast_mono = now - 3.0
        blink_ready = BlinkTracker(15.5)

        # 1) Custom second_mob_engage_min_hp_pct=40 engages at 40% HP even without kite CDs!
        cfg_40 = CombatKiteConfig(second_mob_engage_min_hp_pct=40, second_mob_engage_min_mana=100)
        st_40 = make_state(level=22, health=400, max_health=1000, power=200, combat=True)
        d_40 = decide_second_mob_action(st_40, remaining_attackers=1, combat_config=cfg_40, nova_tracker=nova_cd, blink_tracker=blink_cd, now=now)
        self.assertEqual(d_40['decision'], 'kite_kill_second')
        self.assertEqual(d_40['reason'], 'hp_and_mana_ready')

        # 2) Default 60% threshold, HP=42%, Nova on CD, Blink READY -> engages via kite_tool_ready!
        cfg_def = CombatKiteConfig()
        st_42 = make_state(level=22, health=420, max_health=1000, power=200, combat=True, known_spells=[116, 122, 133, 1953])
        d_blink = decide_second_mob_action(st_42, remaining_attackers=1, combat_config=cfg_def, nova_tracker=nova_cd, blink_tracker=blink_ready, now=now)
        self.assertEqual(d_blink['decision'], 'kite_kill_second')
        self.assertEqual(d_blink['reason'], 'kite_tool_ready')
        self.assertTrue(d_blink['blink_ready'])

        # 3) HP=34%, BOTH Nova & Blink on CD, Mob #2 at 30% HP (<= 35% execute) -> commits via target_in_execute_range!
        st_exec = make_state(
            level=22, health=340, max_health=1000, power=120, combat=True,
            target_guid='0xMOB2', target_exists=True, target_attackable=True, target_dead=False,
            target_health=150, target_max_health=500,
        )
        d_exec = decide_second_mob_action(st_exec, remaining_attackers=1, combat_config=cfg_def, nova_tracker=nova_cd, blink_tracker=blink_cd, now=now)
        self.assertEqual(d_exec['decision'], 'kite_kill_second')
        self.assertEqual(d_exec['reason'], 'target_in_execute_range')

        # 4) HP=34%, no kite CDs, Mob #2 still at 85% HP -> safe_retreat!
        st_hi_mob = dict(st_exec, target_health=425)
        d_ret = decide_second_mob_action(st_hi_mob, remaining_attackers=1, combat_config=cfg_def, nova_tracker=nova_cd, blink_tracker=blink_cd, now=now)
        self.assertEqual(d_ret['decision'], 'safe_retreat')

        # 5) 2 remaining adds (3+ mobs total) even at 90% HP -> safe_retreat!
        st_90 = make_state(level=22, health=900, max_health=1000, power=900, combat=True)
        d_3m = decide_second_mob_action(st_90, remaining_attackers=2, combat_config=cfg_def, nova_tracker=nova_cd, blink_tracker=blink_ready, now=now)
        self.assertEqual(d_3m['decision'], 'safe_retreat')
        self.assertEqual(d_3m['reason'], 'too_many_remaining_adds')

    def test_second_mob_40pct_hp_vs_30pct_mob_commits_blink_kite_execute_kill(self):
        """Player drops to 40% HP (< custom retreat_low_hp_pct=45%) while Mob #2 is at 30% HP:
        MUST NOT abandon Mob #2; turns along cleared trail + Blink-kites (Nova on CD) + finishes Mob #2!"""
        from unittest.mock import patch
        from wowclient.combat import NovaTracker, engage_single_target
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_START,
            EVENT_CAST_SUCCEEDED,
            HASH_ZONE_DUSKWOOD,
            SPELL_BLINK,
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            VK_1,
            VK_8,
            VK_OEM_MINUS,
        )
        from wowclient.navigation import ClearedTrail, duskwood_north_escape_bounds
        from wowclient.rotation import BlinkTracker

        now = [100.0]
        seq = [1]
        serial = [10]
        events = []
        pos = [0.290, 0.274]
        facing = [1.5 * math.pi]
        # Start at 40% HP (400/1000) while retreat_low_hp_pct=45% and Mob #2 is at 30% HP (150/500)!
        player_hp = [400]
        mob2_hp = [150]
        mob2_dead = [False]
        xp = [13523]
        blink_done = [False]
        trail = ClearedTrail()
        trail.record(make_state(map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, pos_x=0.255, pos_y=0.274), force=True)

        nova_on_cd = NovaTracker(25.0)
        nova_on_cd.last_cast_mono = now[0] - 5.0  # Frost Nova on CD from 2-mob opener
        blink_ready = BlinkTracker(15.5)         # Blink IS ready!
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            fire_blast_after_fireballs=0,
            fire_blast_execute_hp_pct=0.35,
            fire_blast_execute_hp_abs=155,
            fire_blast_key=VK_8,
            blink_key=VK_OEM_MINUS,
        )
        c_cfg = CombatKiteConfig(
            second_mob_engage_min_hp_pct=60,
            second_mob_execute_target_hp_pct=35,
            second_mob_execute_player_min_hp_pct=30,
            kite_nova_enabled=True,
            kite_blink_enabled=True,
        )
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=45)

        def read():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                xp=xp[0],
                health=player_hp[0],
                max_health=1000,
                power=700,
                max_power=1800,
                combat=(not mob2_dead[0]),
                pos_x=pos[0],
                pos_y=pos[1],
                facing=facing[0],
                target_guid='0xMOB2',
                target_exists=True,
                target_attackable=(not mob2_dead[0]),
                target_dead=mob2_dead[0],
                target_class=1,
                target_level=21,
                target_health=mob2_hp[0],
                target_max_health=500,
                target_attacking_player=(not mob2_dead[0]),
                attacker_guid='0xMOB2',
                attacker_serial=1,
                attacker_at=int(now[0] * 1000),
                spell_range=1,
                known_spells=[SPELL_FROSTBOLT, 122, 133, 168, SPELL_BLINK, SPELL_FIRE_BLAST],
                event_serial=serial[0],
                events=list(events[-6:]),
            )

        def send(vk, down):
            if not down:
                return
            if vk == VK_OEM_MINUS:
                blink_done[0] = True
                serial[0] += 1
                pos[0] -= 0.015  # Blink 20yd west along cleared trail
                events.append(dict(serial=serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_BLINK, reason=0, at=int(now[0] * 1000)))
            elif vk == VK_8:
                serial[0] += 1
                events.append(dict(serial=serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, reason=0, at=int(now[0] * 1000)))
                mob2_hp[0] = 0
                mob2_dead[0] = True
                xp[0] += 140
            elif vk == VK_1:
                serial[0] += 1
                events.append(dict(serial=serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, reason=0, at=int(now[0] * 1000)))
                mob2_hp[0] = max(0, mob2_hp[0] - 95)
                if mob2_hp[0] == 0:
                    mob2_dead[0] = True
                    xp[0] += 140

        def fake_turn(goal, st, **_kw):
            facing[0] = goal % math.tau
            return dict(st, facing=facing[0]), [dict(goal=goal)]

        # Drop HP slightly on the first read (400 -> 390) to trigger melee-threat Blink kite.
        first_call = [True]

        def read_with_hit():
            st = read()
            if first_call[0]:
                first_call[0] = False
            elif not blink_done[0] and player_hp[0] == 400:
                player_hp[0] = 385  # 38.5% HP (< 45% retreat_low_hp_pct, >= 30% execute floor)
                st['health'] = 385
            return st

        with patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            res = engage_single_target(
                read_with_hit(),
                '0xMOB2',
                read=read_with_hit,
                send=send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                action_bar=bar,
                nova_tracker=nova_on_cd,
                blink_tracker=blink_ready,
                cleared_trail=trail,
                in_bounds=duskwood_north_escape_bounds,
                kite_mode=True,
                combat_config=c_cfg,
                retreat_config=r_cfg,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )

        self.assertNotEqual(res.outcome, 'low_health_or_budget')
        self.assertEqual(res.xp_gain, 140)
        self.assertFalse(res.after['combat'])
        self.assertEqual(res.skill_stats['second_mob_blink_kites'], 1)
        self.assertEqual(res.skill_stats['kite_blink_succeeded'], 1)
        self.assertGreaterEqual(res.skill_stats['second_mob_execute_commits'], 1)

    def test_second_mob_unwinnable_or_third_mob_triggers_safe_retreat(self):
        """Low HP (<30%) vs high-HP Mob #2, OOM, or 3rd mob arriving must still trigger safe retreat."""
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig, RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_DUSKWOOD

        c_cfg = CombatKiteConfig(dense_mob_mode=True)
        r_cfg = RetreatPolicyConfig(retreat_low_hp_pct=30)

        # Case A: Player at 26% HP (<30%) while Mob #2 is still at 80% HP -> low_health_or_budget
        st_low = make_state(
            map_id=0, zone_hash=HASH_ZONE_DUSKWOOD, level=22,
            health=260, max_health=1000, power=500, combat=True,
            target_guid='0xMOB2', target_exists=True, target_attackable=True, target_dead=False,
            target_class=1, target_level=21, target_health=400, target_max_health=500,
            target_attacking_player=True, attacker_guid='0xMOB2', attacker_serial=1, attacker_at=1000,
            spell_range=1,
        )
        res_low = engage_single_target(
            st_low, '0xMOB2', read=lambda: st_low, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: False, kite_mode=True, combat_config=c_cfg, retreat_config=r_cfg,
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=InstantLease,
        )
        self.assertEqual(res_low.outcome, 'low_health_or_budget')

        # Case B: Player at 50% HP but OOM (15 mana < 25) -> low_mana
        st_oom = dict(st_low, health=500, power=15)
        res_oom = engage_single_target(
            st_oom, '0xMOB2', read=lambda: st_oom, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: False, kite_mode=True, combat_config=c_cfg, retreat_config=r_cfg,
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=InstantLease,
        )
        self.assertEqual(res_oom.outcome, 'low_mana')

        # Case C: 3rd mob arrives while fighting Mob #2 -> multiple_attackers_3plus
        st_3m = dict(st_low, health=700, power=700)
        res_3m = engage_single_target(
            st_3m, '0xMOB2', read=lambda: st_3m, send=lambda *_: None, running=lambda: True,
            multiple=lambda *_: True, attacker_count=lambda *_: 3,
            kite_mode=True, combat_config=c_cfg, retreat_config=r_cfg,
            clock=lambda: 10.0, sleep=lambda _: None, lease_type=InstantLease,
        )
        self.assertEqual(res_3m.outcome, 'multiple_attackers_3plus')

    def test_combat_frame_read_resilient_recovers_transient_and_enforces_bounds(self):
        """_read_combat_resilient retries <=3 transient stale-frame errors within <=1.5s and fails fast on others."""
        from wowclient.combat import _read_combat_resilient

        # Case 1: 2 transient 'waiting for advancing game frames' errors recover cleanly.
        now = [100.0]
        sleeps = []
        calls = [0]
        stats = {}

        def read_two_glitches():
            calls[0] += 1
            if calls[0] <= 2:
                raise RuntimeError('waiting for advancing game frames')
            return {'ok': True, 'call': calls[0]}

        def fake_sleep(dt):
            sleeps.append(round(dt, 4))
            now[0] += dt

        out = _read_combat_resilient(
            read_two_glitches,
            running=lambda: True,
            clock=lambda: now[0],
            sleep=fake_sleep,
            stats=stats,
        )
        self.assertEqual(out, {'ok': True, 'call': 3})
        self.assertEqual(sleeps, [0.15, 0.2])
        self.assertEqual(stats['combat_frame_read_retries'], 2)
        self.assertEqual(stats['combat_frame_read_recoveries'], 1)
        self.assertEqual(stats.get('combat_frame_read_failures', 0), 0)

        # Case 2: Persistent stale frames exhaust retry cap (<= 3) and raise immediately.
        now2 = [200.0]
        sleeps2 = []
        calls2 = [0]
        stats2 = {}

        def read_always_stale():
            calls2[0] += 1
            raise RuntimeError('waiting for advancing game frames')

        with self.assertRaisesRegex(RuntimeError, 'waiting for advancing game frames'):
            _read_combat_resilient(
                read_always_stale,
                running=lambda: True,
                clock=lambda: now2[0],
                sleep=lambda dt: (sleeps2.append(round(dt, 4)), now2.__setitem__(0, now2[0] + dt)),
                stats=stats2,
            )
        self.assertEqual(calls2[0], 4)  # 1 initial + 3 retries
        self.assertEqual(sleeps2, [0.15, 0.2, 0.25])
        self.assertLessEqual(now2[0] - 200.0, 1.5)
        self.assertEqual(stats2['combat_frame_read_retries'], 3)
        self.assertEqual(stats2.get('combat_frame_read_recoveries', 0), 0)
        self.assertEqual(stats2['combat_frame_read_failures'], 1)

        # Case 3: Hard 1.5s window cap stops retries even before 3 attempts if reads stall.
        now3 = [300.0]
        sleeps3 = []
        calls3 = [0]
        stats3 = {}

        def read_slow_stale():
            calls3[0] += 1
            now3[0] += 0.85
            raise RuntimeError('stale frame')

        with self.assertRaisesRegex(RuntimeError, 'stale frame'):
            _read_combat_resilient(
                read_slow_stale,
                running=lambda: True,
                clock=lambda: now3[0],
                sleep=lambda dt: (sleeps3.append(round(dt, 4)), now3.__setitem__(0, now3[0] + dt)),
                stats=stats3,
            )
        self.assertEqual(calls3[0], 2)  # 0.85s -> retry (sleep 0.15s) -> 1.85s >= 1.5s -> stop
        self.assertEqual(stats3['combat_frame_read_retries'], 1)
        self.assertEqual(stats3['combat_frame_read_failures'], 1)

        # Case 4: Non-transient RuntimeErrors fail fast with zero retries and zero sleep.
        for err_msg in ('focus', 'capture interrupted', 'unexpected player identity'):
            sleeps_nt = []
            calls_nt = [0]

            def read_non_transient(msg=err_msg):
                calls_nt[0] += 1
                raise RuntimeError(msg)

            with self.assertRaisesRegex(RuntimeError, err_msg):
                _read_combat_resilient(
                    read_non_transient,
                    running=lambda: True,
                    clock=lambda: 400.0,
                    sleep=lambda dt: sleeps_nt.append(dt),
                )
            self.assertEqual(calls_nt[0], 1)
            self.assertEqual(sleeps_nt, [])

    def test_engage_single_target_recovers_from_transient_stale_frames_and_kills(self):
        """engage_single_target survives 1-2 transient stale frames mid-combat and finishes the kill."""
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_START,
            HASH_ZONE_DUSKWOOD,
            SPELL_FROSTBOLT,
            VK_1,
        )

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frostbolt_key=VK_1,
            frostbolt_spell=SPELL_FROSTBOLT,
            fire_blast_key=None,
            icy_veins_key=None,
            frost_nova_key=0x37,
        )
        now = [50.0]
        seq = [100]
        serial = [10]
        events = []
        mob_hp = [180]
        mob_dead = [False]
        xp = [1000]
        read_calls = [0]
        # Inject two consecutive transient stale frames on reads 1-2 (loop entry)
        # and one transient stale frame on read 6 (inside cast_spell_guarded feedback poll).
        transient_fail_on = {1, 2, 6}

        def make_cur():
            seq[0] += 1
            return make_state(
                sequence=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                xp=xp[0],
                xp_max=24000,
                health=800,
                max_health=800,
                power=900,
                max_power=1100,
                combat=not mob_dead[0],
                target_guid='0xMOB1',
                target_exists=True,
                target_attackable=True,
                target_dead=mob_dead[0],
                target_class=1,
                target_level=22,
                target_health=mob_hp[0],
                target_max_health=180,
                target_attacking_player=not mob_dead[0],
                attacker_guid='0xMOB1' if not mob_dead[0] else '0x0000000000000000',
                attacker_serial=1,
                attacker_at=int(now[0] * 1000),
                spell_range=1,
                event_serial=serial[0],
                events=list(events),
            )

        initial = make_cur()

        def flaky_read():
            read_calls[0] += 1
            if read_calls[0] in transient_fail_on:
                raise RuntimeError('waiting for advancing game frames')
            return make_cur()

        def send(vk, down):
            if not down:
                return
            if vk == VK_1 and not mob_dead[0]:
                serial[0] += 1
                events.append(dict(
                    serial=serial[0],
                    kind=EVENT_CAST_START,
                    spell=SPELL_FROSTBOLT,
                    reason=0,
                    at=int(now[0] * 1000),
                ))
                mob_hp[0] = max(0, mob_hp[0] - 95)
                if mob_hp[0] == 0:
                    mob_dead[0] = True
                    xp[0] += 165

        res = engage_single_target(
            initial,
            '0xMOB1',
            read=flaky_read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(res.xp_gain, 165)
        self.assertTrue(res.after['target_dead'])
        self.assertEqual(res.skill_stats['combat_frame_read_retries'], 3)
        self.assertEqual(res.skill_stats['combat_frame_read_recoveries'], 2)
        self.assertEqual(res.skill_stats['combat_frame_read_failures'], 0)

    def test_engage_single_target_raises_on_persistent_stale_frames_without_hanging(self):
        """Continuous stale frames in engage_single_target exceed retry cap (<=3, <=1.5s) and raise safely."""
        from wowclient.combat import engage_single_target
        from wowclient.constants import HASH_ZONE_DUSKWOOD

        now = [10.0]
        calls = [0]
        st = make_state(
            map_id=0,
            zone_hash=HASH_ZONE_DUSKWOOD,
            level=22,
            health=800,
            max_health=800,
            power=900,
            combat=True,
            target_guid='0xMOB1',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_class=1,
            target_level=22,
            target_health=400,
            target_max_health=400,
            spell_range=1,
        )

        def frozen_read():
            calls[0] += 1
            raise RuntimeError('waiting for advancing game frames')

        with self.assertRaisesRegex(RuntimeError, 'waiting for advancing game frames'):
            engage_single_target(
                st,
                '0xMOB1',
                read=frozen_read,
                send=lambda *_: None,
                running=lambda: True,
                multiple=lambda *_: False,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )
        self.assertEqual(calls[0], 4)
        self.assertLessEqual(now[0] - 10.0, 1.5)

    def test_retreat_with_nova_recovers_from_transient_stale_frame(self):
        """retreat_with_nova also survives a brief transient stale frame while disengaging."""
        from unittest.mock import patch
        from wowclient.combat import retreat_with_nova
        from wowclient.constants import HASH_ZONE_DUSKWOOD

        now = [100.0]
        seq = [50]
        read_calls = [0]

        def cur_state(combat=False):
            seq[0] += 1
            now[0] += 0.35
            return make_state(
                sequence=seq[0],
                game_ms=int(now[0] * 1000),
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                level=22,
                health=600,
                max_health=800,
                power=600,
                facing=math.pi,
                pos_x=0.1400,
                pos_y=0.2500,
                speed=7.0 if combat else 0.0,
                combat=combat,
            )

        start = make_state(
            sequence=49,
            game_ms=100000,
            map_id=0,
            zone_hash=HASH_ZONE_DUSKWOOD,
            level=22,
            health=600,
            max_health=800,
            power=600,
            facing=0.0,
            pos_x=0.1400,
            pos_y=0.2500,
            combat=True,
        )

        def flaky_read():
            read_calls[0] += 1
            if read_calls[0] == 1:
                raise RuntimeError('waiting for advancing game frames')
            return cur_state(combat=False)

        def fake_turn(goal, st, **_kw):
            return dict(st, facing=goal % math.tau), [dict(goal=goal)]

        with patch('wowclient.combat.turn_and_confirm', side_effect=fake_turn):
            rec = retreat_with_nova(
                start,
                read=flaky_read,
                send=lambda *_: None,
                running=lambda: True,
                allow_nova=False,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )
        self.assertTrue(rec['combat_exit_passed'])
        self.assertEqual(rec['frame_read_stats']['combat_frame_read_retries'], 1)
        self.assertEqual(rec['frame_read_stats']['combat_frame_read_recoveries'], 1)
        self.assertEqual(rec['frame_read_stats']['combat_frame_read_failures'], 0)


class Lv23FiveTargetedImprovementsTests(unittest.TestCase):
    """Comprehensive unit tests for the 5 Lv23 targeted improvements."""

    # --- 1. Auto re-drink 2nd bottle / auto re-eat 2nd food ---
    def test_rest_auto_redrinks_second_bottle_after_first_finishes_with_debounce(self):
        from wowclient.config import RestPolicyConfig
        from wowclient.constants import ActionBarConfig, VK_9
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        seq = [1]
        taps = []
        water_bottles_left = [2]
        drink_end_at = [None]
        mp = [200]

        class _RestRT:
            running = True
            observed_max_power = 2000
            latest = None

            def phase(self, _p):
                pass

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if drink_end_at[0] is not None and now[0] < drink_end_at[0]:
                    mp[0] = min(2000, mp[0] + 18)

            def tap_key(self, vk, **_kw):
                taps.append((round(now[0], 2), vk))
                if vk == VK_9 and water_bottles_left[0] > 0:
                    water_bottles_left[0] -= 1
                    drink_end_at[0] = now[0] + 5.0

            def read(self):
                seq[0] += 1
                drinking = drink_end_at[0] is not None and now[0] < drink_end_at[0]
                if not drinking and drink_end_at[0] is not None and now[0] >= drink_end_at[0]:
                    drink_end_at[0] = None
                st = make_state(
                    seq=seq[0],
                    level=23,
                    health=982,
                    max_health=982,
                    power=mp[0],
                    consumables_telemetry=True,
                    has_water=water_bottles_left[0] > 0,
                    has_food=True,
                    drinking=drinking,
                    eating=False,
                )
                self.latest = st
                return st

        rt = _RestRT()
        bar = ActionBarConfig(evocation_key=None)
        rc = RestPolicyConfig(
            min_hp_pct=85,
            min_mana=260,
            min_mana_pct=70,
            target_mana_pct=60,  # 1200 MP goal; 1st bottle reaches ~700, 2nd bottle reaches ~1200
            redrink_debounce_s=1.5,
            max_drink_bottles=4,
        )
        after = rest_until_ready(rt, rest_config=rc, action_bar=bar, auto_conjure=False, timeout=30.0)
        water_taps = [t for t, vk in taps if vk == VK_9]
        self.assertEqual(len(water_taps), 2, f'expected 2 bottle taps, got {taps}')
        # Second bottle must wait for ~1.5s debounce after 1st bottle finished at t=5.0s
        self.assertGreaterEqual(water_taps[1] - 5.0, 1.45, f'debounce too short: {water_taps}')
        self.assertGreaterEqual(after['power'], 1200)

        # Verify zero empty-taps when has_water=False after bottle finishes
        now[0] = 0.0
        taps.clear()
        water_bottles_left[0] = 1
        drink_end_at[0] = None
        mp[0] = 200
        rt2 = _RestRT()
        rest_until_ready(rt2, rest_config=rc, action_bar=bar, auto_conjure=False, timeout=12.0)
        water_taps_no_stock = [t for t, vk in taps if vk == VK_9]
        self.assertEqual(len(water_taps_no_stock), 1, f'must not empty-tap Slot 9 when has_water=False: {taps}')

    def test_rest_auto_reeats_second_food_when_need_hp_still_unmet(self):
        from wowclient.config import RestPolicyConfig
        from wowclient.constants import ActionBarConfig, VK_0
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        seq = [1]
        taps = []
        food_left = [2]
        eat_end_at = [None]
        hp = [200]

        class _EatRT:
            running = True
            observed_max_power = 2000
            latest = None

            def phase(self, _p):
                pass

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt
                if eat_end_at[0] is not None and now[0] < eat_end_at[0]:
                    hp[0] = min(1000, hp[0] + 15)

            def tap_key(self, vk, **_kw):
                taps.append((round(now[0], 2), vk))
                if vk == VK_0 and food_left[0] > 0:
                    food_left[0] -= 1
                    eat_end_at[0] = now[0] + 4.0

            def read(self):
                seq[0] += 1
                eating = eat_end_at[0] is not None and now[0] < eat_end_at[0]
                if not eating and eat_end_at[0] is not None and now[0] >= eat_end_at[0]:
                    eat_end_at[0] = None
                st = make_state(
                    seq=seq[0],
                    level=23,
                    health=hp[0],
                    max_health=1000,
                    power=1900,
                    consumables_telemetry=True,
                    has_water=True,
                    has_food=food_left[0] > 0,
                    drinking=False,
                    eating=eating,
                )
                self.latest = st
                return st

        rt = _EatRT()
        rc = RestPolicyConfig(min_hp_pct=85, target_hp_pct=87, redrink_debounce_s=1.5, max_eat_items=4)
        after = rest_until_ready(rt, rest_config=rc, action_bar=ActionBarConfig(evocation_key=None), auto_conjure=False, timeout=25.0)
        food_taps = [t for t, vk in taps if vk == VK_0]
        self.assertEqual(len(food_taps), 2, f'expected 2 food taps, got {taps}')
        self.assertGreaterEqual(food_taps[1] - 4.0, 1.45, f'eat debounce too short: {food_taps}')
        self.assertGreaterEqual(after['health'], 870)

    # --- 2. Highest-rank conjured water/food action bar auto-sync ---
    def test_conjured_consumables_rank_tables_and_sync_command_format(self):
        import re
        from probe_wotlk_static_check import FORBIDDEN
        from wowclient.spellbook import (
            CONJURED_FOOD_ACTION_SLOT,
            CONJURED_FOOD_ITEM_IDS,
            CONJURED_WATER_ACTION_SLOT,
            CONJURED_WATER_ITEM_IDS,
            build_sync_consumable_slot_command,
        )

        # Verify Lv1-Lv80 descending tables contain key ranks (including Lv22 Rye 1114, Pumpernickel 1487, Mineral 8077, Sparkling 8078)
        self.assertEqual(CONJURED_WATER_ACTION_SLOT, 9)
        self.assertEqual(CONJURED_FOOD_ACTION_SLOT, 10)
        for wid in (43523, 43518, 34062, 22018, 30703, 8079, 8078, 8077, 3772, 2136, 2288, 5350):
            self.assertIn(wid, CONJURED_WATER_ITEM_IDS)
        for fid in (43523, 43518, 34062, 22019, 22895, 8076, 8075, 1487, 1114, 1113, 5349):
            self.assertIn(fid, CONJURED_FOOD_ITEM_IDS)
        # Higher rank precedes lower rank
        self.assertLess(CONJURED_FOOD_ITEM_IDS.index(1487), CONJURED_FOOD_ITEM_IDS.index(1114))
        self.assertLess(CONJURED_FOOD_ITEM_IDS.index(1114), CONJURED_FOOD_ITEM_IDS.index(1113))
        self.assertLess(CONJURED_WATER_ITEM_IDS.index(8078), CONJURED_WATER_ITEM_IDS.index(8077))
        self.assertLess(CONJURED_WATER_ITEM_IDS.index(8077), CONJURED_WATER_ITEM_IDS.index(3772))

        cmd_w = build_sync_consumable_slot_command('water')
        cmd_f = build_sync_consumable_slot_command('food')
        self.assertLessEqual(len(cmd_w), 240)
        self.assertLessEqual(len(cmd_f), 240)
        self.assertIn('PlaceAction(9)', cmd_w)
        self.assertIn('PlaceAction(10)', cmd_f)
        self.assertIn('InCombatLockdown()', cmd_w)
        self.assertIn('ClearCursor()', cmd_f)
        allowed_slot_writes = {r'\bPickupItem\b', r'\bPlaceAction\b', r'\bClearCursor\b'}
        for pat in FORBIDDEN:
            if pat in allowed_slot_writes:
                continue
            self.assertIsNone(re.search(pat, cmd_w), f'forbidden API {pat} in {cmd_w}')
            self.assertIsNone(re.search(pat, cmd_f), f'forbidden API {pat} in {cmd_f}')

    def test_sync_conjured_consumables_to_bar_and_hooks_after_conjure(self):
        from unittest.mock import patch
        from wowclient.constants import ActionBarConfig, VK_F4, VK_F5
        from wowclient.spellbook import sync_conjured_consumables_to_bar
        from wowclient.targeting import conjure_water_batch, ensure_mage_ready

        now = [0.0]
        seq = [1]
        sent_cmds = []
        has_water = [False]
        has_food = [False]
        tapped = []

        class _SyncRT:
            running = True
            observed_max_power = 2000
            latest = None

            def phase(self, _p):
                pass

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def tap_key(self, vk, **_kw):
                tapped.append(vk)

            def send_key(self, vk, down):
                pass

            def type_text(self, text, **_kw):
                pass

            def read(self, allow_ui_open=False):
                seq[0] += 1
                st = make_state(
                    seq=seq[0],
                    level=23,
                    health=982,
                    max_health=982,
                    power=1800,
                    frost_armor=True,
                    arcane_intellect=True,
                    consumables_telemetry=True,
                    has_water=has_water[0],
                    has_food=has_food[0],
                )
                self.latest = st
                return st

        def fake_chat_sender(rt, cmd, wait_after_s=0.35):
            sent_cmds.append(cmd)
            if 'PlaceAction(9)' in cmd:
                has_water[0] = True
            if 'PlaceAction(10)' in cmd:
                has_food[0] = True
            return dict(ok=True, reason='sent', state=rt.read())

        rt = _SyncRT()
        # Case A: Slot 9 ok (has_water=True), Slot 0 stale (has_food=False, e.g. Lv22 Conjured Rye 1114)
        has_water[0] = True
        has_food[0] = False
        rec = sync_conjured_consumables_to_bar(rt, rt.read(), chat_sender=fake_chat_sender)
        self.assertTrue(rec['ok'])
        self.assertFalse(rec['synced_water'])
        self.assertTrue(rec['synced_food'])
        self.assertEqual(len(sent_cmds), 1)
        self.assertIn('PlaceAction(10)', sent_cmds[0])

        # Case B: conjure_water_batch syncs Slot 9 automatically when first cast leaves has_water=False
        sent_cmds.clear()
        tapped.clear()
        has_water[0] = False
        has_food[0] = True
        with patch('wowclient.town.send_chat_command', side_effect=fake_chat_sender):
            after_w, casts_done, _bottles = conjure_water_batch(
                rt, rt.read(), action_bar=ActionBarConfig(), target_bottles=10,
            )
        self.assertTrue(after_w['has_water'])
        self.assertGreaterEqual(casts_done, 1)
        self.assertTrue(any('PlaceAction(9)' in c for c in sent_cmds))
        self.assertIn(VK_F4, tapped)

        # Case C: ensure_mage_ready syncs Slot 10 automatically after Conjure Food leaves has_food=False
        sent_cmds.clear()
        tapped.clear()
        has_water[0] = True
        has_food[0] = False
        with patch('wowclient.town.send_chat_command', side_effect=fake_chat_sender):
            prep = ensure_mage_ready(rt, rt.read(), action_bar=ActionBarConfig(evocation_key=None))
        self.assertTrue(prep['conjured_food'])
        self.assertTrue(prep.get('synced_food_bar'))
        self.assertTrue(prep['after']['has_food'])
        self.assertTrue(any('PlaceAction(10)' in c for c in sent_cmds))
        self.assertIn(VK_F5, tapped)

    # --- 3. Ambush 2-mob kite dual-kill ---
    def test_acquire_wilderness_attacker_allows_2mob_when_kite_enabled_and_retreats_on_3plus(self):
        from wowclient.combat import acquire_wilderness_attacker
        from wowclient.config import CombatKiteConfig

        g1 = '0xF130000235001111'
        st = make_state(
            seq=10,
            game_ms=50000,
            level=23,
            health=900,
            max_health=982,
            power=1500,
            combat=True,
            target_guid=g1,
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_class=1,
            target_level=22,
            target_health=500,
            target_max_health=500,
            target_attacking_player=True,
            attacker_guid=g1,
            attacker_at=49900,
            attacker_serial=1,
            spell_range=1,
            spell_learned=True,
        )
        now = [0.0]

        # 2 attackers + enable_two_mob_kite=True -> binds Mob #1 cleanly!
        _s, bound_2, reason_2 = acquire_wilderness_attacker(
            st,
            read=lambda: dict(st, sequence=st['sequence'] + 1, game_ms=st['game_ms'] + 50),
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound_2, g1)
        self.assertEqual(reason_2, 'attacker_bound')

        # 3 attackers + enable_two_mob_kite=True -> immediate retreat!
        _s, bound_3, reason_3 = acquire_wilderness_attacker(
            st,
            read=lambda: st,
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 3,
            enable_two_mob_kite=True,
            combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound_3)
        self.assertEqual(reason_3, 'multiple_attackers')

        # 2 attackers + enable_two_mob_kite=False -> legacy immediate multiple_attackers
        _s, bound_off, reason_off = acquire_wilderness_attacker(
            st,
            read=lambda: st,
            send=lambda *_: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            attacker_count=lambda _s, _g: 2,
            enable_two_mob_kite=False,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound_off)
        self.assertEqual(reason_off, 'multiple_attackers')

    def test_patrol_ambush_two_mob_primary_killed_chains_into_second_mob_kite_dual_kill(self):
        from unittest.mock import patch
        from wowclient.combat import FightResult
        from wowclient.config import BotPolicyConfig, CombatKiteConfig
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.patrol import DUSKWOOD_NORTH_LOOP, DUSKWOOD_NORTH_POLYGON, PatrolConfig, run_patrol

        now = [0.0]
        seq = [1]
        g1 = '0xF130000235002001'
        g2 = '0xF130000235002002'
        combat_flag = [True]
        xp = [1220]
        ambush_calls = []
        active_attackers = {g1, g2}
        img = Image.new('RGB', (16, 16), (10, 10, 10))

        def cur_frame():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=100000 + seq[0] * 50,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=DUSKWOOD_NORTH_LOOP[0][0],
                pos_y=DUSKWOOD_NORTH_LOOP[0][1],
                level=23,
                xp=xp[0],
                xp_max=25500,
                health=920,
                max_health=982,
                power=1600,
                combat=combat_flag[0],
                frost_armor=True,
                arcane_intellect=True,
                consumables_telemetry=True,
                has_water=True,
                has_food=True,
            )

        def fake_handle_ambush(state, origin, **kwargs):
            ambush_calls.append(dict(
                origin=origin,
                kite_mode=kwargs.get('kite_mode'),
                enable_two_mob_kite=kwargs.get('enable_two_mob_kite'),
                force_retreat=kwargs.get('force_retreat'),
            ))
            if len(ambush_calls) == 1:
                # Mob #1 killed via 2-mob Nova+Blink kite; Mob #2 still in combat!
                xp[0] += 126
                after1 = cur_frame()
                fight1 = FightResult(
                    guid=g1,
                    outcome='two_mob_primary_killed',
                    before=state,
                    after=after1,
                    xp_gain=126,
                )
                return dict(state=after1, actions=['fight'], decision='attacker_bound', origin=origin, fight=fight1)
            # Second call: kite_mode=True kills Mob #2 cleanly!
            xp[0] += 126
            combat_flag[0] = False
            active_attackers.discard(g2)
            after2 = cur_frame()
            fight2 = FightResult(
                guid=g2,
                outcome='out_of_combat',
                before=state,
                after=after2,
                xp_gain=126,
            )
            return dict(state=after2, actions=['fight'], decision='attacker_bound', origin=origin, fight=fight2)

        class _Backend:
            def send_key(self, *_a):
                pass
            def move_mouse_rel(self, *_a):
                pass
            def mouse_button(self, *_a):
                pass
            def modifier_held(self):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _im: cur_frame(),
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='ambush_2mob_dual_kill',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_Backend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                rt.attacker_count = lambda _s, _g=None: len(active_attackers)
                rt.remove_attacker = lambda g: active_attackers.discard(g)
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=DUSKWOOD_NORTH_LOOP,
                    bounds_polygon=DUSKWOOD_NORTH_POLYGON,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    allowed_subzones=None,
                    time_budget_s=1.0,
                    enable_loot=False,
                    policy_config=BotPolicyConfig(combat=CombatKiteConfig(enable_two_mob_kite=True)),
                )
                with patch('wowclient.patrol.handle_ambush', side_effect=fake_handle_ambush):
                    summary = run_patrol(rt, cfg, lease_type=InstantLease)

        self.assertEqual(len(ambush_calls), 2, ambush_calls)
        self.assertTrue(ambush_calls[0]['enable_two_mob_kite'])
        self.assertFalse(ambush_calls[0]['kite_mode'])
        self.assertEqual(ambush_calls[1]['origin'], 'patrol_ambush_second_add_kite')
        self.assertTrue(ambush_calls[1]['kite_mode'])
        self.assertTrue(ambush_calls[1]['enable_two_mob_kite'])
        self.assertEqual(summary['kills_with_xp'], 2)
        self.assertEqual(summary['xp_total_gain'], 252)
        decisions = [i for i in summary['incidents'] if i.get('kind') == 'two_mob_second_decision']
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]['decision'], 'kite_kill_second')

    # --- 4. Alternating single-side 5s cautious scan + BotPolicyConfig.patrol ---
    def test_policy_config_patrol_cautious_scan_5s_and_cli_overrides(self):
        from wowclient.cli import _build_patrol_spec, _resolve_policy_config_from_args, build_parser
        from wowclient.config import BotPolicyConfig, PatrolPolicyConfig

        base = BotPolicyConfig()
        self.assertEqual(base.patrol.cautious_scan_interval_s, 5.0)
        self.assertTrue(base.patrol.cautious_scan_alternating)
        self.assertEqual(base.patrol.loot_budget_s, 2.0)
        self.assertEqual(base.rest.redrink_debounce_s, 1.5)
        self.assertEqual(base.rest.max_drink_bottles, 4)

        roundtrip = BotPolicyConfig.from_json(base.to_json())
        self.assertEqual(roundtrip.patrol, PatrolPolicyConfig())

        args = build_parser().parse_args([
            'patrol', '--profile', 'duskwood-north', '--cautious-scan',
            '--cautious-scan-interval', '6.5', '--cautious-scan-both-sides', '--loot-budget', '1.8',
        ])
        resolved = _resolve_policy_config_from_args(args)
        self.assertAlmostEqual(resolved.patrol.cautious_scan_interval_s, 6.5)
        self.assertFalse(resolved.patrol.cautious_scan_alternating)
        self.assertAlmostEqual(resolved.patrol.loot_budget_s, 1.8)
        cfg, _, _, _ = _build_patrol_spec('duskwood-north', policy_config=resolved, cautious_scan=True)
        self.assertAlmostEqual(cfg.cautious_scan_interval_s, 6.5)
        self.assertFalse(cfg.cautious_scan_alternating)
        self.assertAlmostEqual(cfg.loot_budget_s, 1.8)

    def test_patrol_cautious_scan_alternates_left_then_right_single_side(self):
        from unittest.mock import patch
        from wowclient.constants import HASH_ZONE_WESTFALL, VK_LEFT, VK_RIGHT, VK_W
        from wowclient.navigation import heading_to
        from wowclient.patrol import PatrolConfig, WESTFALL_FIGURE8_LOOP, WESTFALL_HOTSPOT_POLYGON, run_patrol

        now = [0.0]
        seq = [1]
        pos = [0.5540, 0.4280]
        facing = [heading_to((0.5540, 0.4280), WESTFALL_FIGURE8_LOOP[1])]
        w_held = [False]
        turn_goals = []
        img = Image.new('RGB', (16, 16), (10, 10, 10))

        class _Lease:
            def __init__(self, fn, duration):
                self.fn = fn
                self.duration = duration
                self.end = now[0] + duration
                self.expired = type('_E', (), {'wait': lambda _s, dt: self._wait(dt), 'is_set': lambda _s: now[0] >= self.end})()

            def _wait(self, dt):
                now[0] += dt
                if w_held[0]:
                    pos[0] -= math.sin(facing[0]) * 0.00010
                    pos[1] -= math.cos(facing[0]) * 0.00010
                return now[0] >= self.end

            def __enter__(self):
                self.fn(True)
                return self

            def __exit__(self, *_a):
                self.fn(False)

        class _Backend:
            def send_key(self, vk, down):
                if vk == VK_W:
                    w_held[0] = down
                elif vk == VK_LEFT and down:
                    facing[0] = (facing[0] + 0.15) % math.tau
                elif vk == VK_RIGHT and down:
                    facing[0] = (facing[0] - 0.15) % math.tau
            def move_mouse_rel(self, *_a):
                pass
            def mouse_button(self, *_a):
                pass
            def modifier_held(self):
                return False

        def fake_turn_to(goal, st, **_kw):
            turn_goals.append((round(st['facing'], 2), round(goal % math.tau, 2)))
            facing[0] = goal % math.tau
            now[0] += 0.15
            return dict(st, facing=facing[0])

        def decode_fake(_im):
            seq[0] += 1
            now[0] += 0.03
            return make_state(
                seq=seq[0],
                game_ms=100000 + seq[0] * 30,
                map_id=0,
                zone_hash=HASH_ZONE_WESTFALL,
                pos_x=pos[0],
                pos_y=pos[1],
                facing=facing[0],
                speed=7.0 if w_held[0] else 0.0,
                level=18,
                health=700,
                max_health=700,
                power=1200,
                frost_armor=True,
                arcane_intellect=True,
                consumables_telemetry=True,
                has_water=True,
                has_food=True,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='alt_cautious_scan',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_Backend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=WESTFALL_FIGURE8_LOOP,
                    bounds_polygon=WESTFALL_HOTSPOT_POLYGON,
                    zone_hash=HASH_ZONE_WESTFALL,
                    allowed_subzones=None,
                    time_budget_s=13.5,
                    cruise_heading_tolerance=0.25,
                    enable_cautious_scan=True,
                    cautious_scan_interval_s=5.0,
                    cautious_scan_alternating=True,
                    skip_arrival_settle=True,
                )
                with patch('wowclient.patrol.turn_to', side_effect=fake_turn_to):
                    summary = run_patrol(rt, cfg, lease_type=_Lease)

        self.assertGreaterEqual(summary['cautious_scans'], 2, summary)
        self.assertEqual(summary['cautious_scan_left'], 1, summary)
        self.assertEqual(summary['cautious_scan_right'], 1, summary)

    # --- 5. Low-budget <=2.0s loot optimization + persistent loot_attempts / loot_succeeded / loot_rate ---
    def test_loot_corpse_low_budget_reuses_gain_catches_flank_corpse_under_2s(self):
        from wowclient.targeting import DEFAULT_LOOT_SCREEN_POINTS, loot_corpse_by_guid

        # Verify all default loot points stay strictly outside telemetry strip (y=637..742)
        for sx, sy in DEFAULT_LOOT_SCREEN_POINTS:
            self.assertFalse(637 <= sy <= 742, f'loot point {(sx, sy)} overlaps telemetry strip')

        # Test catching a slightly-right near-melee flank corpse (point #2: (1025, 598)) within <=2.0s
        for flank_pt in (DEFAULT_LOOT_SCREEN_POINTS[1], DEFAULT_LOOT_SCREEN_POINTS[2]):
            corpse_guid = '0xF130000235009999'
            world = FakeCursorWorld(start_xy=(650, 380), target_xy=screen_to_raw_ui(*flank_pt), gain=(1.6, -1.6))
            bag_items = [26]
            img = Image.new('RGB', (16, 16), (10, 10, 10))

            class _Backend:
                def send_key(self, *_a):
                    pass
                def move_mouse_rel(self, dx, dy):
                    world.move_rel(dx, dy)
                def mouse_button(self, btn, down):
                    if btn == 'right' and not down:
                        bag_items[0] += 1
                def modifier_held(self):
                    return False

            def decode_fake(_im):
                st = world.read()
                tx, ty = screen_to_raw_ui(*flank_pt)
                hovered = abs(world.x - tx) <= 20 and abs(world.y - ty) <= 20
                st.update(
                    bag_items=bag_items[0],
                    mouseover_guid=corpse_guid if hovered else ZERO_GUID,
                    mouseover_exists=hovered,
                    mouseover_dead=hovered,
                )
                return st

            with tempfile.TemporaryDirectory() as tmp:
                tel = TelemetryReader(
                    capture=lambda: img,
                    display_check=lambda: dict(ready=True),
                    decode_fn=decode_fake,
                    clock=lambda: world.now,
                )
                with ClientRuntime(
                    run_name='flank_loot_test',
                    run_dir=Path(tmp) / 'run',
                    telemetry=tel,
                    input_backend=_Backend(),
                    clock=lambda: world.now,
                    sleep=lambda dt: setattr(world, 'now', world.now + dt),
                ) as rt:
                    with self.assertRaises(RuntimeError):
                        rt.read()
                    rt.read()
                    rec = loot_corpse_by_guid(rt, corpse_guid, auto_loot=True, budget=2.0)
            self.assertEqual(rec['result'], 'success_receipt', rec)
            self.assertEqual(rec['bag_delta'], 1)
            self.assertLessEqual(rec['elapsed_s'], 2.05, rec)
            self.assertGreaterEqual(rec['points_tried'], 2)

        # Complete miss must also stay strictly <= 2.0s while sweeping multiple points
        miss_world = FakeCursorWorld(start_xy=(650, 380), target_xy=(0, 0), gain=(1.6, -1.6))
        img = Image.new('RGB', (16, 16), (10, 10, 10))
        class _MissBackend:
            def send_key(self, *_a):
                pass
            def move_mouse_rel(self, dx, dy):
                miss_world.move_rel(dx, dy)
            def mouse_button(self, *_a):
                pass
            def modifier_held(self):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _im: miss_world.read(),
                clock=lambda: miss_world.now,
            )
            with ClientRuntime(
                run_name='miss_loot_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_MissBackend(),
                clock=lambda: miss_world.now,
                sleep=lambda dt: setattr(miss_world, 'now', miss_world.now + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                miss_rec = loot_corpse_by_guid(rt, '0xF130000235008888', auto_loot=True, budget=2.0)
        self.assertLessEqual(miss_rec['elapsed_s'], 2.05, miss_rec)
        self.assertGreaterEqual(miss_rec['points_tried'], 3, miss_rec)

    def test_patrol_summary_tracks_loot_attempts_succeeded_and_loot_rate(self):
        from unittest.mock import patch
        from wowclient.combat import FightResult
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.patrol import DUSKWOOD_NORTH_LOOP, DUSKWOOD_NORTH_POLYGON, PatrolConfig, run_patrol

        now = [0.0]
        seq = [1]
        kills = [0]
        xp = [1220]
        guids = ('0xF130000235003001', '0xF130000235003002')
        loot_outcomes = iter(['success_receipt', 'corpse_not_found'])
        img = Image.new('RGB', (16, 16), (10, 10, 10))

        def cur_frame():
            seq[0] += 1
            now[0] += 0.05
            has_tgt = kills[0] < 2
            cur_g = guids[kills[0]] if has_tgt else ZERO_GUID
            return make_state(
                seq=seq[0],
                game_ms=100000 + seq[0] * 50,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=DUSKWOOD_NORTH_LOOP[0][0],
                pos_y=DUSKWOOD_NORTH_LOOP[0][1],
                level=23,
                xp=xp[0],
                xp_max=25500,
                health=982,
                max_health=982,
                power=1800,
                target_guid=cur_g,
                target_exists=has_tgt,
                target_attackable=has_tgt,
                target_dead=False,
                target_class=1 if has_tgt else 0,
                target_level=22 if has_tgt else 0,
                target_health=500 if has_tgt else 0,
                target_max_health=500 if has_tgt else 0,
                spell_range=1 if has_tgt else 2,
                frost_armor=True,
                arcane_intellect=True,
                consumables_telemetry=True,
                has_water=True,
                has_food=True,
            )

        def fake_engage(state, guid, **_kw):
            kills[0] += 1
            xp[0] += 126
            after = cur_frame()
            return FightResult(guid=guid, outcome='out_of_combat', xp_gain=126, before=state, after=after)

        def fake_loot(_rt, guid, **_kw):
            return dict(guid=guid, result=next(loot_outcomes), clicked=True)

        class _Backend:
            def send_key(self, *_a):
                pass
            def move_mouse_rel(self, *_a):
                pass
            def mouse_button(self, *_a):
                pass
            def modifier_held(self):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _im: cur_frame(),
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='loot_rate_summary_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_Backend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=DUSKWOOD_NORTH_LOOP,
                    bounds_polygon=DUSKWOOD_NORTH_POLYGON,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    allowed_subzones=None,
                    time_budget_s=1.2,
                    enable_loot=True,
                    loot_budget_s=2.0,
                    target_policy=TargetPolicy(min_level=19, max_level=24, max_health=900),
                )
                with patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                     patch('wowclient.patrol.loot_corpse_by_guid', side_effect=fake_loot):
                    summary = run_patrol(rt, cfg, lease_type=InstantLease)

        self.assertEqual(summary['kills_with_xp'], 2)
        self.assertEqual(summary['loot_attempts'], 2)
        self.assertEqual(summary['loot_succeeded'], 1)
        self.assertAlmostEqual(summary['loot_rate'], 0.5, places=4)

    def test_handle_ambush_defers_retreat_on_two_mob_primary_killed_for_second_mob_decision(self):
        from unittest.mock import patch
        from client_ambush_response import AmbushResponse
        from wowclient.combat import FightResult, handle_ambush
        from wowclient.config import CombatKiteConfig

        g1 = '0xF130000235004001'
        now = [0.0]
        seq = [10]
        retreat_called = [False]

        def cur(combat=True, target_guid=g1):
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=100000 + seq[0] * 50,
                level=23,
                health=880,
                max_health=982,
                power=1400,
                combat=combat,
                target_guid=target_guid,
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=22,
                target_health=500,
                target_max_health=500,
                target_attacking_player=True,
                attacker_guid=target_guid,
                attacker_at=100000 + seq[0] * 50,
                attacker_serial=1,
                spell_range=1,
                spell_learned=True,
            )

        start = cur(combat=True)
        ambush = AmbushResponse(clock=lambda: now[0])

        def fake_engage(st, guid, **_kw):
            after = cur(combat=True, target_guid=ZERO_GUID)
            return FightResult(
                outcome='two_mob_primary_killed',
                guid=guid,
                xp_gain=126,
                before=st,
                after=after,
            )

        def fake_retreat(st, **_kw):
            retreat_called[0] = True
            return dict(after=st)

        with patch('wowclient.combat.engage_single_target', side_effect=fake_engage), \
             patch('wowclient.combat.retreat_with_nova', side_effect=fake_retreat):
            out = handle_ambush(
                start,
                'patrol_between_legs',
                ambush_state=ambush,
                read=lambda: cur(combat=True),
                send=lambda *_: None,
                running=lambda: True,
                multiple=lambda _s, _g: True,
                attacker_count=lambda _s, _g: 2,
                enable_two_mob_kite=True,
                kite_mode=False,
                combat_config=CombatKiteConfig(max_adds_to_fight=2, enable_two_mob_kite=True),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )
        self.assertFalse(retreat_called[0], 'handle_ambush must defer retreat so patrol can decide Mob #2')
        self.assertEqual(out['actions'], ['fight'])
        self.assertEqual(out['fight'].outcome, 'two_mob_primary_killed')
        self.assertFalse(ambush.retreat_used)

    # --- 6. Blind-spot loot points, loot_shown receipt, 40% mana ADD rule, ambush fight_outcome, /logout fallback ---
    def test_loot_blind_spot_points_policy_config_and_loot_window_receipt(self):
        from wowclient.config import BotPolicyConfig, PatrolPolicyConfig
        from wowclient.targeting import DEFAULT_LOOT_SCREEN_POINTS, LOOT_SUCCESS_RESULTS, loot_corpse_by_guid

        # 1) Blind-spot points remain in the early scan after adding wide-body corpse points.
        for pt in ((875, 515), (820, 612), (1095, 612)):
            self.assertIn(pt, DEFAULT_LOOT_SCREEN_POINTS[:13])
        for sx, sy in DEFAULT_LOOT_SCREEN_POINTS:
            self.assertFalse(637 <= sy <= 742, f'loot point {(sx, sy)} overlaps telemetry strip')

        # 2) BotPolicyConfig supports custom loot_screen_points and rejects strip coordinates
        custom_pts = ((875, 515), (820, 612), (1095, 612))
        pol = BotPolicyConfig(patrol=PatrolPolicyConfig(loot_screen_points=custom_pts))
        rt_pol = BotPolicyConfig.from_json(pol.to_json())
        self.assertEqual(rt_pol.patrol.loot_screen_points, custom_pts)
        with self.assertRaises(ValueError):
            PatrolPolicyConfig(loot_screen_points=((960, 670),))

        # 3) Stacked item loot: exact mouseover_guid right-click + loot_shown=True (no bag/money delta) -> success_loot_window
        corpse_guid = '0xF130000235007777'
        target_pt = (875, 515)
        world = FakeCursorWorld(start_xy=(650, 380), target_xy=screen_to_raw_ui(*target_pt), gain=(1.6, -1.6))
        loot_opened = [False]
        img = Image.new('RGB', (16, 16), (10, 10, 10))

        class _Backend:
            def send_key(self, *_a):
                pass
            def move_mouse_rel(self, dx, dy):
                world.move_rel(dx, dy)
            def mouse_button(self, btn, down):
                if btn == 'right' and not down:
                    loot_opened[0] = True
            def modifier_held(self):
                return False

        def decode_fake(_im):
            st = world.read()
            tx, ty = screen_to_raw_ui(*target_pt)
            hovered = abs(world.x - tx) <= 20 and abs(world.y - ty) <= 20
            st.update(
                loot_shown=loot_opened[0],
                mouseover_guid=corpse_guid if hovered else ZERO_GUID,
                mouseover_exists=hovered,
                mouseover_dead=hovered,
            )
            return st

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fake,
                clock=lambda: world.now,
            )
            with ClientRuntime(
                run_name='loot_window_receipt_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_Backend(),
                clock=lambda: world.now,
                sleep=lambda dt: setattr(world, 'now', world.now + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                rec = loot_corpse_by_guid(rt, corpse_guid, candidate_points=custom_pts, auto_loot=True, budget=2.0)
        self.assertEqual(rec['result'], 'success_loot_window', rec)
        self.assertIn(rec['result'], LOOT_SUCCESS_RESULTS)
        self.assertTrue(rec['succeeded'])
        self.assertTrue(rec['loot_window_opened'])
        self.assertEqual(rec['hit_point'], [875, 515])
        self.assertLessEqual(rec['elapsed_s'], 2.05)

    def test_second_mob_engage_min_mana_pct_40_rule(self):
        from wowclient.combat import NovaTracker, decide_second_mob_action
        from wowclient.config import CombatKiteConfig
        from wowclient.rotation import BlinkTracker

        now = 200.0
        cfg = CombatKiteConfig()
        self.assertEqual(cfg.second_mob_engage_min_mana_pct, 25)
        nova_ready = NovaTracker(25.0)
        blink_ready = BlinkTracker(15.5)

        # 1) Mana 38.1% (>= 25%) + safe HP (100%) -> prioritizes double kill (Block 15 regression)!
        st_ok = make_state(level=44, health=1535, max_health=1535, power=1339, max_power=3513, combat=True)
        d_ok = decide_second_mob_action(
            st_ok, remaining_attackers=1, combat_config=cfg,
            nova_tracker=nova_ready, blink_tracker=blink_ready, now=now,
        )
        self.assertEqual(d_ok['decision'], 'kite_kill_second')
        self.assertEqual(d_ok['reason'], 'hp_and_mana_ready')
        self.assertGreaterEqual(d_ok['mana_pct'], 25.0)

        # 2) Mana 20% (< 25%) even with safe HP + Nova/Blink ready -> retreats cleanly with reason='low_mana_pct'
        st_low_mp = make_state(
            level=23, health=750, max_health=1000, power=360, max_power=1800, combat=True,
            target_guid='0xMOB2', target_exists=True, target_attackable=True, target_dead=False,
            target_health=450, target_max_health=500,
        )
        d_low = decide_second_mob_action(
            st_low_mp, remaining_attackers=1, combat_config=cfg,
            nova_tracker=nova_ready, blink_tracker=blink_ready, now=now,
        )
        self.assertEqual(d_low['decision'], 'safe_retreat')
        self.assertEqual(d_low['reason'], 'low_mana_pct')
        self.assertLess(d_low['mana_pct'], 25.0)

        # 3) Mana 20% (< 25%) BUT Mob #2 already in execute range (25% HP) -> still commits execute kill!
        st_exec = dict(st_low_mp, power=360, target_health=125)
        d_exec = decide_second_mob_action(
            st_exec, remaining_attackers=1, combat_config=cfg,
            nova_tracker=nova_ready, blink_tracker=blink_ready, now=now,
        )
        self.assertEqual(d_exec['decision'], 'kite_kill_second')
        self.assertEqual(d_exec['reason'], 'target_in_execute_range')

    def test_patrol_ambush_incident_logs_fight_outcome_and_counts_loot_window(self):
        from unittest.mock import patch
        from wowclient.combat import FightResult
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.patrol import DUSKWOOD_NORTH_LOOP, DUSKWOOD_NORTH_POLYGON, PatrolConfig, run_patrol

        now = [0.0]
        seq = [1]
        combat_flag = [True]
        xp = [9675]
        img = Image.new('RGB', (16, 16), (10, 10, 10))

        def cur_frame():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=100000 + seq[0] * 50,
                map_id=0,
                zone_hash=HASH_ZONE_DUSKWOOD,
                pos_x=DUSKWOOD_NORTH_LOOP[0][0],
                pos_y=DUSKWOOD_NORTH_LOOP[0][1],
                level=23,
                xp=xp[0],
                xp_max=25500,
                health=982,
                max_health=982,
                power=1800,
                max_power=1800,
                combat=combat_flag[0],
                frost_armor=True,
                arcane_intellect=True,
                consumables_telemetry=True,
                has_water=True,
                has_food=True,
            )

        def fake_ambush(st, origin, **_kw):
            combat_flag[0] = False
            xp[0] += 126
            after = cur_frame()
            fight = FightResult(
                guid='0xF130000235004444',
                outcome='out_of_combat',
                xp_gain=126,
                before=st,
                after=after,
            )
            return dict(state=after, actions=['fight'], decision='counterattack_killed', origin=origin, fight=fight)

        def fake_loot(_rt, guid, **_kw):
            return dict(
                guid=guid,
                result='success_loot_window',
                succeeded=True,
                clicked=True,
                hit_point=[820, 612],
            )

        class _NoopBackend:
            def send_key(self, *_a):
                pass
            def move_mouse_rel(self, *_a):
                pass
            def mouse_button(self, *_a):
                pass
            def modifier_held(self):
                return False
            def type_text(self, *_a, **_kw):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=lambda: img,
                display_check=lambda: dict(ready=True),
                decode_fn=lambda _im: cur_frame(),
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='ambush_outcome_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_NoopBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with self.assertRaises(RuntimeError):
                    rt.read()
                rt.read()
                cfg = PatrolConfig(
                    waypoints=DUSKWOOD_NORTH_LOOP,
                    bounds_polygon=DUSKWOOD_NORTH_POLYGON,
                    zone_hash=HASH_ZONE_DUSKWOOD,
                    allowed_subzones=None,
                    time_budget_s=0.8,
                    enable_loot=True,
                    auto_loot=True,
                    loot_budget_s=2.0,
                )
                with patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush), \
                     patch('wowclient.patrol.loot_corpse_by_guid', side_effect=fake_loot):
                    summary = run_patrol(rt, cfg, lease_type=InstantLease)

        ambush_inc = [inc for inc in summary['incidents'] if inc.get('kind') == 'ambush']
        self.assertGreaterEqual(len(ambush_inc), 1)
        self.assertEqual(ambush_inc[0]['fight_outcome'], 'out_of_combat')
        self.assertEqual(summary['loot_succeeded'], 1)
        self.assertEqual(summary['loot_hit_points'].get('820,612'), 1)
        self.assertEqual(summary['loot_results'].get('success_loot_window'), 1)

    def test_logout_via_menu_falls_back_to_chat_logout_on_menu_button_budget_exhausted(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from wowclient.recovery import logout_via_menu

        now = [0.0]
        seq = [0]
        chat_cmds = []
        logged_out = [False]
        world_img = Image.new('RGB', (16, 16), (10, 10, 10))
        ref_img = Image.new('RGB', (16, 16), (200, 200, 200))

        class _NoopBackend:
            def send_key(self, *_a):
                pass
            def move_mouse_rel(self, *_a):
                pass
            def mouse_button(self, *_a):
                pass
            def modifier_held(self):
                return False
            def type_text(self, *_a, **_kw):
                pass

        def capture_fn():
            return ref_img if logged_out[0] else world_img

        def decode_fn(im):
            if im is ref_img:
                raise ValueError('telemetry strip absent on char select')
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=100000 + seq[0] * 50,
                combat=False,
                dead=False,
                speed=0.0,
                casting=False,
                chat_open=False,
                game_menu=False,
                loot_shown=False,
            )

        def fake_aim_and_click(*_a, **_kw):
            return SimpleNamespace(ok=False, clicked=False, reason='budget_exhausted', state=decode_fn(world_img), trace=[])

        def fake_send_chat(rt, cmd, **_kw):
            chat_cmds.append(cmd)
            logged_out[0] = True
            return dict(ok=True, reason='sent', state=rt.latest)

        with tempfile.TemporaryDirectory() as tmp:
            tel = TelemetryReader(
                capture=capture_fn,
                display_check=lambda: dict(ready=True),
                decode_fn=decode_fn,
                clock=lambda: now[0],
            )
            with ClientRuntime(
                run_name='logout_chat_fallback_test',
                run_dir=Path(tmp) / 'run',
                telemetry=tel,
                input_backend=_NoopBackend(),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            ) as rt:
                with patch('wowclient.recovery.aim_and_click', side_effect=fake_aim_and_click), \
                     patch('wowclient.town.send_chat_command', side_effect=fake_send_chat), \
                     patch('wowclient.recovery.selection_screen_matches', side_effect=lambda im, ref: im is ref):
                    rec = logout_via_menu(rt, selection_reference=ref_img, confirm_timeout=5.0)

        self.assertEqual(chat_cmds, ['/logout'])
        self.assertEqual(rec['result'], 'character_selection_confirmed', rec)
        self.assertTrue(rec['submitted'])
        self.assertEqual(rec['logout_fallback'], 'chat_logout')
        self.assertEqual(rec['menu_button_error'], 'menu_button_budget_exhausted')

    def test_aim_ui_point_skips_early_focus_inside_avoid_y_band_and_escalates_zero_motion(self):
        from wowclient.cursor import aim_ui_point

        pos = [206.0, 294.0]  # Starts inside avoid_y_band (286..318)
        seq = [1]
        now = [0.0]
        moves = []

        def read():
            seq[0] += 1
            now[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=10000 + seq[0] * 50,
                ui_cursor_x=int(round(pos[0])),
                ui_cursor_y=int(round(pos[1])),
                mouse_focus_hash=26794 if 283.0 <= pos[1] <= 298.0 else 24312,
            )

        def move_rel(dx, dy):
            moves.append((dx, dy))
            # Simulate Windows pointer deadzone: |dy| < 4 produces zero UI displacement.
            if abs(dx) >= 4:
                pos[0] += dx * 0.75
            if abs(dy) >= 4:
                pos[1] -= dy * 0.75

        res = aim_ui_point(
            (205.89, 285.15),
            read=read,
            move_rel=move_rel,
            active=lambda: True,
            focus_check=lambda s: s.get('mouse_focus_hash') == 26794,
            avoid_y_band=(286.0, 318.0),
            tolerance=3.5,
            max_steps=16,
            budget=5.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertTrue(res.ok, res)
        self.assertLess(res.state['ui_cursor_y'], 286.0)
        # Verify exponential escalation broke through the <4 deadzone without cursor_unresponsive.
        self.assertTrue(any(abs(dy) >= 4 for _, dy in moves), moves)

    def test_aim_and_click_confirm_strip_nudge_directs_toward_below_strip_target(self):
        from wowclient.cursor import aim_and_click

        seq = [1]
        now = [0.0]
        reads = [0]
        nudges = []
        clicked = []

        def read():
            reads[0] += 1
            seq[0] += 1
            now[0] += 0.05
            # Second read (confirm frame) simulates brief strip occlusion.
            if reads[0] == 2:
                raise RuntimeError('capture interrupted')
            return make_state(
                seq=seq[0],
                game_ms=20000 + seq[0] * 50,
                ui_cursor_x=206,
                ui_cursor_y=285,
                mouse_focus_hash=26794,
            )

        res = aim_and_click(
            (205.89, 285.15),
            read=read,
            move_rel=lambda dx, dy: None,
            click=lambda: clicked.append(True),
            active=lambda: True,
            focus_check=lambda s: s.get('mouse_focus_hash') == 26794,
            strip_nudge=lambda dx, dy: nudges.append((dx, dy)),
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(clicked, [True])
        self.assertEqual(nudges, [(0, 40)])

    def test_train_at_mage_trainer_retries_transient_train_button_focus_loss(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from client_live_state import name_hash
        import wowclient.town as town_mod

        sim = {'money': 10000, 'seq': 1, 'train_attempts': 0, 'trained_once': False}

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)
                self.latest = make_state(seq=1, money=sim['money'])

            def phase(self, _name):
                pass

            def clock(self):
                return float(sim['seq']) * 0.1

            def sleep(self, _dt):
                pass

            def read(self, allow_ui_open=True):
                sim['seq'] += 1
                self.latest = make_state(seq=sim['seq'], money=sim['money'])
                return self.latest

        def fake_click(runtime, target_xy, button_name, **kwargs):
            st = runtime.read()
            base = dict(
                button_name=button_name,
                expected_hash=name_hash(button_name),
                observed_hash=name_hash(button_name),
                cursor=[205, 285],
                target_raw=[205.89, 285.15],
                steps=2,
                state=st,
            )
            if button_name == 'ClassTrainerSkill2':
                return dict(base, ok=not sim['trained_once'], reason='clicked' if not sim['trained_once'] else 'focus_mismatch_at_target', clicked=not sim['trained_once'])
            if button_name == 'ClassTrainerTrainButton':
                sim['train_attempts'] += 1
                if sim['train_attempts'] == 1:
                    return dict(base, ok=False, reason='focus_lost_before_click', clicked=False, observed_hash=24312)
                if not sim['trained_once']:
                    sim['trained_once'] = True
                    sim['money'] -= 3800
                return dict(base, ok=True, reason='clicked', clicked=True)
            return dict(base, ok=True, reason='clicked', clicked=True)

        with patch.object(town_mod, 'interact_with_target_npc', side_effect=lambda rt, npc, **kw: dict(ok=True, reason='interacted', npc_name=npc, state=rt.read())), \
             patch.object(town_mod, 'send_chat_command', side_effect=lambda rt, txt, **kw: dict(ok=True, reason='sent', state=rt.read())), \
             patch.object(town_mod, 'click_named_button', side_effect=fake_click):
            rec = town_mod.train_at_mage_trainer(_FakeRT(), max_trains=5, train_interval_s=1.35)

        self.assertEqual(rec['result'], 'trained')
        self.assertEqual(rec['spells_trained'], 1)
        self.assertEqual(rec['total_spent'], 3800)
        self.assertEqual(rec['trained'][0]['button_cursor'], [205, 285])
        self.assertEqual(rec['trained'][0]['button_steps'], 2)

    def test_frost_talent_tree_validation_json_roundtrip_and_dbc_decode(self):
        from wowclient.talents import (
            FROST_LEVELING_TALENT_TREE,
            TalentAllocationStep,
            TalentTreePlan,
            decode_character_talents,
            total_talent_points_for_level,
        )

        # Full Lv10-Lv80 Frost leveling tree must spend exactly 71 valid points
        self.assertEqual(FROST_LEVELING_TALENT_TREE.validate(), 71)
        self.assertEqual(FROST_LEVELING_TALENT_TREE.total_planned_points(), 71)
        self.assertEqual(total_talent_points_for_level(9), 0)
        self.assertEqual(total_talent_points_for_level(10), 1)
        self.assertEqual(total_talent_points_for_level(24), 15)
        self.assertEqual(total_talent_points_for_level(80), 71)

        # JSON save/load round-trip
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'frost_plan.json'
            FROST_LEVELING_TALENT_TREE.save_to_file(p)
            loaded = TalentTreePlan.load_from_file(p)
        self.assertEqual(loaded, FROST_LEVELING_TALENT_TREE)

        # Reject invalid tier order (Arctic Reach row=3 requires 15 pts)
        bad_tier = TalentTreePlan(
            name='bad-tier', class_name='Mage', spec='Frost', description='',
            steps=(TalentAllocationStep('Arctic Reach', 1, 3),),
        )
        with self.assertRaises(ValueError):
            bad_tier.validate()

        # Reject missing prerequisite (Ice Barrier requires Cold Snap)
        bad_prereq = TalentTreePlan(
            name='bad-prereq', class_name='Mage', spec='Frost', description='',
            steps=(
                TalentAllocationStep('Improved Frostbolt', 5, 3),
                TalentAllocationStep('Frostbite', 3, 3),
                TalentAllocationStep('Ice Floes', 3, 3),
                TalentAllocationStep('Ice Shards', 3, 3),
                TalentAllocationStep('Frost Warding', 2, 3),
                TalentAllocationStep('Precision', 3, 3),
                TalentAllocationStep('Permafrost', 3, 3),
                TalentAllocationStep('Piercing Ice', 3, 3),
                TalentAllocationStep('Icy Veins', 1, 3),
                TalentAllocationStep('Improved Blizzard', 3, 3),
                TalentAllocationStep('Arctic Reach', 1, 3),
                TalentAllocationStep('Ice Barrier', 1, 3),
            ),
        )
        with self.assertRaises(ValueError):
            bad_prereq.validate()

        # Exact DB decode for Probehuman Lv24: 4 rows = 5 + 3 + 2 + 1 = 11 spent, 4 unspent!
        dec = decode_character_talents([12472, 12497, 16766, 29439], level=24)
        self.assertEqual(dec['spent_points'], 11)
        self.assertEqual(dec['total_points'], 15)
        self.assertEqual(dec['unspent_points'], 4)
        self.assertEqual(dec['ranks'], {
            'Improved Frostbolt': 5,
            'Frostbite': 3,
            'Precision': 2,
            'Icy Veins': 1,
        })
        self.assertEqual(dec['unknown_spell_ids'], [])

    def test_compute_next_talent_allocations_lv24_and_tier4_unlock(self):
        from wowclient.talents import compute_next_talent_allocations

        # Lv24 with 11 spent (ImpFB 5 + Frostbite 3 + Precision 2 + Icy Veins 1)
        # -> exact 4 remaining points: Precision 3/3 (Lv21) + Piercing Ice 3/3 (Lv22-24)
        alloc24 = compute_next_talent_allocations(
            current_spell_ids=[12472, 12497, 16766, 29439],
            level=24,
        )
        self.assertEqual(len(alloc24), 4)
        self.assertEqual(
            [(a['talent_name'], a['from_rank'], a['to_rank'], a['expected_spell_id']) for a in alloc24],
            [
                ('Precision', 2, 3, 29440),
                ('Piercing Ice', 0, 1, 11151),
                ('Piercing Ice', 1, 2, 12952),
                ('Piercing Ice', 2, 3, 12953),
            ],
        )

        # max_points bounds batch size
        alloc_cap = compute_next_talent_allocations(
            current_spell_ids=[12472, 12497, 16766, 29439],
            level=24,
            max_points=2,
        )
        self.assertEqual(len(alloc_cap), 2)
        self.assertEqual([a['talent_name'] for a in alloc_cap], ['Precision', 'Piercing Ice'])

        # Lv25-26 after Precision 3/3 + Piercing Ice 3/3 prioritizes Permafrost.
        alloc26 = compute_next_talent_allocations(
            current_spell_ids=[12472, 12497, 16766, 29440, 12953],
            level=26,
        )
        self.assertEqual(
            [(a['talent_name'], a['to_rank'], a['button_name']) for a in alloc26],
            [
                ('Permafrost', 1, 'PlayerTalentFrameTalent7'),
                ('Permafrost', 2, 'PlayerTalentFrameTalent7'),
            ],
        )

    def test_apply_talents_live_driver_dry_run_apply_and_combat_abort(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from wowclient import talents as tal_mod
        from wowclient.constants import VK_N

        pressed = []
        clicked = []
        sim = {'seq': 1, 'combat': False}

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = SimpleNamespace(
                    capture=lambda *_a, **_k: None,
                )
                self.telemetry = SimpleNamespace(capture=lambda: None)
                self.latest = make_state(seq=1, level=24, combat=False)

            def tap_key(self, vk, **_kw):
                pressed.append(vk)

            def phase(self, _name):
                pass

            def clock(self):
                return float(sim['seq']) * 0.1

            def sleep(self, _dt):
                pass

            def read(self, allow_ui_open=True):
                sim['seq'] += 1
                self.latest = make_state(seq=sim['seq'], level=24, combat=sim['combat'])
                return self.latest

        rt = _FakeRT()
        # 1) Dry-run touches zero inputs
        dry = tal_mod.apply_talents(
            rt,
            current_spell_ids=[12472, 12497, 16766, 29439],
            dry_run=True,
        )
        self.assertEqual(dry['result'], 'dry_run_ok')
        self.assertEqual(dry['planned_count'], 4)
        self.assertEqual(pressed, [])

        # 2) Live apply presses N, selects Tab3, clicks Talent6 once + Talent7 3x, closes via CloseButton
        def fake_click(runtime, pt, bname, **kw):
            clicked.append(bname)
            return dict(
                ok=True, reason='clicked', button_name=bname,
                expected_hash=name_hash(bname), observed_hash=name_hash(bname),
                cursor=[100, 200], state=runtime.read(),
            )

        with patch.object(tal_mod, 'click_named_button', side_effect=fake_click), \
             patch.object(tal_mod, 'send_chat_command', return_value=dict(ok=True, reason='sent')):
            res = tal_mod.apply_talents(
                rt,
                current_spell_ids=[12472, 12497, 16766, 29439],
            )
        self.assertEqual(res['result'], 'applied')
        self.assertEqual(res['applied_count'], 4)
        self.assertEqual(pressed, [VK_N])
        self.assertEqual(clicked, [
            'PlayerTalentFrameTab3',
            'PlayerTalentFrameTalent6',
            'PlayerTalentFrameTalent8',
            'PlayerTalentFrameTalent8',
            'PlayerTalentFrameTalent8',
            'PlayerTalentFrameCloseButton',
        ])

        # 3) Combat abort refuses immediately
        sim['combat'] = True
        aborted = tal_mod.apply_talents(rt, current_spell_ids=[12472, 12497, 16766, 29439])
        self.assertEqual(aborted['result'], 'dead_or_combat')

    def test_flight_master_profiles_taximask_and_unlock_driver(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from wowclient import town as town_mod
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.navigation import wetlands_menethil_bounds

        self.assertIn('menethil', town_mod.list_flight_master_profiles())
        spec = town_mod.get_flight_master_profile('menethil')
        self.assertEqual(spec.npc_name, 'Shellei Brondir')
        self.assertEqual(spec.taxi_node_id, 7)
        for wp in spec.approach_route:
            self.assertTrue(wetlands_menethil_bounds(make_state(map_id=0, zone_hash=HASH_ZONE_WETLANDS, pos_x=wp[0], pos_y=wp[1])))

        # Taximask bit verification: Stormwind=2 (bit 1=2), Sentinel Hill=4 (bit 3=8) => 10; Menethil=7 (bit 6=64) => 74
        self.assertTrue(town_mod.taxi_node_is_unlocked('10 0 0 8 0 0', 2))
        self.assertTrue(town_mod.taxi_node_is_unlocked('10 0 0 8 0 0', 4))
        self.assertFalse(town_mod.taxi_node_is_unlocked('10 0 0 8 0 0', 7))
        self.assertTrue(town_mod.taxi_node_is_unlocked('74 0 0 8 0 0', 7))

        # Live unlock flow verifies TaxiCloseButton without Esc
        sim = {'seq': 1}
        clicked = []

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)
                self.latest = make_state(seq=1, zone_hash=HASH_ZONE_WETLANDS)

            def phase(self, _name):
                pass

            def clock(self):
                return float(sim['seq']) * 0.1

            def sleep(self, _dt):
                pass

            def read(self, allow_ui_open=True):
                sim['seq'] += 1
                self.latest = make_state(seq=sim['seq'], zone_hash=HASH_ZONE_WETLANDS)
                return self.latest

        def fake_click(runtime, pt, bname, **kw):
            clicked.append(bname)
            return dict(
                ok=(bname == 'TaxiCloseButton'),
                reason='clicked' if bname == 'TaxiCloseButton' else 'focus_mismatch',
                button_name=bname,
                expected_hash=name_hash(bname),
                observed_hash=name_hash(bname),
                state=runtime.read(),
            )

        with patch.object(town_mod, 'interact_with_target_npc', return_value=dict(ok=True, reason='interacted', state=make_state(seq=2))), \
             patch.object(town_mod, 'send_chat_command', return_value=dict(ok=True, reason='sent')), \
             patch.object(town_mod, 'click_named_button', side_effect=fake_click):
            rec = town_mod.unlock_flight_master(_FakeRT(), node='menethil')
        self.assertEqual(rec['result'], 'unlocked')
        self.assertTrue(rec['taxi_frame_verified'])
        self.assertEqual(rec['taxi_node_id'], 7)
        self.assertEqual(clicked, ['TaxiCloseButton'])

    def test_menethil_innkeeper_profile_registered_in_wetlands_bounds(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.navigation import wetlands_menethil_bounds
        from wowclient.town import get_innkeeper_profile, list_innkeeper_profiles

        self.assertIn('menethil', list_innkeeper_profiles())
        spec = get_innkeeper_profile('menethil')
        self.assertEqual(spec.npc_name, 'Innkeeper Helbrek')
        self.assertEqual(spec.inn_name, 'Deepwater Tavern')
        self.assertEqual(spec.zone, 'wetlands')
        for wp in (*spec.outdoor_approach, *spec.indoor_approach, *spec.walk_out, spec.stand_xy):
            self.assertTrue(
                wetlands_menethil_bounds(make_state(map_id=0, zone_hash=HASH_ZONE_WETLANDS, pos_x=wp[0], pos_y=wp[1])),
                f'Menethil waypoint {wp} out of town bounds',
            )

    def test_wetlands_greenbelt_route_bounds_hazards_and_cli_wiring(self):
        from wowclient.cli import _build_patrol_spec, build_parser
        from wowclient.constants import (
            HASH_BLUEGILL_MUCKDWELLER,
            HASH_MOTTLED_RAZORMAW,
            HASH_MOTTLED_SCYTHECLAW,
            HASH_SARLTOOTH,
            HASH_SLUDGINN,
            HASH_ZONE_WETLANDS,
            WETLANDS_WALK_Y_RATE,
            WETLANDS_XY_RATIO,
            zone_xy_ratio,
            zone_yd_scale,
        )
        from wowclient.navigation import (
            wetlands_greenbelt_escape_bounds,
            wetlands_greenbelt_escape_heading,
        )
        from wowclient.patrol import WETLANDS_GREENBELT_LOOP

        self.assertEqual(HASH_ZONE_WETLANDS, name_hash('Wetlands'))
        self.assertAlmostEqual(zone_xy_ratio(HASH_ZONE_WETLANDS), WETLANDS_XY_RATIO, places=4)
        self.assertAlmostEqual(zone_yd_scale(HASH_ZONE_WETLANDS), 2756.25, places=2)

        # Every patrol waypoint must be strictly inside dry-land greenbelt bounds and not hard danger
        for idx, (wx, wy) in enumerate(WETLANDS_GREENBELT_LOOP):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WETLANDS, pos_x=wx, pos_y=wy)
            self.assertTrue(wetlands_greenbelt_escape_bounds(st), f'P{idx} ({wx},{wy}) out of bounds')
            self.assertFalse(wetlands_greenbelt_escape_bounds.hard_danger_fn(st), f'P{idx} in hard danger')
            h = wetlands_greenbelt_escape_heading(st)
            self.assertTrue(0.0 <= h < math.tau)

        # Known Wetlands hazards must be strictly outside bounds & marked hard danger
        hazards = (
            ('west_water_croc', 0.2127, 0.5811),
            ('nw_fen_dweller_pond', 0.2275, 0.4511),
            ('north_murloc_marsh', 0.2549, 0.4001),
            ('north_mirelow_rare', 0.2684, 0.3917),
            ('east_scytheclaw_lv26', 0.3058, 0.4873),
            ('east_dragonmaw_camp', 0.4200, 0.4800),
            ('south_sludginn_rare', 0.1260, 0.6750),
        )
        for label, hx, hy in hazards:
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WETLANDS, pos_x=hx, pos_y=hy)
            self.assertFalse(wetlands_greenbelt_escape_bounds(st), f'{label} should be out of bounds')
            self.assertTrue(wetlands_greenbelt_escape_bounds.hard_danger_fn(st), f'{label} should be hard danger')

        # Patrol profile & CLI parser wiring
        cfg, esc_h, esc_b, bar = _build_patrol_spec('wetlands-greenbelt')
        self.assertEqual(cfg.zone_hash, HASH_ZONE_WETLANDS)
        self.assertEqual(cfg.target_policy.min_level, 21)
        self.assertEqual(cfg.target_policy.max_level, 25)
        self.assertTrue(bar.prefer_frostbolt)
        self.assertAlmostEqual(cfg.walk_y_rate, WETLANDS_WALK_Y_RATE, places=5)
        for h in (HASH_MOTTLED_SCYTHECLAW, HASH_MOTTLED_RAZORMAW, HASH_SARLTOOTH, HASH_SLUDGINN, HASH_BLUEGILL_MUCKDWELLER):
            self.assertIn(h, cfg.target_policy.excluded_name_hashes)
        self.assertIs(esc_b, wetlands_greenbelt_escape_bounds)
        self.assertIs(esc_h, wetlands_greenbelt_escape_heading)

        parser = build_parser()
        a_tal = parser.parse_args(['apply-talents', '--dry-run', '--offline-level', '24'])
        self.assertTrue(a_tal.dry_run)
        a_fm = parser.parse_args(['unlock-flight-master', '--node', 'menethil'])
        self.assertEqual(a_fm.node, 'menethil')
        a_inn = parser.parse_args(['bind-hearthstone', '--inn', 'menethil'])
        self.assertEqual(a_inn.inn, 'menethil')
        a_pat = parser.parse_args(['patrol', '--profile', 'wetlands-greenbelt'])
        self.assertEqual(a_pat.profile, 'wetlands-greenbelt')


class ConfigurableLevelDeltaAndCounterattackHpTests(unittest.TestCase):
    def test_estimated_ordinary_mob_max_hp_scales_smoothly_lv1_to_lv80(self):
        from wowclient.config import estimated_ordinary_mob_max_hp, resolve_counterattack_max_hp

        self.assertGreaterEqual(estimated_ordinary_mob_max_hp(24), 820)
        self.assertGreaterEqual(estimated_ordinary_mob_max_hp(30), 1150)
        self.assertGreaterEqual(estimated_ordinary_mob_max_hp(40), 1800)
        prev = 0
        for lvl in range(1, 81):
            cur = estimated_ordinary_mob_max_hp(lvl)
            self.assertGreater(cur, prev, f'HP cap must increase monotonically at Lv{lvl}')
            prev = cur
        # Automatic resolution inherits max(target_max_hp, scaled) when counterattack_max_hp is None.
        self.assertEqual(resolve_counterattack_max_hp(24, target_max_hp=820), estimated_ordinary_mob_max_hp(24))
        self.assertEqual(resolve_counterattack_max_hp(24, target_max_hp=950), 950)
        self.assertEqual(resolve_counterattack_max_hp(24, max_hp_cap=700, target_max_hp=950), 700)

    def test_wetlands_650_to_780hp_ordinary_ambush_counterattacks_and_refuses_elites_and_plus3(self):
        from unittest import mock
        from wowclient.combat import (
            acquire_wilderness_attacker,
            handle_ambush,
            wilderness_actionable_attacker,
            wilderness_counterattack_target,
        )
        from wowclient.config import BotPolicyConfig, CombatKiteConfig

        # Real Wetlands Lv22..26 ordinary mobs (574..780 HP) MUST counterattack, not flee as >550 HP!
        for mob_lvl, mob_hp in ((22, 574), (23, 618), (24, 665), (25, 713), (26, 780)):
            st = make_state(
                level=24,
                combat=True,
                health=998,
                max_health=998,
                power=1800,
                target_guid='0xF1300003FD006876',
                attacker_guid='0xF1300003FD006876',
                attacker_at=1000,
                attacker_serial=5,
                target_attacking_player=True,
                target_exists=True,
                target_attackable=True,
                target_dead=False,
                target_class=1,
                target_level=mob_lvl,
                target_health=mob_hp,
                target_max_health=mob_hp,
                spell_range=1,
                spell_learned=True,
            )
            self.assertTrue(wilderness_counterattack_target(st), (mob_lvl, mob_hp))
            self.assertEqual(
                wilderness_actionable_attacker(st, lambda _s, _g: False),
                '0xF1300003FD006876',
            )

        # Acquire binds a Lv25 713 HP Wetlands ambusher cleanly instead of returning attacker_not_eligible.
        now = [0.0]
        lv25_ambush = make_state(
            sequence=1,
            game_ms=1000,
            level=24,
            combat=True,
            health=960,
            max_health=998,
            power=1800,
            target_guid='0xF1300003FD006876',
            attacker_guid='0xF1300003FD006876',
            attacker_at=1000,
            attacker_serial=5,
            target_attacking_player=True,
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_class=1,
            target_level=25,
            target_health=713,
            target_max_health=713,
            spell_range=1,
            spell_learned=True,
        )
        _st, bound, reason = acquire_wilderness_attacker(
            lv25_ambush,
            read=lambda: lv25_ambush,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound, '0xF1300003FD006876')
        self.assertEqual(reason, 'attacker_bound')

        # Elite (target_class != 1), Boss/huge HP, and +3 overlevel (Lv27 vs Lv24) are still strictly refused!
        for bad_name, overrides in (
            ('elite_class2', dict(target_class=2, target_level=24, target_health=665, target_max_health=665)),
            ('rare_elite_class3', dict(target_class=3, target_level=24, target_health=665, target_max_health=665)),
            ('world_boss_class4', dict(target_class=4, target_level=24, target_health=665, target_max_health=665)),
            ('overlevel_plus3', dict(target_class=1, target_level=27, target_health=750, target_max_health=750)),
            ('high_hp_boss', dict(target_class=1, target_level=25, target_health=2400, target_max_health=2400)),
        ):
            bad_st = dict(lv25_ambush, **overrides)
            self.assertFalse(wilderness_counterattack_target(bad_st, target_max_hp=820), bad_name)

        # Explicit counterattack_max_hp override in CombatKiteConfig is respected end-to-end in handle_ambush.
        strict_cfg = BotPolicyConfig(combat=CombatKiteConfig(max_target_level_delta=1, counterattack_max_hp=650))
        self.assertFalse(wilderness_counterattack_target(lv25_ambush, combat_config=strict_cfg.combat))
        lv26_st = dict(lv25_ambush, target_level=26, target_health=600, target_max_health=600)
        self.assertFalse(wilderness_counterattack_target(lv26_st, combat_config=strict_cfg.combat))
        self.assertTrue(wilderness_counterattack_target(lv26_st, max_level_delta=2, max_hp_cap=780))

        # Full handle_ambush on Lv25 713 HP Wetlands mob chooses counterattack (never attacker_not_eligible).
        ambush_state = AmbushResponse()
        seq = [1]
        combat_flag = [True]

        def _read():
            seq[0] += 1
            return dict(lv25_ambush, sequence=seq[0], game_ms=1000 + seq[0] * 50, combat=combat_flag[0])

        def _fake_engage(*_a, **_kw):
            from types import SimpleNamespace
            combat_flag[0] = False
            return SimpleNamespace(
                guid='0xF1300003FD006876',
                outcome='out_of_combat',
                xp_gain=173,
                after=dict(lv25_ambush, sequence=seq[0] + 1, combat=False, target_dead=True, xp=5243),
            )

        with mock.patch('wowclient.combat.engage_single_target', side_effect=_fake_engage):
            out = handle_ambush(
                lv25_ambush,
                'wetlands_test',
                ambush_state=ambush_state,
                read=_read,
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                combat_config=CombatKiteConfig(),
                target_max_hp=820,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )
        self.assertEqual(out['actions'], ['fight'])
        self.assertNotEqual(out.get('decision'), 'attacker_not_eligible')

    def test_policy_config_json_roundtrip_and_cli_max_level_delta_and_wetlands_hp_calibration(self):
        from wowclient.cli import _build_patrol_spec, _resolve_policy_config_from_args, build_parser
        from wowclient.config import BotPolicyConfig, CombatKiteConfig

        # 1. BotPolicyConfig JSON round-trip (default None + explicit int)
        default_cfg = BotPolicyConfig()
        self.assertEqual(default_cfg.combat.max_target_level_delta, 2)
        self.assertEqual(default_cfg.max_target_level_delta, 2)
        self.assertIsNone(default_cfg.combat.counterattack_max_hp)
        self.assertIsNone(default_cfg.counterattack_max_hp)
        rt_default = BotPolicyConfig.from_json(default_cfg.to_json())
        self.assertEqual(rt_default.combat.max_target_level_delta, 2)
        self.assertIsNone(rt_default.combat.counterattack_max_hp)

        custom_cfg = BotPolicyConfig(combat=CombatKiteConfig(max_target_level_delta=3, counterattack_max_hp=950))
        rt_custom = BotPolicyConfig.from_json(custom_cfg.to_json())
        self.assertEqual(rt_custom.combat.max_target_level_delta, 3)
        self.assertEqual(rt_custom.combat.counterattack_max_hp, 950)

        # Flat dict override support
        flat_cfg = BotPolicyConfig.from_dict({'max_target_level_delta': 1, 'counterattack_max_hp': 880})
        self.assertEqual(flat_cfg.combat.max_target_level_delta, 1)
        self.assertEqual(flat_cfg.combat.counterattack_max_hp, 880)

        # 2. CLI --max-level-delta and --counterattack-max-hp parsing & resolution
        parser = build_parser()
        args_pat = parser.parse_args([
            'patrol', '--profile', 'wetlands-greenbelt',
            '--max-level-delta', '3', '--counterattack-max-hp', '920',
        ])
        pol = _resolve_policy_config_from_args(args_pat)
        self.assertEqual(pol.combat.max_target_level_delta, 3)
        self.assertEqual(pol.combat.counterattack_max_hp, 920)

        args_auto = parser.parse_args(['auto', '--profile', 'wetlands-greenbelt', '--max-level-delta', '1'])
        pol_auto = _resolve_policy_config_from_args(args_auto)
        self.assertEqual(pol_auto.combat.max_target_level_delta, 1)

        # 3. Wetlands greenbelt default max_target_hp calibrated to >= 820 (820) and delta propagated to TargetPolicy
        cfg, _, _, _ = _build_patrol_spec('wetlands-greenbelt', policy_config=pol)
        self.assertEqual(cfg.target_policy.max_health, 820)
        self.assertEqual(cfg.target_policy.max_target_level_delta, 3)
        self.assertEqual(cfg.policy_config.combat.max_target_level_delta, 3)
        self.assertEqual(cfg.policy_config.combat.counterattack_max_hp, 920)


class WetlandsSeg2CombatAndRouteFixesTests(unittest.TestCase):
    def test_dead_mob_guid_purged_and_chains_second_mob_kite_for_target_lost_and_target_dead(self):
        from unittest.mock import patch
        from wowclient.combat import FightResult
        from wowclient.config import BotPolicyConfig, CombatKiteConfig
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.navigation import wetlands_greenbelt_escape_bounds
        from wowclient.patrol import (
            WETLANDS_GREENBELT_BOX,
            WETLANDS_GREENBELT_EXCLUSIONS,
            WETLANDS_GREENBELT_LOOP,
            WETLANDS_GREENBELT_POLYGON,
            PatrolConfig,
            run_patrol,
        )

        # Case A: res.outcome == 'target_lost_in_combat' with res.xp_gain > 0
        # Case B: res.outcome == 'out_of_combat' with res.xp_gain == 0 but after['target_dead'] == True
        for label, outcome, xp_gain, target_dead in (
            ('target_lost_in_combat_with_xp', 'target_lost_in_combat', 150, False),
            ('target_dead_without_xp_event', 'out_of_combat', 0, True),
        ):
            p_now = [100.0]
            seq = [1]
            ambush_calls = []
            removed_guids = []

            class _DeadGuidRT:
                def __init__(self):
                    self.running = True
                    self.latest = None
                    self.last_gain = None
                    self.attackers = {}
                    self.max_power_seen = 1900

                def clock(self):
                    return p_now[0]

                def sleep(self, dt):
                    p_now[0] += dt

                def send_key(self, *_a):
                    pass

                def tap_key(self, *_a, **_kw):
                    pass

                def clear_attackers(self):
                    self.attackers.clear()

                def remove_attacker(self, g):
                    removed_guids.append(g)
                    self.attackers.pop(g, None)

                def attacker_count(self, state, _known):
                    ids = set(self.attackers.keys())
                    att = state.get('attacker_guid')
                    if att and att != ZERO_GUID:
                        ids.add(att)
                    return len(ids)

                def multiple_attackers(self, state, known):
                    return self.attacker_count(state, known) >= 2

                def hover_guid(self, _st):
                    return None

                def select_hovered(self, _st):
                    return False

                def persist(self, force=False):
                    pass

                def phase(self, _name):
                    pass

                def wait_ready(self, **_kw):
                    return self.read()

                def read(self):
                    seq[0] += 1
                    p_now[0] += 0.05
                    st = make_state(
                        seq=seq[0],
                        game_ms=int(p_now[0] * 1000),
                        map_id=0,
                        zone_hash=HASH_ZONE_WETLANDS,
                        level=24,
                        xp=13388,
                        xp_max=27200,
                        health=998,
                        max_health=998,
                        power=1600,
                        max_power=1900,
                        combat=False,
                        pos_x=WETLANDS_GREENBELT_LOOP[0][0],
                        pos_y=WETLANDS_GREENBELT_LOOP[0][1],
                        frost_armor=True,
                        arcane_intellect=True,
                        has_water=True,
                        has_food=True,
                        consumables_telemetry=True,
                        target_guid='0xMOB1_DEAD',
                        target_exists=True,
                        target_attackable=True,
                        target_dead=False,
                        target_class=1,
                        target_level=24,
                        target_health=665,
                        target_max_health=665,
                        spell_range=1,
                    )
                    self.latest = st
                    return st

            rt = _DeadGuidRT()
            after_primary_st = make_state(
                seq=50,
                game_ms=5000,
                map_id=0,
                zone_hash=HASH_ZONE_WETLANDS,
                level=24,
                xp=13388 + xp_gain,
                xp_max=27200,
                health=860,
                max_health=998,
                power=1250,
                max_power=1900,
                combat=True,
                pos_x=WETLANDS_GREENBELT_LOOP[0][0],
                pos_y=WETLANDS_GREENBELT_LOOP[0][1],
                target_guid='0xMOB1_DEAD' if target_dead else ZERO_GUID,
                target_exists=target_dead,
                target_dead=target_dead,
                attacker_guid='0xMOB2_LIVE',
            )

            def fake_engage(st, guid, **_kw):
                rt.attackers = {'0xMOB1_DEAD': p_now[0], '0xMOB2_LIVE': p_now[0]}
                return FightResult(outcome, guid, xp_gain, st, after_primary_st)

            def fake_ambush(st, source, **kw):
                ambush_calls.append(dict(
                    source=source,
                    force_retreat=kw.get('force_retreat'),
                    kite_mode=kw.get('kite_mode'),
                    remaining=rt.attacker_count(st, None),
                ))
                rt.running = False
                return dict(state=dict(st, combat=False), actions=['fight'], decision='mocked')

            cfg = PatrolConfig(
                waypoints=(WETLANDS_GREENBELT_LOOP[0], WETLANDS_GREENBELT_LOOP[1]),
                bounds_box=WETLANDS_GREENBELT_BOX,
                bounds_polygon=WETLANDS_GREENBELT_POLYGON,
                bounds_exclusions=WETLANDS_GREENBELT_EXCLUSIONS,
                zone_hash=HASH_ZONE_WETLANDS,
                allowed_subzones=None,
                time_budget_s=10.0,
                enable_loot=False,
                target_policy=TargetPolicy(min_level=21, max_level=25, max_health=820, min_player_hp_pct=85, min_player_mana_pct=70),
                policy_config=BotPolicyConfig(combat=CombatKiteConfig(enable_two_mob_kite=True)),
            )
            with patch('wowclient.patrol.engage_single_target', side_effect=fake_engage), \
                 patch('wowclient.patrol.handle_ambush', side_effect=fake_ambush):
                run_patrol(rt, cfg, escape_bounds_fn=wetlands_greenbelt_escape_bounds, lease_type=InstantLease)

            self.assertIn('0xMOB1_DEAD', removed_guids, label)
            self.assertEqual(len(ambush_calls), 1, label)
            self.assertEqual(ambush_calls[0]['remaining'], 1, label)
            self.assertTrue(ambush_calls[0]['kite_mode'], label)
            self.assertFalse(ambush_calls[0]['force_retreat'], label)

    def test_acquire_wilderness_attacker_threat_fast_bind_for_charging_mob_and_guards(self):
        from wowclient.combat import acquire_wilderness_attacker
        from wowclient.config import CombatKiteConfig

        # 1. Charging mob: combat=True, HP >= 80%, threat=3, attacker_binding=None -> binds immediately!
        st_charge = make_state(
            seq=1,
            game_ms=1000,
            level=24,
            health=960,
            max_health=998,
            power=1600,
            combat=True,
            threat=3,
            target_guid='0xCHARGING_RAPTOR',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_class=1,
            target_level=24,
            target_health=665,
            target_max_health=665,
            target_attacking_player=False,
            spell_range=1,
            spell_learned=True,
        )
        now = [0.0]
        _s, bound, reason = acquire_wilderness_attacker(
            st_charge,
            read=lambda: st_charge,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            budget=1.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound, '0xCHARGING_RAPTOR')
        self.assertEqual(reason, 'attacker_bound_by_threat')
        self.assertLess(now[0], 0.1)

        # 2. Explicit low threat (0 or 1) must NOT trigger threat fast bind or range fallback.
        for low_t in (0, 1):
            st_low_t = dict(st_charge, threat=low_t)
            now_u = [0.0]
            _s2, bound2, reason2 = acquire_wilderness_attacker(
                st_low_t,
                read=lambda s=st_low_t: s,
                send=lambda _vk, _d: None,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                combat_config=CombatKiteConfig(),
                target_max_hp=820,
                budget=0.3,
                rear_turn=False,
                clock=lambda: now_u[0],
                sleep=lambda dt: now_u.__setitem__(0, now_u[0] + dt),
                lease_type=InstantLease,
            )
            self.assertIsNone(bound2)
            self.assertEqual(reason2, 'binding_timeout')

        # 2b. Solo THREAT_UNKNOWN (255) fallback binds safely as attacker_bound_by_range_combat
        # when HP >= 80%, combat=True, target_exists, spell_range==1, single mob, not recently killed.
        st_unk = dict(st_charge, threat=255)
        now_fb = [0.0]
        _sfb, bound_fb, reason_fb = acquire_wilderness_attacker(
            st_unk,
            read=lambda: st_unk,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            budget=0.5,
            rear_turn=False,
            clock=lambda: now_fb[0],
            sleep=lambda dt: now_fb.__setitem__(0, now_fb[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound_fb, '0xCHARGING_RAPTOR')
        self.assertEqual(reason_fb, 'attacker_bound_by_range_combat')

        # 2c. THREAT_UNKNOWN (255) fallback MUST reject multi-mob, out-of-range, and recently-killed GUIDs.
        now_m = [0.0]
        _sm, bound_m, reason_m = acquire_wilderness_attacker(
            st_unk,
            read=lambda: st_unk,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: True,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            budget=0.3,
            rear_turn=False,
            clock=lambda: now_m[0],
            sleep=lambda dt: now_m.__setitem__(0, now_m[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound_m)
        self.assertEqual(reason_m, 'binding_timeout')

        now_k = [0.0]
        _sk, bound_k, reason_k = acquire_wilderness_attacker(
            st_unk,
            read=lambda: st_unk,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            recently_killed_guids={'0xCHARGING_RAPTOR'},
            budget=0.3,
            rear_turn=False,
            clock=lambda: now_k[0],
            sleep=lambda dt: now_k.__setitem__(0, now_k[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound_k)
        self.assertEqual(reason_k, 'binding_timeout')

        # 2d. Stale attacker_guid from a recently killed mob must NOT block binding the new live mob!
        st_after_kill = dict(
            st_unk,
            attacker_guid='0xDEAD_MOB_1',
            attacker_serial=9,
            attacker_at=950,
        )
        now_ak = [0.0]
        _sak, bound_ak, reason_ak = acquire_wilderness_attacker(
            st_after_kill,
            read=lambda: st_after_kill,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            recently_killed_guids={'0xDEAD_MOB_1'},
            budget=0.5,
            rear_turn=False,
            clock=lambda: now_ak[0],
            sleep=lambda dt: now_ak.__setitem__(0, now_ak[0] + dt),
            lease_type=InstantLease,
        )
        self.assertEqual(bound_ak, '0xCHARGING_RAPTOR')
        self.assertEqual(reason_ak, 'attacker_bound_by_range_combat')

        # 3. Low HP (< 80%) must NOT trigger threat fast bind.
        st_low = dict(st_charge, health=750, max_health=998)
        now_l = [0.0]
        _s3, bound3, reason3 = acquire_wilderness_attacker(
            st_low,
            read=lambda: st_low,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            budget=0.3,
            rear_turn=False,
            clock=lambda: now_l[0],
            sleep=lambda dt: now_l.__setitem__(0, now_l[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound3)
        self.assertEqual(reason3, 'binding_timeout')

        # 4. Known recent attacker_guid != target_guid must NOT bind wrong passive target.
        st_other = dict(st_charge, attacker_guid='0xREAL_ATTACKER', attacker_serial=7, attacker_at=950)
        now_o = [0.0]
        _s4, bound4, reason4 = acquire_wilderness_attacker(
            st_other,
            read=lambda: st_other,
            send=lambda _vk, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            combat_config=CombatKiteConfig(),
            target_max_hp=820,
            budget=0.3,
            rear_turn=False,
            clock=lambda: now_o[0],
            sleep=lambda dt: now_o.__setitem__(0, now_o[0] + dt),
            lease_type=InstantLease,
        )
        self.assertIsNone(bound4)
        self.assertEqual(reason4, 'binding_timeout')

    def test_icy_veins_blocks_pre_pull_out_of_combat_and_sub_50pct_target(self):
        from wowclient.constants import SPELL_ICY_VEINS, VK_OEM_PLUS
        from wowclient.rotation import CombatContext, IcyVeinsCombatSkill, _default_combat_specs

        bar = ActionBarConfig(prefer_frostbolt=True)
        iv_mod = IcyVeinsCombatSkill(_default_combat_specs(bar)['icy_veins'])
        base_st = make_state(
            level=24,
            health=998,
            max_health=998,
            power=1600,
            max_power=1900,
            combat=True,
            icy_veins=False,
            target_guid='0xRAPTOR',
            target_exists=True,
            target_attackable=True,
            target_dead=False,
            target_health=665,
            target_max_health=665,
            known_spells=[116, 122, 133, 168, 1459, 2136, SPELL_ICY_VEINS],
        )

        # casts_started == 0 -> MUST NOT trigger even if combat=True & target 100% HP
        ctx0 = CombatContext(guid='0xRAPTOR', start_hp=998, deadline=200.0)
        self.assertFalse(iv_mod.can_trigger(base_st, ctx0, 100.0))

        # casts_started == 1, combat=False -> MUST NOT trigger
        ctx1 = CombatContext(guid='0xRAPTOR', start_hp=998, deadline=200.0)
        ctx1.casts.append(dict(spell='frostbolt', result='started'))
        self.assertFalse(iv_mod.can_trigger(dict(base_st, combat=False), ctx1, 100.0))

        # casts_started == 1, combat=True, target dead or < 50% HP -> MUST NOT trigger
        self.assertFalse(iv_mod.can_trigger(dict(base_st, target_dead=True), ctx1, 100.0))
        self.assertFalse(iv_mod.can_trigger(dict(base_st, target_health=330, target_max_health=665), ctx1, 100.0))

        # casts_started == 1, combat=True, target alive & >= 50% HP -> triggers cleanly!
        self.assertTrue(iv_mod.can_trigger(dict(base_st, target_health=480, target_max_health=665), ctx1, 100.0))
        self.assertEqual(iv_mod.spec.key, 0x34)

    def test_wetlands_greenbelt_loop_covers_both_high_density_raptor_nests_safely(self):
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.navigation import wetlands_greenbelt_escape_bounds
        from wowclient.patrol import WETLANDS_GREENBELT_LOOP

        # WorldMapArea.dbc Wetlands: locLeft=-389.5833, locRight=-4525.0, locTop=-2147.9165, locBottom=-4904.1665
        loc_l, loc_r, loc_t, loc_b = -389.5833, -4525.0, -2147.9165, -4904.1665
        nest1 = ((loc_l - (-1317.5)) / (loc_l - loc_r), (loc_t - (-3687.0)) / (loc_t - loc_b))  # (0.2244, 0.5584)
        nest2 = ((loc_l - (-1385.0)) / (loc_l - loc_r), (loc_t - (-3596.0)) / (loc_t - loc_b))  # (0.2407, 0.5254)

        def yd_dist(a, b):
            return math.hypot((a[0] - b[0]) * (loc_l - loc_r), (a[1] - b[1]) * (loc_t - loc_b))

        self.assertLessEqual(min(yd_dist(nest1, wp) for wp in WETLANDS_GREENBELT_LOOP), 1.0)
        self.assertLessEqual(min(yd_dist(nest2, wp) for wp in WETLANDS_GREENBELT_LOOP), 1.0)
        for wp in (nest1, nest2):
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WETLANDS, pos_x=wp[0], pos_y=wp[1])
            self.assertTrue(wetlands_greenbelt_escape_bounds(st))
            self.assertFalse(wetlands_greenbelt_escape_bounds.hard_danger_fn(st))
            # Strict clearance from west crocolisk water edge (x<=0.214), east Scytheclaw ridge (x>=0.3058), north marsh (y<=0.400)
            self.assertGreaterEqual((wp[0] - 0.2140) * (loc_l - loc_r), 40.0)
            self.assertGreaterEqual((0.3058 - wp[0]) * (loc_l - loc_r), 250.0)
            self.assertGreaterEqual((wp[1] - 0.4001) * (loc_t - loc_b), 340.0)

        # User-reported 4 missed-mob pockets must all be covered smoothly within 1.0 yd & safe bounds:
        missed_world = (
            (-3496.0, -1348.0),  # M1 (2 mobs) -> P13
            (-3495.0, -1442.0),  # M2 (1 mob)  -> P6
            (-3423.0, -1603.0),  # M3 (1 mob)  -> P8
            (-3334.0, -1575.0),  # M4 (1 mob)  -> P10
        )
        for wx, wy in missed_world:
            mp = ((loc_l - wy) / (loc_l - loc_r), (loc_t - wx) / (loc_t - loc_b))
            self.assertLessEqual(min(yd_dist(mp, wp) for wp in WETLANDS_GREENBELT_LOOP), 1.0)
            st = make_state(map_id=0, zone_hash=HASH_ZONE_WETLANDS, pos_x=mp[0], pos_y=mp[1])
            self.assertTrue(wetlands_greenbelt_escape_bounds(st))
            self.assertFalse(wetlands_greenbelt_escape_bounds.hard_danger_fn(st))
            self.assertGreaterEqual((0.3058 - mp[0]) * (loc_l - loc_r), 50.0)
            self.assertGreaterEqual((mp[1] - 0.4001) * (loc_t - loc_b), 80.0)

    def test_cast_spell_failed_bounded_retry_with_facing_and_error_reason_logging(self):
        from wowclient.combat import engage_single_target, handle_ambush
        from wowclient.constants import (
            EVENT_CAST_FAILED,
            EVENT_CAST_START,
            SPELL_FROSTBOLT,
            VK_3,
        )
        from client_ambush_response import AmbushResponse

        bar = ActionBarConfig(prefer_frostbolt=True, fire_blast_key=None, icy_veins_key=None, frost_nova_key=None)

        def run_case(*, fail_times, player_hp=880, max_hp=998, err_reason=7, via_ambush=False):
            now = [10.0]
            seq = [1]
            ev_serial = [10]
            events = []
            cast_attempts = [0]
            mob_hp = [200]
            facing = [0.0]
            turns = []

            def send(vk, down):
                if not down:
                    return
                if vk in (0x25, 0x27):
                    facing[0] = (facing[0] + (math.pi if vk == 0x25 else -math.pi)) % math.tau
                    turns.append(vk)
                    return
                if vk == VK_3:
                    cast_attempts[0] += 1
                    ev_serial[0] += 1
                    if cast_attempts[0] <= fail_times:
                        events.append(dict(
                            serial=ev_serial[0],
                            kind=EVENT_CAST_FAILED,
                            spell=SPELL_FROSTBOLT,
                            at=int(now[0] * 1000),
                            reason=0,
                        ))
                    else:
                        events.append(dict(
                            serial=ev_serial[0],
                            kind=EVENT_CAST_START,
                            spell=SPELL_FROSTBOLT,
                            at=int(now[0] * 1000),
                            reason=0,
                        ))
                        mob_hp[0] = 0

            def read():
                seq[0] += 1
                now[0] += 0.03
                dead_t = mob_hp[0] <= 0
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000),
                    level=24,
                    health=player_hp,
                    max_health=max_hp,
                    power=1500,
                    max_power=2100,
                    combat=not dead_t,
                    facing=facing[0],
                    target_guid='0xMOB_RETRY',
                    target_exists=not dead_t,
                    target_attackable=not dead_t,
                    target_dead=dead_t,
                    target_class=1,
                    target_level=24,
                    target_health=mob_hp[0],
                    target_max_health=600,
                    target_attacking_player=not dead_t,
                    spell_range=1,
                    spell_learned=True,
                    known_spells=[116, 133, 168],
                    event_serial=ev_serial[0],
                    events=events[-4:],
                    last_error_reason=err_reason,
                    xp=20771 if not dead_t else 20944,
                )

            if via_ambush:
                amb = AmbushResponse()
                out = handle_ambush(
                    read(),
                    'patrol_second_add_kite',
                    ambush_state=amb,
                    read=read,
                    send=send,
                    running=lambda: True,
                    multiple=lambda _s, _g: False,
                    action_bar=bar,
                    kite_mode=True,
                    target_max_hp=820,
                    clock=lambda: now[0],
                    sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                    lease_type=InstantLease,
                )
                return out, cast_attempts[0], turns

            res = engage_single_target(
                read(),
                '0xMOB_RETRY',
                read=read,
                send=send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                action_bar=bar,
                error_grace_s=0.05,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=InstantLease,
            )
            return res, cast_attempts[0], turns

        # 1. In-progress collision at safe HP uses the dedicated fast retry WITHOUT turning!
        r1, att1, turns1 = run_case(fail_times=1, player_hp=880, err_reason=7)
        self.assertEqual(r1.outcome, 'out_of_combat')
        self.assertEqual(r1.xp_gain, 173)
        self.assertEqual(r1.cast_spell_failed_retries, 0)
        self.assertEqual(r1.skill_stats['in_progress_fast_retries'], 1)
        self.assertEqual(r1.last_error_reason, 7)
        self.assertEqual(att1, 2)
        self.assertEqual(turns1, [])

        # 2. Two consecutive spell_failed at safe HP triggers facing adjust on retry #2 and succeeds!
        r2, att2, turns2 = run_case(fail_times=2, player_hp=880, err_reason=9)
        self.assertEqual(r2.outcome, 'out_of_combat')
        self.assertEqual(r2.cast_spell_failed_retries, 2)
        self.assertEqual(r2.last_error_reason, 9)
        self.assertEqual(att2, 3)
        self.assertGreaterEqual(len(turns2), 1)

        # 3. Persistent spell_failed exhausts bounded 3 retries and exits cleanly as cast_spell_failed.
        r3, att3, _turns3 = run_case(fail_times=10, player_hp=880, err_reason=11)
        self.assertEqual(r3.outcome, 'cast_spell_failed')
        self.assertEqual(r3.cast_spell_failed_retries, 3)
        self.assertEqual(r3.last_error_reason, 11)
        self.assertEqual(att3, 4)

        # 4. Unsafe HP (< 50%) must NOT retry spell_failed (zero tolerance retreat).
        r4, att4, _turns4 = run_case(fail_times=1, player_hp=450, max_hp=998, err_reason=9)
        self.assertEqual(r4.outcome, 'cast_spell_failed')
        self.assertEqual(r4.cast_spell_failed_retries, 0)
        self.assertEqual(att4, 1)

        # 5. Through handle_ambush (patrol_second_add_kite), recovers on retry without retreating & logs metadata.
        out5, att5, _ = run_case(fail_times=1, player_hp=900, err_reason=6, via_ambush=True)
        self.assertEqual(out5['actions'], ['fight'])
        self.assertEqual(out5['cast_spell_failed_retries'], 1)
        self.assertEqual(out5['last_error_reason'], 6)
        self.assertEqual(att5, 2)

        # 6. Probe Lua uses UnitThreatSituation("player", "target") with fallback to ("player").
        lua_text = (Path(__file__).resolve().parent.parent / 'probes' / 'WowProbeWotLK' / 'WowProbeLive.lua').read_text(encoding='utf-8')
        self.assertIn('pcall(UnitThreatSituation, "player", "target")', lua_text)
        self.assertIn('pcall(UnitThreatSituation, "player")', lua_text)

    def test_active_attackers_filters_recently_killed_within_2200ms(self):
        """Regression for 15:02:10 dead-mob resurrection count -> false too_many_remaining_adds."""
        from wowclient.owner import ClientRuntime

        now = [100.0]
        rt = ClientRuntime.__new__(ClientRuntime)
        rt.clock = lambda: now[0]
        rt.attackers = {'0xDEAD_MOB_1': 99.5, '0xALIVE_MOB_2': 99.8}
        rt._recently_killed = {}
        rt._ignored_attacker_serial = None

        # Kill Mob 1 and remove it from active tracker; state still carries Mob 1's attacker_guid
        # from a melee hit 500ms (< 2200ms) prior to death.
        rt.remove_attacker('0xDEAD_MOB_1')
        after_state = make_state(
            combat=True,
            game_ms=50_500,
            attacker_guid='0xDEAD_MOB_1',
            attacker_at=50_000,
            attacker_serial=42,
            target_guid='0x0000000000000000',
            target_dead=False,
        )

        active = rt.active_attackers(state=after_state, primary_guid=None)
        self.assertEqual(active, {'0xALIVE_MOB_2'})
        self.assertEqual(rt.attacker_count(state=after_state, primary_guid=None), 1)
        self.assertFalse(rt.multiple_attackers(after_state, '0xALIVE_MOB_2'))

        # Even if attacker_guid stays dead mob on subsequent frames, active_attackers never resurrects it,
        # while a genuinely live 3rd mob (not killed) is still counted.
        rt.attackers['0xALIVE_MOB_3'] = 99.9
        self.assertEqual(rt.active_attackers(state=after_state, primary_guid=None), {'0xALIVE_MOB_2', '0xALIVE_MOB_3'})
        self.assertEqual(rt.attacker_count(state=after_state, primary_guid=None), 2)

    def test_engage_single_target_recovers_from_post_first_cast_out_of_range(self):
        """Regression for 15:06:00: first Frostbolt in flight/slowing mob at 30-33yd edge -> spell_range=0."""
        from wowclient.constants import EVENT_CAST_START, SPELL_FROSTBOLT, VK_3

        bar = ActionBarConfig(
            prefer_frostbolt=True,
            fire_blast_key=None,
            icy_veins_key=None,
            frost_nova_key=None,
            blink_key=None,
        )

        def run_oor_case(*, recover_at_s, combat_during_flight=False, drop_hp_during_wait=False):
            now = [10.0]
            casts = [0]
            seq = [1]
            ev_serial = [10]
            events = []
            w_presses = []
            walking = [False]
            cast_started_at = [None]
            oor_started_at = [None]
            target_hp = [600]

            def send(vk, down):
                if vk == VK_W:
                    walking[0] = down
                if not down:
                    return
                if vk == VK_W:
                    w_presses.append(now[0])
                if vk == VK_3:
                    casts[0] += 1
                    ev_serial[0] += 1
                    cast_started_at[0] = now[0]
                    events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, at=int(now[0] * 1000), reason=0))
                    if casts[0] == 1:
                        oor_started_at[0] = now[0] + 0.25
                    else:
                        target_hp[0] = 0

            def read():
                seq[0] += 1
                casting_now = (
                    cast_started_at[0] is not None
                    and casts[0] == 1
                    and (now[0] - cast_started_at[0]) < 0.25
                )
                dead_t = target_hp[0] <= 0
                in_oor = (
                    oor_started_at[0] is not None
                    and casts[0] == 1
                    and not casting_now
                    and not dead_t
                    and (now[0] - oor_started_at[0]) < recover_at_s
                )
                in_combat = (
                    not dead_t
                    and casts[0] >= 1
                    and not casting_now
                    and (combat_during_flight or (oor_started_at[0] is not None and (now[0] - oor_started_at[0]) >= 0.45))
                )
                hp = 200 if (drop_hp_during_wait and in_oor and (now[0] - oor_started_at[0]) >= 0.3) else 980
                return make_state(
                    seq=seq[0],
                    game_ms=int(now[0] * 1000) + 1000,
                    level=25,
                    health=hp,
                    max_health=1015,
                    power=1800,
                    max_power=2200,
                    combat=in_combat,
                    dead=False,
                    casting=casting_now,
                    speed=7.0 if walking[0] else 0.0,
                    spell_range=(0 if in_oor else 1),
                    spell_learned=True,
                    target_guid='0xMOB_EDGE',
                    target_exists=not dead_t,
                    target_dead=dead_t,
                    target_attackable=not dead_t,
                    target_health=target_hp[0],
                    target_max_health=600,
                    target_level=24,
                    known_spells=[116, 133, 168],
                    event_serial=ev_serial[0],
                    events=events[-4:],
                    xp=20 if not dead_t else 185,
                )

            class TimedFakeLease(InstantLease):
                def wait(self, timeout=0.0):
                    now[0] += timeout
                    self._polls += 1
                    return self._polls * timeout >= self.seconds

            res = engage_single_target(
                read(),
                '0xMOB_EDGE',
                read=read,
                send=send,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                action_bar=bar,
                error_grace_s=0.05,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=TimedFakeLease,
            )
            return res, casts[0], w_presses

        # 1. Bolt in flight (combat=False initially), mob steps outside 33yd for 1.8s then chilled
        #    mob walks back into range during the two bounded forward steps -> resumes & kills!
        r1, c1, w1 = run_oor_case(recover_at_s=1.8, combat_during_flight=False)
        self.assertEqual(r1.outcome, 'out_of_combat')
        self.assertEqual(r1.xp_gain, 165)
        self.assertEqual(c1, 2)
        self.assertEqual(r1.skill_stats['out_of_range_recoveries'], 1)
        self.assertEqual(r1.skill_stats['out_of_range_close_steps'], 2)
        self.assertEqual(len(w1), 2)

        # 2. Recovery inside the 0.30s charging-mob grace needs no VK_W step.
        r2, c2, w2 = run_oor_case(recover_at_s=0.2, combat_during_flight=True)
        self.assertEqual(r2.outcome, 'out_of_combat')
        self.assertEqual(r2.xp_gain, 165)
        self.assertEqual(c2, 2)
        self.assertEqual(r2.skill_stats['out_of_range_recoveries'], 1)
        self.assertEqual(w2, [])

        # 3. Persistent out_of_range (>3.5s) still exits cleanly as out_of_range.
        r3, c3, w3 = run_oor_case(recover_at_s=10.0, combat_during_flight=True)
        self.assertEqual(r3.outcome, 'out_of_range')
        self.assertEqual(c3, 1)
        self.assertEqual(len(w3), 2)

        # 4. Low HP safety guardrail during OOR wait aborts immediately instead of waiting/stepping.
        r4, c4, w4 = run_oor_case(recover_at_s=2.0, combat_during_flight=True, drop_hp_during_wait=True)
        self.assertEqual(r4.outcome, 'low_health_or_budget')
        self.assertEqual(c4, 1)
        self.assertEqual(w4, [])


class TaxiFlightTests(unittest.TestCase):
    def test_ironforge_routes_and_training_option(self):
        from wowclient import cli, navigation, town
        for key, points in (('ironforge-fm-to-trainer', navigation.IRONFORGE_FM_TO_TRAINER),
                            ('ironforge-trainer-to-fm', navigation.IRONFORGE_TRAINER_TO_FM)):
            self.assertEqual(cli.build_parser().parse_args(['walk', '--route', key]).route, key)
            for (x, y), dest in zip(points, points[1:]):
                state = dict(map_id=0, zone_hash=61712, pos_x=x, pos_y=y)
                self.assertTrue(navigation.ironforge_street_leg_avoids_nw_grate(state, dest))
            self.assertFalse(navigation.ironforge_street_leg_avoids_nw_grate(
                dict(map_id=0, zone_hash=61712, pos_x=.22, pos_y=.40), (.26,.40)))
        self.assertEqual(
            {button for _, button in town.IRONFORGE_TRAINER_GOSSIP},
            {'GossipTitleButton1', 'GossipTitleButton3', 'GossipTitleButton4'},
        )
        self.assertEqual(town.IRONFORGE_TRAINER_GOSSIP[0][1], 'GossipTitleButton3')

    def test_taxi_map_background_is_not_a_destination_even_at_target_coords(self):
        from itertools import count
        from unittest.mock import Mock, patch
        from wowclient import town

        rt = Mock()
        seq = count(1)
        def frame(_):
            i = next(seq)
            return dict(sequence=i, game_ms=i*20, ui_width=1500, ui_height=843,
                        ui_cursor_x=194, ui_cursor_y=462, combat=False, dead=False,
                        mouse_focus_hash=town.name_hash('TaxiFrame'))
        with patch.object(town, '_read_advancing', side_effect=frame), \
             patch.object(town, '_active_ui', return_value=lambda: True):
            rt.clock.return_value = 0.0
            result = town.click_named_button(rt, (194, 462), 'TaxiButton4', coord_space='raw')
        self.assertFalse(result['ok'])
        self.assertEqual(result['observed_hash'], town.name_hash('TaxiFrame'))
        rt.click_mouse.assert_not_called()

    def test_flight_evidence_and_click_gate(self):
        from unittest.mock import Mock, patch
        from wowclient import town

        origin = dict(player_guid='player', dead=False, combat=False, speed=0,
                      zone_hash=61712, money=1000)
        landed = dict(origin, zone_hash=123, money=670)
        for gossip, clicked, motion, wait, expected in (
            (True, True, dict(origin, money=670), True, 'arrival_confirmed'),
            (False, True, dict(origin, speed=16), False, 'takeoff_confirmed'),
            (False, False, origin, False, 'destination_click_failed'),
            (False, True, origin, False, 'takeoff_unconfirmed'),
        ):
            with self.subTest(expected=expected):
                runtime = Mock(running=True)
                elapsed = [0.0]
                runtime.clock.side_effect = lambda: elapsed[0]

                def sleep(seconds):
                    elapsed[0] += seconds

                runtime.sleep.side_effect = sleep
                frames = [origin, origin, motion] + [landed if wait else motion] * 8
                controls = [(2, 3, (75, 600))] if gossip else []
                controls += [(1, 4, (138, 440))]
                with patch.object(town, '_read_advancing', side_effect=frames), \
                     patch.object(town, 'unlock_flight_master', return_value={'result': 'unlocked'}), \
                     patch.object(town, '_TaxiControlProbe') as probe, \
                     patch.object(town, 'click_named_button') as click:
                    probe.return_value.setup.return_value = {'ok': True}
                    probe.return_value.control.side_effect = controls
                    click.side_effect = ([{'ok': True}] if gossip else []) + [{'ok': clicked}]
                    result = town.fly_to_taxi_node(runtime, from_node='ironforge',
                                                   dest_name='Menethil Harbor, Wetlands',
                                                   wait_for_arrival=wait, takeoff_timeout=0.5,
                                                   allow_chat_probe=True)
                self.assertEqual(result['result'], expected)
                self.assertEqual([c.args[2] for c in click.call_args_list],
                                 (['GossipTitleButton3'] if gossip else []) + ['TaxiButton4'])
                self.assertEqual(click.call_args.args[1], (138, 440))
                self.assertEqual(click.call_args.kwargs['coord_space'], 'raw')
                self.assertFalse(click.call_args.kwargs['state_guard'](dict(origin, player_guid='other')))

    def test_probe_payload_and_chat_limits(self):
        from unittest.mock import Mock, patch
        from wowclient import town

        profile = town.get_flight_master_profile('ironforge')
        self.assertEqual((profile.taxi_node_id, profile.npc_name, profile.npc_xy),
                         (6, 'Gryth Thurden', (0.5550, 0.4774)))
        probe = town._TaxiControlProbe(Mock(), scanner_mode='chat_run')
        self.assertTrue(all(len(cmd) <= 255 for cmd in probe.SETUP_COMMANDS))
        with patch.object(town, 'send_chat_command', return_value={'ok': True}), \
             patch.object(probe, '_query_strip', side_effect=[b'\x01\x04\x8a\x00\xb8\x01', bytes(6)]) as query:
            self.assertEqual(probe.control(profile.node_name, 'Menethil Harbor, Wetlands'), (1, 4, (138, 440)))
            self.assertEqual(probe.control(profile.node_name, 'Menethil Harbor, Wetlands'), (0, 0, None))
        self.assertNotEqual(query.call_args_list[0].args[2], query.call_args_list[1].args[2])


class KhazModanZoneBoundsTests(unittest.TestCase):
    def test_ironforge_dun_morogh_loch_modan_hashes_bounds_and_scales(self):
        from wowclient.constants import (
            DUN_MOROGH_MAP_HEIGHT_YD,
            DUN_MOROGH_XY_RATIO,
            HASH_ZONE_DUN_MOROGH,
            HASH_ZONE_IRONFORGE,
            HASH_ZONE_LOCH_MODAN,
            IRONFORGE_MAP_HEIGHT_YD,
            IRONFORGE_XY_RATIO,
            LOCH_MODAN_MAP_HEIGHT_YD,
            LOCH_MODAN_XY_RATIO,
            ZONE_MAP_ID,
            ZONE_WORLD_MAP_BOUNDS,
            world_to_zone_norm,
            zone_map_height_yd,
            zone_map_id,
            zone_norm_to_world,
            zone_xy_ratio,
            zone_yd_scale,
        )
        from wowclient.town import get_flight_master_profile

        self.assertEqual(HASH_ZONE_IRONFORGE, name_hash('Ironforge'))
        self.assertEqual(HASH_ZONE_DUN_MOROGH, name_hash('Dun Morogh'))
        self.assertEqual(HASH_ZONE_LOCH_MODAN, name_hash('Loch Modan'))

        expected = (
            (
                HASH_ZONE_IRONFORGE,
                (-713.5914, -1504.2164, -4569.2412, -5096.8457),
                IRONFORGE_XY_RATIO,
                IRONFORGE_MAP_HEIGHT_YD,
                ((-4821.1, -1152.4), (-5032.0, -812.0)),
            ),
            (
                HASH_ZONE_DUN_MOROGH,
                (1802.0833, -3122.9165, -3877.0833, -7160.4165),
                DUN_MOROGH_XY_RATIO,
                DUN_MOROGH_MAP_HEIGHT_YD,
                ((-5032.0, -812.0), (-5565.0, -1600.0), (-5118.59, -2251.06)),
            ),
            (
                HASH_ZONE_LOCH_MODAN,
                (-1993.7499, -4752.0830, -4487.5000, -6327.0830),
                LOCH_MODAN_XY_RATIO,
                LOCH_MODAN_MAP_HEIGHT_YD,
                ((-4913.0, -2729.0), (-4678.0, -2701.0)),
            ),
        )
        for zh, bounds, exp_ratio, exp_height, samples in expected:
            self.assertIn(zh, ZONE_WORLD_MAP_BOUNDS)
            self.assertEqual(ZONE_WORLD_MAP_BOUNDS[zh], bounds)
            self.assertEqual(ZONE_MAP_ID[zh], 0)
            self.assertEqual(zone_map_id(zh), 0)
            self.assertAlmostEqual(zone_xy_ratio(zh), exp_ratio, places=6)
            self.assertAlmostEqual(zone_map_height_yd(zh), exp_height, places=4)
            self.assertAlmostEqual(zone_yd_scale(zh), exp_height, places=4)
            for wx, wy in samples:
                nx, ny = world_to_zone_norm(wx, wy, zh)
                self.assertTrue(0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0, (zh, wx, wy, nx, ny))
                rwx, rwy = zone_norm_to_world(nx, ny, zh)
                self.assertAlmostEqual(rwx, wx, places=4)
                self.assertAlmostEqual(rwy, wy, places=4)

        # Cross-verify Ironforge Flight Master Gryth Thurden against DBC bounds.
        fm = get_flight_master_profile('ironforge')
        fm_nx, fm_ny = world_to_zone_norm(fm.world_xyz[0], fm.world_xyz[1], HASH_ZONE_IRONFORGE)
        self.assertAlmostEqual(fm_nx, fm.npc_xy[0], delta=0.0005)
        self.assertAlmostEqual(fm_ny, fm.npc_xy[1], delta=0.0005)

    def test_ironforge_and_wetlands_transit_route_waypoints_map_into_khaz_modan_zones(self):
        import json
        from pathlib import Path
        from wowclient.constants import (
            HASH_ZONE_DUN_MOROGH,
            HASH_ZONE_IRONFORGE,
            HASH_ZONE_LOCH_MODAN,
            HASH_ZONE_WETLANDS,
            world_to_zone_norm,
        )

        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'

        def in_unit_box(wx, wy, zh):
            nx, ny = world_to_zone_norm(wx, wy, zh)
            return 0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0

        r_if = json.loads((routes_dir / 'elwynn_goldshire_to_ironforge_v1.json').read_text(encoding='utf-8'))
        if_wps = r_if['if_tram_exit_to_if_gates_world']['waypoints_world']
        self.assertGreater(len(if_wps), 0)
        for idx, wp in enumerate(if_wps):
            wx, wy = wp[0], wp[1]
            self.assertTrue(
                in_unit_box(wx, wy, HASH_ZONE_IRONFORGE) or in_unit_box(wx, wy, HASH_ZONE_DUN_MOROGH),
                f'if_tram_exit_to_if_gates_world[{idx}] ({wx}, {wy}) outside Ironforge/Dun Morogh bounds',
            )

        r_wl = json.loads((routes_dir / 'wetlands_25_28_v1.json').read_text(encoding='utf-8'))
        transit_wps = r_wl['transit_from_ironforge']['anchors_world']
        self.assertGreater(len(transit_wps), 0)
        for idx, wp in enumerate(transit_wps):
            wx, wy = wp[0], wp[1]
            self.assertTrue(
                in_unit_box(wx, wy, HASH_ZONE_DUN_MOROGH)
                or in_unit_box(wx, wy, HASH_ZONE_LOCH_MODAN)
                or in_unit_box(wx, wy, HASH_ZONE_WETLANDS),
                f'transit_from_ironforge[{idx}] ({wx}, {wy}) outside Dun Morogh/Loch Modan/Wetlands bounds',
            )


class OwnerReportSerializationTests(unittest.TestCase):
    def test_write_walk_report_with_ambush_fight(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from wowclient.combat import FightResult
        from wowclient.owner import OwnerIO

        fight = FightResult('out_of_combat', 'mob', 120, {'health': 900}, {'health': 850})
        with TemporaryDirectory() as directory:
            writer = OwnerIO(directory)
            self.assertTrue(writer.write('report.json', {'result': 'route_timeout', 'ambushes': [{'fight': fight}]}))
            report = json.loads((Path(directory) / 'report.json').read_text(encoding='utf-8'))
            self.assertEqual(report['result'], 'route_timeout')
            self.assertEqual(report['ambushes'][0]['fight']['xp_gain'], 120)
            self.assertEqual(report['ambushes'][0]['fight']['after'], {'health': 850})
            self.assertFalse(writer.errors)


class WalkRouteGuardedDunAlgazFixesTests(unittest.TestCase):
    def _make_runtime(self, initial_state, read_sequence=None):
        t_now = [0.0]
        events = []
        seq = list(read_sequence or ())
        latest = [dict(initial_state)]

        class _FakeRT:
            running = True

            def clock(self):
                return t_now[0]

            def sleep(self, dt):
                t_now[0] += dt

            def phase(self, _name):
                pass

            def send_key(self, _vk, _down):
                pass

            def release_all_keys(self):
                events.append(('release_all_keys', round(t_now[0], 3)))

            def read(self, **_kw):
                if seq:
                    latest[0] = dict(seq.pop(0))
                return dict(latest[0])

            def wait_ready(self, **_kw):
                return dict(latest[0])

            def multiple_attackers(self):
                return False

        return _FakeRT(), events, latest, t_now

    def test_walk_route_guarded_stops_and_settles_before_handle_ambush_and_passes_caps(self):
        from unittest.mock import patch

        from wowclient.config import CombatKiteConfig
        from wowclient.navigation import WalkResult
        from wowclient.recovery import walk_route_guarded

        def make_state(x, y, *, combat=False, dead=False, speed=0.0, seq=1):
            return dict(
                pos_x=x, pos_y=y, facing=0.0, speed=speed,
                zone_hash=1, subzone_hash=0,
                dead=dead, combat=combat, chat_open=False, game_menu=False,
                health=1200, max_health=1200, mana=1800, max_mana=1800,
                frost_armor=True, arcane_intellect=True,
                sequence=seq, game_ms=seq * 100, player_guid='0xPLAYER1',
            )

        # Case 1: combat_config=None -> releases keys, waits for speed==0.0, passes max_level_delta=4, max_hp_cap=None
        start = make_state(0.10, 0.10)
        moving_combat = make_state(0.12, 0.10, combat=True, speed=7.0)
        slowing_combat = make_state(0.12, 0.10, combat=True, speed=2.5)
        stopped_combat = make_state(0.12, 0.10, combat=True, speed=0.0)
        cleared = make_state(0.12, 0.10, combat=False, speed=0.0)
        arrived = make_state(0.20, 0.10, combat=False, speed=0.0)

        rt, events, _latest, _t = self._make_runtime(start, read_sequence=[slowing_combat, stopped_combat])
        walk_calls = [0]
        ambush_calls = []

        def fake_walk(goal, state, **_kw):
            walk_calls[0] += 1
            if walk_calls[0] == 1:
                return WalkResult(reached=False, reason='stop_condition', state=dict(moving_combat))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived))

        def fake_ambush(state, origin, **kw):
            events.append(('handle_ambush', state['speed']))
            ambush_calls.append((dict(state), origin, dict(kw)))
            return dict(state=dict(cleared), actions=['fight'], origin=origin)

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk), \
                patch('wowclient.recovery.handle_ambush', side_effect=fake_ambush):
            rec = walk_route_guarded(
                rt,
                ((0.10, 0.10), (0.20, 0.10)),
                cast_armor=False,
                rest_after_ambush=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec['result'], 'completed', rec)
        self.assertEqual(len(ambush_calls), 1)
        self.assertEqual(events[0][0], 'release_all_keys')
        self.assertEqual(events[1], ('handle_ambush', 0.0))
        st_seen, _origin, kw_seen = ambush_calls[0]
        self.assertEqual(st_seen['speed'], 0.0)
        self.assertEqual(kw_seen['max_level_delta'], 4)
        self.assertIsNone(kw_seen['max_hp_cap'])

        # Case 2: explicit combat_config -> passes effective_ambush_level_delta() and counterattack_max_hp
        cfg = CombatKiteConfig(ambush_max_target_level_delta=3, counterattack_max_hp=1800)
        rt2, _ev2, _l2, _t2 = self._make_runtime(start, read_sequence=[stopped_combat])
        walk_calls2 = [0]
        ambush_calls2 = []

        def fake_walk2(goal, state, **_kw):
            walk_calls2[0] += 1
            if walk_calls2[0] == 1:
                return WalkResult(reached=False, reason='stop_condition', state=dict(moving_combat))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived))

        def fake_ambush2(state, origin, **kw):
            ambush_calls2.append((dict(state), dict(kw)))
            return dict(state=dict(cleared), actions=['fight'], origin=origin)

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk2), \
                patch('wowclient.recovery.handle_ambush', side_effect=fake_ambush2):
            rec2 = walk_route_guarded(
                rt2,
                ((0.10, 0.10), (0.20, 0.10)),
                cast_armor=False,
                rest_after_ambush=False,
                combat_config=cfg,
                lease_type=InstantLease,
            )

        self.assertEqual(rec2['result'], 'completed', rec2)
        self.assertEqual(len(ambush_calls2), 1)
        self.assertEqual(ambush_calls2[0][0]['speed'], 0.0)
        self.assertEqual(ambush_calls2[0][1]['max_level_delta'], 3)
        self.assertEqual(ambush_calls2[0][1]['max_hp_cap'], 1800)

        # Case 3: early abort during settle when combat clears before stop completes
        rt3, ev3, _l3, _t3 = self._make_runtime(start, read_sequence=[make_state(0.12, 0.10, combat=False, speed=2.0)])
        walk_calls3 = [0]
        ambush_calls3 = []

        def fake_walk3(goal, state, **_kw):
            walk_calls3[0] += 1
            if walk_calls3[0] == 1:
                return WalkResult(reached=False, reason='stop_condition', state=dict(moving_combat))
            return WalkResult(reached=True, reason='arrived', state=dict(arrived))

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk3), \
                patch('wowclient.recovery.handle_ambush', side_effect=lambda *a, **k: ambush_calls3.append(1)):
            rec3 = walk_route_guarded(
                rt3,
                ((0.10, 0.10), (0.20, 0.10)),
                cast_armor=False,
                rest_after_ambush=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec3['result'], 'completed', rec3)
        self.assertEqual(ambush_calls3, [])
        self.assertEqual(ev3[0][0], 'release_all_keys')

        # Case 4: early abort during settle when player dies while settling
        rt4, _ev4, _l4, _t4 = self._make_runtime(start, read_sequence=[make_state(0.12, 0.10, combat=True, dead=True, speed=3.0)])
        ambush_calls4 = []

        with patch('wowclient.recovery.walk_to_waypoint', return_value=WalkResult(reached=False, reason='stop_condition', state=dict(moving_combat))), \
                patch('wowclient.recovery.handle_ambush', side_effect=lambda *a, **k: ambush_calls4.append(1)):
            rec4 = walk_route_guarded(
                rt4,
                ((0.10, 0.10), (0.20, 0.10)),
                cast_armor=False,
                rest_after_ambush=False,
                lease_type=InstantLease,
            )

        self.assertEqual(rec4['result'], 'died_on_route', rec4)
        self.assertEqual(ambush_calls4, [])

    def test_walk_route_guarded_strict_centerline_respects_max_step_s_and_continuous_run(self):
        from unittest.mock import patch

        from wowclient.navigation import WalkResult
        from wowclient.recovery import walk_route_guarded

        base = dict(
            pos_x=0.10, pos_y=0.10, facing=0.0, speed=0.0,
            zone_hash=1, subzone_hash=0,
            dead=False, combat=False, chat_open=False, game_menu=False,
            health=1200, max_health=1200, mana=1800, max_mana=1800,
            frost_armor=True, arcane_intellect=True,
            sequence=1, game_ms=100, player_guid='0xPLAYER1',
        )
        arrived = dict(base, pos_x=0.20, pos_y=0.10)

        cases = [
            # (detour_strafe, max_step_s, exp_step, exp_continuous, exp_steer)
            (False, 0.85, 0.85, False, False),
            (False, 1.80, 1.80, False, False),
            # HR-021: outdoor (detour_strafe=True) never silently disables continuous_run/steer
            (True, 0.85, 2.50, True, True),
            (True, 1.25, 2.50, True, True),
        ]
        for detour_strafe, max_step_s, exp_step, exp_continuous, exp_steer in cases:
            rt, _ev, _l, _t = self._make_runtime(base)
            captured = []

            def fake_walk(goal, state, **kw):
                captured.append(dict(kw))
                return WalkResult(reached=True, reason='arrived', state=dict(arrived))

            with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk):
                rec = walk_route_guarded(
                    rt,
                    ((0.10, 0.10), (0.20, 0.10)),
                    cast_armor=False,
                    detour_strafe=detour_strafe,
                    max_step_s=max_step_s,
                    lease_type=InstantLease,
                )

            self.assertEqual(rec['result'], 'completed', (detour_strafe, max_step_s, rec))
            self.assertEqual(len(captured), 1)
            self.assertAlmostEqual(captured[0]['max_step_s'], exp_step, places=6)
            self.assertEqual(captured[0]['continuous_run'], exp_continuous)
            self.assertEqual(captured[0]['steer_while_running'], exp_steer)


class StvStallAndCanopyGroundZRecoveryTests(unittest.TestCase):
    def test_nav3d_plan_path_norm_recovers_from_canopy_z_trap_and_repairs_cache(self):
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, world_to_zone_norm
        from wowclient.nav3d import Detour3DNavigator

        zone = HASH_ZONE_STRANGLETHORN
        s_w = (-12095.987, 225.883)
        g_w = (-12066.513, 277.960)
        s_n = world_to_zone_norm(*s_w, zone)
        g_n = world_to_zone_norm(*g_w, zone)

        def fake_query(p1, p2, _map_id):
            d_start = math.hypot(p1[0] - s_w[0], p1[1] - s_w[1])
            d_goal = math.hypot(p1[0] - g_w[0], p1[1] - g_w[1])
            d_self = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
            # Local Z probes (4, 4) or (-4, -4)
            if d_self <= 7.0:
                if d_start < 5.0:
                    # Two-layer navmesh: high tree canopy at Z=47.08 vs real ground at Z=18.24
                    if p1[2] >= 25.0:
                        return [(p1[0], p1[1], 47.08), (p2[0], p2[1], 47.08)]
                    return [(p1[0], p1[1], 18.24), (p2[0], p2[1], 17.30)]
                if d_goal < 5.0:
                    return [(p1[0], p1[1], 3.62), (p2[0], p2[1], 3.62)]
                return [(p1[0], p1[1], 12.0), (p2[0], p2[1], 12.0)]
            # Long path query: canopy island at Z>=40 has no path to ground; ground Z~18 succeeds
            if p1[2] >= 40.0 or p2[2] >= 40.0:
                return None
            if d_start < 5.0 and math.hypot(p2[0] - g_w[0], p2[1] - g_w[1]) < 5.0:
                return [
                    (s_w[0], s_w[1], 18.24),
                    (-12092.53, 224.53, 18.02),
                    (-12087.47, 228.80, 16.42),
                    (g_w[0], g_w[1], 3.62),
                ]
            return [(p1[0], p1[1], p1[2]), (p2[0], p2[1], p2[2])]

        nav = Detour3DNavigator(exclusions=[], max_slope_deg=44.0, bypass_cache_path=None, query_fn=fake_query)
        res = nav.plan_path_norm(s_n, g_n, zone, allow_lateral_bypass=False)
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['slope_ok'], res)
        self.assertGreaterEqual(len(res['waypoints_world']), 3)
        # Cache should now be repaired to ground Z (18.24), NOT canopy Z (47.08)
        repaired_z = nav.estimate_ground_z(s_w[0], s_w[1], map_id=0, thorough=False)
        self.assertAlmostEqual(repaired_z, 18.24, places=2)

        # Also verify plan_multihop_rejoin_world escapes a pre-poisoned canopy cache entry
        nav2 = Detour3DNavigator(exclusions=[], max_slope_deg=44.0, bypass_cache_path=None, query_fn=fake_query)
        nav2._z_cache[(0, int(round(s_w[0] / 5.0)), int(round(s_w[1] / 5.0)))] = 47.08
        mh = nav2.plan_multihop_rejoin_world(
            s_w,
            [(g_w[0], g_w[1], 3.62)],
            map_id=0,
            max_slope_deg=44.0,
        )
        self.assertTrue(mh['ok'], mh)
        self.assertTrue(mh['slope_ok'], mh)
        self.assertAlmostEqual(mh['waypoints_world'][0][2], 18.24, places=1)

    def test_nav3d_real_stv_stall2_recovers_around_stranglethorntree01(self):
        from wowclient.constants import HASH_ZONE_STRANGLETHORN
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator

        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=[], max_slope_deg=44.0, bypass_cache_path=None)
        if not nav.available():
            self.skipTest('real mmaps/nav_exe unavailable')
        stall2 = (0.312626841, 0.217959869)
        goal_c26 = (0.304465953, 0.211031492)
        res = nav.plan_path_norm(stall2, goal_c26, HASH_ZONE_STRANGLETHORN, allow_lateral_bypass=True)
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['slope_ok'], res)
        self.assertLessEqual(res['max_slope_deg'], 44.0)
        self.assertGreaterEqual(len(res['waypoints_world']), 3)

    def test_patrol_long_leg_distinct_stalls_and_in_patrol_3d_replan_recovery(self):
        from unittest.mock import Mock, patch
        from wowclient.constants import (
            HASH_ZONE_STRANGLETHORN, world_to_zone_norm, yards_to_norm_radius, zone_map_id, zone_xy_ratio,
        )
        from wowclient.navigation import heading_to, world_dist
        from wowclient.patrol import PatrolConfig, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        zone = HASH_ZONE_STRANGLETHORN
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        p_start = world_to_zone_norm(-12112.93, 165.71, zone)
        p_stall1 = world_to_zone_norm(-12108.71, 185.67, zone)
        p_after1 = world_to_zone_norm(-12106.76, 191.51, zone)
        p_stall2 = world_to_zone_norm(-12095.99, 225.88, zone)
        p_detour = world_to_zone_norm(-12087.47, 228.80, zone)
        c0 = world_to_zone_norm(-12066.51, 277.96, zone)
        c1 = world_to_zone_norm(-12050.29, 269.77, zone)
        c2 = world_to_zone_norm(-12031.72, 258.87, zone)
        box = (0.28, 0.35, 0.19, 0.25)

        def _run_case(mode):
            clk = [100.0]
            seq = [1]
            pos = [p_start]
            facing = [heading_to(p_start, c0, ratio)]
            w_legs = [0]
            unstuck_calls = []
            replan_calls = []

            def _cur_state(**_kw):
                seq[0] += 1
                return make_state(
                    seq=seq[0],
                    game_ms=int(clk[0] * 1000),
                    map_id=map_id,
                    zone_hash=zone,
                    subzone_hash=5381,
                    level=34,
                    pos_x=pos[0][0],
                    pos_y=pos[0][1],
                    facing=facing[0],
                    health=993,
                    max_health=993,
                    power=2000,
                    max_power=2000,
                    combat=False,
                    frost_armor=True,
                    arcane_intellect=True,
                    has_water=True,
                    has_food=True,
                )

            class _StepLease:
                def __init__(self, fn, duration_s=0.1, **_kw):
                    self.fn = fn
                    self._ticks = 0

                    class _Exp:
                        def wait(_self, _dt=0.0):
                            self._ticks += 1
                            clk[0] += 0.25
                            if w_legs[0] == 1 and self._ticks == 1:
                                pos[0] = p_stall1
                            elif w_legs[0] == 2 and self._ticks == 1:
                                # Substantial ~36 yd forward move to distinct obstacle #2
                                pos[0] = p_stall2
                            elif w_legs[0] == 3 and self._ticks == 1:
                                pos[0] = c2 if mode == 'skip_corner' else p_detour
                            elif w_legs[0] == 4 and self._ticks == 1:
                                pos[0] = c0 if mode == 'skip_corner' else c1
                            elif w_legs[0] == 5 and self._ticks == 1:
                                pos[0] = c1 if mode == 'skip_corner' else c2
                            elif w_legs[0] == 6 and self._ticks == 1:
                                pos[0] = c2 if mode == 'skip_corner' else c0
                            elif w_legs[0] >= 7 and self._ticks == 1:
                                pos[0] = c0 if mode == 'skip_corner' else c1
                            return self._ticks > 8

                    self.expired = _Exp()

                def __enter__(self):
                    self.fn(True)
                    w_legs[0] += 1
                    return self

                def __exit__(self, *_exc):
                    self.fn(False)

            rt = Mock(
                running=True,
                running_for_combat=True,
                observed_max_power=2000,
                bag_slot_recovery_events=[],
                report={},
                telemetry=None,
            )
            rt.clock = lambda: clk[0]
            rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
            rt.phase = lambda *_a, **_kw: None
            rt.persist = lambda **_kw: None
            rt.send_key = lambda *_a, **_kw: None
            rt.multiple_attackers = lambda *_a, **_kw: False
            rt.read = _cur_state
            rt.read_fast = _cur_state
            rt.wait_ready = _cur_state
            rt.latest = _cur_state()

            def fake_unstuck(st, **kw):
                unstuck_calls.append(dict(pos=pos[0], kw=kw))
                if len(unstuck_calls) == 1:
                    pos[0] = p_after1
                    return dict(
                        ok=True, stage='layer1_jump', method='jump_forward', side=None,
                        moved=round(world_dist(p_stall1, p_after1, ratio), 6),
                        jump_moved=round(world_dist(p_stall1, p_after1, ratio), 6),
                        origin=list(p_stall1), after_pos=list(p_after1), state=_cur_state(), attempts=[],
                    )
                # 2nd obstacle fails local unstuck -> must trigger in-patrol 3D Detour recovery!
                return dict(
                    ok=False, stage='layer1_failed', method='strafe_right', side='right',
                    moved=0.0, jump_moved=0.0, origin=list(pos[0]), after_pos=list(pos[0]),
                    state=_cur_state(), attempts=[],
                )

            def fake_replan(a, b):
                replan_calls.append((a, b))
                # Off-route pre-check from p_start/p_after1 fails (simulating active hazard),
                # then from p_stall2 succeeds with 3D detour around tree (to active corner c1,
                # or skipping forward to c2).
                if world_dist(a, p_stall2, ratio) <= yards_to_norm_radius(3.0, zone):
                    if mode == 'detour_same_corner' and world_dist(b, c1, ratio) <= yards_to_norm_radius(2.0, zone):
                        return (p_detour, c1)
                    if mode == 'skip_corner' and world_dist(b, c2, ratio) <= yards_to_norm_radius(2.0, zone):
                        return (c2,)
                return ()

            cfg = PatrolConfig(
                waypoints=(c0, c1, c2),
                zone_hash=zone,
                bounds_box=box,
                allowed_subzones=None,
                max_laps=1,
                time_budget_s=25.0,
                arrival_radius=yards_to_norm_radius(4.0, zone),
                steer_while_running=False,
                enable_nameplate_scan=False,
                enable_cautious_scan=False,
                use_consumables=False,
                route_leg_allowed=lambda _a, _b: True,
                route_leg_replan=fake_replan,
                target_policy=TargetPolicy(min_level=33, max_level=36),
            )
            with patch('wowclient.patrol.attempt_detour_unstuck', side_effect=fake_unstuck), \
                    patch('wowclient.patrol.turn_to', side_effect=lambda h, s, **_kw: (dict(s, facing=h), [])), \
                    patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                    patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: _cur_state()):
                summary = run_patrol(
                    rt, cfg,
                    escape_heading_fn=lambda _s: 0.0,
                    escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                    lease_type=_StepLease,
                )
            return summary, unstuck_calls, replan_calls

        # A: Distinct obstacle #2 gets a fresh unstuck attempt, then in-patrol 3D detour recovers c1!
        sum_a, unstuck_a, _ = _run_case('detour_same_corner')
        self.assertEqual(sum_a['result'], 'max_laps_complete', sum_a)
        self.assertEqual(len(unstuck_a), 2, 'Distinct obstacle 36yd later must get its own unstuck attempt')
        rec_a = [i for i in sum_a['incidents'] if i.get('kind') == 'stall_3d_replan_recovered']
        self.assertEqual(len(rec_a), 1, sum_a['incidents'])
        self.assertEqual(rec_a[0]['mode'], 'nav3d_current_corner')
        self.assertEqual(rec_a[0]['from_corner'], 1)
        self.assertEqual(rec_a[0]['to_corner'], 1)
        self.assertEqual([i for i in sum_a['incidents'] if i.get('kind') == 'route_stalled'], [])

        # B: When current corner c1 has no 3D path, in-patrol 3D recovery skips cleanly to c2!
        sum_b, unstuck_b, _ = _run_case('skip_corner')
        self.assertEqual(sum_b['result'], 'max_laps_complete', sum_b)
        self.assertEqual(len(unstuck_b), 2)
        rec_b = [i for i in sum_b['incidents'] if i.get('kind') == 'stall_3d_replan_recovered']
        self.assertEqual(len(rec_b), 1, sum_b['incidents'])
        self.assertEqual(rec_b[0]['mode'], 'nav3d_skip_corner')
        self.assertEqual(rec_b[0]['from_corner'], 1)
        self.assertEqual(rec_b[0]['to_corner'], 2)

    def test_patrol_rejoin_avoids_duplicate_nav3d_call_and_retries_after_hazard_expiry(self):
        from unittest.mock import Mock, patch
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, world_to_zone_norm, yards_to_norm_radius, zone_map_id
        from wowclient.patrol import PatrolConfig, make_box_bounds, run_patrol
        from wowclient.targeting import TargetPolicy

        zone = HASH_ZONE_STRANGLETHORN
        map_id = zone_map_id(zone)
        p_off = world_to_zone_norm(-12112.93, 165.71, zone)
        p_mid = world_to_zone_norm(-12138.67, 256.00, zone)
        c0 = world_to_zone_norm(-12139.63, 256.71, zone)
        c1 = world_to_zone_norm(-12066.51, 277.96, zone)
        c2 = world_to_zone_norm(-12050.29, 269.77, zone)
        box = (0.28, 0.35, 0.19, 0.25)

        clk = [100.0]
        seq = [1]
        replan_calls = [0]
        nav3d_calls = [0]

        class _FakeNav3D:
            def available(self):
                return True

            def plan_path_norm(self, *args, **kwargs):
                nav3d_calls[0] += 1
                return dict(ok=False, slope_ok=False, waypoints_norm=[])

        def fake_replan(_a, _b):
            replan_calls[0] += 1
            return ()

        def _cur_state(**_kw):
            seq[0] += 1
            clk[0] += 0.05
            return make_state(
                seq=seq[0],
                game_ms=int(clk[0] * 1000),
                map_id=map_id,
                zone_hash=zone,
                subzone_hash=5381,
                level=34,
                pos_x=p_off[0],
                pos_y=p_off[1],
                facing=0.0,
                health=993,
                max_health=993,
                power=2000,
                max_power=2000,
                combat=False,
                frost_armor=True,
                arcane_intellect=True,
                has_water=True,
                has_food=True,
            )

        rt = Mock(
            running=True,
            running_for_combat=True,
            observed_max_power=2000,
            bag_slot_recovery_events=[],
            report={},
        )
        rt.clock = lambda: clk[0]
        rt.sleep = lambda dt: clk.__setitem__(0, clk[0] + dt)
        rt.phase = lambda *_a, **_kw: None
        rt.persist = lambda **_kw: None

        def _stop_on_key(*_a, **_kw):
            rt.running = False

        rt.send_key = _stop_on_key
        rt.multiple_attackers = lambda *_a, **_kw: False
        rt.read = _cur_state
        rt.read_fast = _cur_state
        rt.wait_ready = _cur_state
        rt.latest = _cur_state()

        cfg = PatrolConfig(
            waypoints=(c0, c1, c2),
            zone_hash=zone,
            bounds_box=box,
            allowed_subzones=None,
            max_laps=1,
            time_budget_s=5.0,
            arrival_radius=yards_to_norm_radius(4.0, zone),
            enable_nameplate_scan=False,
            enable_cautious_scan=False,
            use_consumables=False,
            nav3d=_FakeNav3D(),
            route_leg_replan=fake_replan,
            target_policy=TargetPolicy(min_level=33, max_level=36),
        )
        with patch('wowclient.patrol.turn_to', side_effect=lambda h, s, **_kw: (dict(s, facing=h), [])), \
                patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda _rt, s, **_kw: dict(after=s)), \
                patch('wowclient.patrol.rest_until_ready', side_effect=lambda _rt, **_kw: _cur_state()):
            summary = run_patrol(
                rt, cfg,
                escape_heading_fn=lambda _s: 0.0,
                escape_bounds_fn=make_box_bounds(box, zone_hash=zone, allowed_subzones=None),
                lease_type=InstantLease,
            )
        # route_leg_replan ran once, and nav3d.plan_path_norm was NOT redundantly called again!
        self.assertEqual(replan_calls[0], 1, summary)
        self.assertEqual(nav3d_calls[0], 0, 'Must not double-invoke nav3d.plan_path_norm after route_leg_replan fails')
        # Off-route key tracks hazard state cleanly
        off_keys = list((summary.get('offroute_replan_attempts') or {}).keys())
        self.assertEqual(len(off_keys), 1, off_keys)
        self.assertTrue(off_keys[0].startswith('0:0:'), off_keys)

    def test_nav3d_long_range_multihop_rejoin_avoids_forbidden_box_hr031(self):
        """Long-range (300-700 yd) plan_multihop_rejoin_world must strictly reject box-crossing
        direct/lateral paths (HR-031) and weave cleanly around forbidden boxes via macro-step A*."""
        from wowclient.nav3d import (
            Detour3DNavigator,
            path_forbidden_box_hits,
            validate_execution_path,
        )

        def _flat_query(p1, p2, map_id):
            steps = 5
            return [
                (
                    round(p1[0] + (p2[0] - p1[0]) * i / steps, 2),
                    round(p1[1] + (p2[1] - p1[1]) * i / steps, 2),
                    10.0,
                )
                for i in range(steps + 1)
            ]

        nav = Detour3DNavigator(query_fn=_flat_query, exclusions=[], bypass_cache_path=None)
        boxes = [(150.0, 350.0, -140.0, 140.0)]
        res = nav.plan_multihop_rejoin_world(
            (0.0, 0.0, 10.0),
            [(550.0, 0.0, 10.0)],
            map_id=0,
            max_slope_deg=44.0,
            forbidden_boxes_world=boxes,
        )
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['slope_ok'], res)
        self.assertEqual(res['box_hits'], 0, res)
        self.assertEqual(res['exclusion_hits'], 0, res)
        self.assertLessEqual(res['max_slope_deg'], 44.0, res)
        self.assertEqual(path_forbidden_box_hits(res['waypoints_world'], boxes), [])
        chk = validate_execution_path(res['waypoints_world'], 0, [], 44.0)
        self.assertTrue(chk['ok'], chk)

        # HR-031 hard rejection: start inside forbidden box must still fail immediately
        res_in = nav.plan_multihop_rejoin_world(
            (250.0, 0.0, 10.0),
            [(550.0, 0.0, 10.0)],
            map_id=0,
            forbidden_boxes_world=boxes,
        )
        self.assertFalse(res_in['ok'])
        self.assertEqual(res_in['reason'], 'start_in_forbidden_box')

    def test_field_session_stv_34_36_real_mmap_long_range_rejoin_from_revive_spot(self):
        """Regression for stv-nesingwary-34-36 at (-11927.1, -57.7) / norm (0.35706, 0.17827):
        nearest corner WP#5 sits under a canopy/steep-edge trap >180 yd away, so run_field_session
        must autonomously plan a valid HR-031-clean 3D Detour rejoin instead of failing
        approach_path_unavailable (no_path)."""
        from unittest.mock import Mock, patch
        from wowclient.constants import (
            HASH_ZONE_STRANGLETHORN,
            yards_to_norm_radius,
            zone_map_id,
            zone_norm_to_world,
            zone_xy_ratio,
        )
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.nav3d import (
            DEFAULT_MMAPS_DIR,
            Detour3DNavigator,
            path_exclusion_hits,
            path_forbidden_box_hits,
            validate_execution_path,
        )
        from wowclient.navigation import world_dist
        from wowclient.patrol import _segment_hits_exclusion_boxes

        prof = load_field_profile('stv-nesingwary-34-36')
        zone = HASH_ZONE_STRANGLETHORN
        map_id = zone_map_id(zone)
        ratio = zone_xy_ratio(zone)
        nav = Detour3DNavigator(
            mmaps_dir=DEFAULT_MMAPS_DIR,
            exclusions=prof['exclusions'],
            bypass_cache_path=None,
        )
        if not nav.available():
            self.skipTest('Detour3DNavigator real mmaps unavailable on this host')

        start_n = (0.3570611123826963, 0.1782711528191043)
        start_w = zone_norm_to_world(*start_n, zone)
        fboxes = tuple(
            (min(wa[0], wb[0]), max(wa[0], wb[0]), min(wa[1], wb[1]), max(wa[1], wb[1]))
            for bx0, bx1, by0, by1 in prof['boxes']
            for wa, wb in ((zone_norm_to_world(bx0, by0, zone), zone_norm_to_world(bx1, by1, zone)),)
        )

        # Part A: Direct plan_multihop_rejoin_world on real .mmap
        sorted_idx = sorted(range(len(prof['points'])), key=lambda i: world_dist(start_n, prof['points'][i], ratio))
        cands_w = [tuple(prof['world'][i]) for i in sorted_idx[:5]] + [tuple(prof['world'][0])]
        mh = nav.plan_multihop_rejoin_world(
            start_w,
            cands_w,
            map_id=map_id,
            max_slope_deg=float(prof.get('max_slope_deg', 44.0)),
            epsilon_yd=2.0,
            forbidden_boxes_world=fboxes,
            time_budget_s=14.0,
        )
        self.assertTrue(mh['ok'], mh)
        self.assertTrue(mh['slope_ok'], mh)
        self.assertLessEqual(mh['max_slope_deg'], float(prof.get('max_slope_deg', 44.0)), mh)
        self.assertEqual(mh['box_hits'], 0, mh)
        self.assertEqual(path_forbidden_box_hits(mh['waypoints_world'], fboxes), [])
        chk = validate_execution_path(
            mh['waypoints_world'], map_id, prof['exclusions'], float(prof.get('max_slope_deg', 44.0)),
        )
        self.assertTrue(chk['ok'], chk)

        # Part B: Full run_field_session (start_at_origin=False) with real Detour3DNavigator
        st = dict(
            zone_hash=zone,
            map_id=map_id,
            pos_x=start_n[0],
            pos_y=start_n[1],
            dead=False,
            combat=False,
            health=993,
            max_health=993,
            power=2367,
            max_power=2367,
            level=34,
            known_spells=[116, 120, 122, 133, 168, 759, 1459, 1953, 2136, 6143, 12051, 12472],
            enemy_nameplates_on=True,
            nameplate_cvar_telemetry=True,
            has_unspent_talents=False,
            player_guid='0x000000000000000F',
        )
        rt = Mock(clock=lambda: 100.0, running=True, report={}, latest=st)
        rt.wait_ready.return_value = st
        approach_wps = []
        patrol_starts = []

        def _fake_patrol(_rt, cfg, **_kw):
            if cfg.max_laps == 1:
                approach_wps.extend(cfg.waypoints)
                return dict(result='max_laps_complete', final=st)
            patrol_starts.append(cfg.waypoints[0])
            return dict(result='time_budget_complete', final=st)

        with patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol), \
                patch('wowclient.field_session.ensure_safe_finish',
                      return_value=dict(result='character_selection_confirmed')):
            rep = run_field_session(rt, prof, budget_s=120.0, navigator=nav, start_at_origin=False)

        self.assertEqual(rep['task_result'], 'time_budget_complete', rep)
        self.assertTrue(rep.get('multihop_rejoins'), rep)
        self.assertGreaterEqual(len(approach_wps), 1)
        self.assertEqual(len(patrol_starts), 1)
        self.assertLessEqual(
            world_dist(approach_wps[-1], patrol_starts[0], ratio),
            yards_to_norm_radius(4.0, zone),
        )
        chain_n = [start_n] + approach_wps
        for a_n, b_n in zip(chain_n[:-1], chain_n[1:]):
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']))
        chain_w = [zone_norm_to_world(*p, zone) for p in chain_n]
        self.assertEqual(path_exclusion_hits(chain_w, map_id, prof['exclusions']), [])

        # Part C: Even without plan_multihop_rejoin_world, open-field fallback reaches a valid corner
        class _NoMultihopNav:
            def available(self):
                return nav.available()

            def plan_path_norm(self, *args, **kwargs):
                return nav.plan_path_norm(*args, **kwargs)

        rt_fb = Mock(clock=lambda: 100.0, running=True, report={}, latest=st)
        rt_fb.wait_ready.return_value = st
        fb_approach = []
        fb_patrol = []

        def _fake_patrol_fb(_rt, cfg, **_kw):
            if cfg.max_laps == 1:
                fb_approach.extend(cfg.waypoints)
                return dict(result='max_laps_complete', final=st)
            fb_patrol.append(cfg.waypoints[0])
            return dict(result='time_budget_complete', final=st)

        with patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol_fb), \
                patch('wowclient.field_session.ensure_safe_finish',
                      return_value=dict(result='character_selection_confirmed')):
            rep_fb = run_field_session(
                rt_fb, prof, budget_s=120.0, navigator=_NoMultihopNav(), start_at_origin=False,
            )

        self.assertEqual(rep_fb['task_result'], 'time_budget_complete', rep_fb)
        self.assertGreaterEqual(len(fb_approach), 1)
        self.assertEqual(len(fb_patrol), 1)
        chain_fb = [start_n] + fb_approach
        for a_n, b_n in zip(chain_fb[:-1], chain_fb[1:]):
            self.assertFalse(_segment_hits_exclusion_boxes(a_n, b_n, prof['boxes']))


if __name__ == '__main__':
    unittest.main()
