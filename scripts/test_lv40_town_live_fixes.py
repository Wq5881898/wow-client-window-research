"""Offline regression tests for the 6 Lv40 Asf Theramore live preparation fixes.

Covers (strictly offline mocks; never touches Wow.exe or live windows):
  1. `cli.cmd_hearth`: same-zone hearth (`dest_hash == start_zone`) requires real
     coordinate displacement `> 0.05` instead of false `already_arrived`.
  2. `cli._walk_to_mailbox_if_needed`: Theramore Inn indoor exit uses
     `THERAMORE_INN_JANENE_TO_PLAZA[:6]` with `nav3d=None` (prevents 2D roof snap Z=31.7).
  3. `town.MAILBOX_MAX_SCREEN_Y == 820` & `MAILBOX_PROFILES['theramore'].scan_points`
     cover close-camera low-Y mailbox points outside Theramore Inn.
  4. `cli.cmd_sell_junk --merchant piter --walk-to-vendor` & `cli.cmd_town --theramore`:
     inn/mailbox -> plaza -> Piter 3D route, Foothold Citadel (`subzone_hash == 53274`)
     archway reverse exit, and `epsilon_yd=0.5` town 3D lead-in to `THERAMORE_FM_TO_TOWER`.
  5. `action_bar_sync` + `spellbook`: `builtin_detect_kinds`, `read_merchant_status()`,
     `VK_B` backpack open to wake bag probe, WorldFrame (`24312`) cursor clear, and
     `bind_spells_to_bar` per-slot + `finally` cursor clearing.
  6. `field_session.run_field_session`: OOC alive `enemy_nameplates_on == False`
     auto-taps `VK_V` to self-heal before running `validate_live_character_parity`.
"""
from __future__ import annotations

from contextlib import contextmanager
import inspect
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient import cli
from wowclient.action_bar_sync import (
    _clear_displaced_cursor_zero_chat,
    _discover_bag_item_zero_chat,
)
from wowclient.constants import (
    DUSTWALLOW_XY_RATIO,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_TANARIS,
    VK_B,
    VK_V,
)
from wowclient.field_session import load_field_profile, run_field_session
from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller
from wowclient.recovery import cast_hearthstone_guarded
from wowclient.spellbook import VK_P, bind_spells_to_bar
from wowclient.narrow_route import get_indoor_route
from wowclient.town import (
    DEFAULT_FLIGHT_MASTER_SCAN_POINTS,
    MAILBOX_MAX_SCREEN_Y,
    MAILBOX_PROFILES,
    RO_STRIP_KIND_BAG_BAR,
    RO_STRIP_KIND_BAG_PAGE,
    RO_STRIP_KIND_MERCHANT_STATUS,
    THERAMORE_FM_TO_PITER,
    THERAMORE_FM_TO_TOWER,
    THERAMORE_INN_JANENE_TO_PLAZA,
    ReadOnlyLuaMerchantScanner,
    get_mailbox_profile,
    interact_with_mailbox,
)
from wowclient.constants import world_to_zone_norm, yards_to_norm_radius, zone_norm_to_world


def _make_live_runtime_ctx(rt):
    @contextmanager
    def _cm(*_args, **_kwargs):
        yield rt

    return _cm


def _base_cli_runtime(states=None):
    frames = list(states or [{'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.665, 'pos_y': 0.452, 'dead': False, 'combat': False}])
    idx = [0]
    now = [100.0]

    def _next_state(**_kw):
        st = frames[min(idx[0], len(frames) - 1)]
        idx[0] += 1
        return dict(st)

    rt = SimpleNamespace(
        running=True,
        report={},
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
        wait_ready=_next_state,
        read=_next_state,
        phase=lambda *_a, **_kw: None,
        persist=lambda **_kw: None,
        send_key=lambda *_a, **_kw: None,
        io=SimpleNamespace(capture=lambda *_a, **_kw: None, directory=Path('results/fake')),
        telemetry=SimpleNamespace(capture=lambda *_a, **_kw: None, display_check=lambda: {'ready': True}),
    )
    return rt


# ---------------------------------------------------------------------------
# 1. cli.cmd_hearth: same-zone hearthstone displacement guard
# ---------------------------------------------------------------------------
class TestFix1CmdHearthSameZoneDisplacement(unittest.TestCase):
    def _make_hearth_args(self, **overrides):
        base = dict(
            dest_zone='theramore',
            dest_zone_hash=None,
            escape_zone='dustwallow',
            player_guid=None,
            port=None,
            restore_foreground=False,
            max_attempts=2,
            cast_wait=13.0,
            load_wait=25.0,
            out=None,
            enter_first=False,
            after='none',
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_same_zone_hearth_requires_displacement_over_0_05(self):
        """Dustwallow oozes -> Theramore Inn (both HASH_ZONE_DUSTWALLOW) must NOT
        treat initial position or <=0.05 jitter as arrived, and must succeed once
        either pos_x or pos_y moves by > 0.05."""
        start_state = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'pos_x': 0.420,
            'pos_y': 0.350,
            'dead': False,
            'combat': False,
        }
        rt = _base_cli_runtime([start_state])
        captured = {}

        def fake_cast_hearth(runtime, *, arrived_fn, **_kw):
            captured['arrived_fn'] = arrived_fn
            return {'ok': True, 'reason': 'arrived', 'attempts': 1}

        args = self._make_hearth_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.cast_hearthstone_guarded', side_effect=fake_cast_hearth):
            rc = cli.cmd_hearth(args)

        self.assertEqual(rc, 0)
        arrived_fn = captured['arrived_fn']

        # Same position in same zone -> NOT arrived (prevents false `already_arrived`)
        self.assertFalse(arrived_fn(dict(start_state)))
        # Small jitter <= 0.05 on both axes -> still NOT arrived
        self.assertFalse(arrived_fn({
            'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.469, 'pos_y': 0.399, 'dead': False,
        }))
        # Dead in destination zone -> NOT arrived
        self.assertFalse(arrived_fn({
            'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.665, 'pos_y': 0.452, 'dead': True,
        }))
        # Wrong zone even with huge displacement -> NOT arrived
        self.assertFalse(arrived_fn({
            'zone_hash': HASH_ZONE_TANARIS, 'pos_x': 0.665, 'pos_y': 0.452, 'dead': False,
        }))
        # Real X displacement > 0.05 in destination zone -> arrived
        self.assertTrue(arrived_fn({
            'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.471, 'pos_y': 0.350, 'dead': False,
        }))
        # Real Y displacement > 0.05 in destination zone -> arrived
        self.assertTrue(arrived_fn({
            'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.420, 'pos_y': 0.401, 'dead': False,
        }))
        # Realistic Theramore Inn arrival coordinates -> arrived
        self.assertTrue(arrived_fn({
            'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.665, 'pos_y': 0.452, 'dead': False,
        }))

    def test_cross_zone_hearth_accepts_destination_zone_without_xy_threshold(self):
        """Tanaris -> Theramore (start_zone != dest_hash) arrives immediately on dest_hash."""
        start_state = {
            'zone_hash': HASH_ZONE_TANARIS,
            'pos_x': 0.665,
            'pos_y': 0.452,
            'dead': False,
            'combat': False,
        }
        rt = _base_cli_runtime([start_state])
        captured = {}

        def fake_cast_hearth(runtime, *, arrived_fn, **_kw):
            captured['arrived_fn'] = arrived_fn
            return {'ok': True, 'reason': 'arrived', 'attempts': 1}

        args = self._make_hearth_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.cast_hearthstone_guarded', side_effect=fake_cast_hearth):
            rc = cli.cmd_hearth(args)

        self.assertEqual(rc, 0)
        arrived_fn = captured['arrived_fn']
        self.assertFalse(arrived_fn(dict(start_state)))
        # Even with identical normalized XY in the destination zone, cross-zone arrival is True
        self.assertTrue(arrived_fn({
            'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': 0.665, 'pos_y': 0.452, 'dead': False,
        }))

    def test_same_zone_hearth_does_not_short_circuit_cast_hearthstone_guarded(self):
        """End-to-end check with real `cast_hearthstone_guarded`: same-zone start
        must actually cast Hearthstone (not return `already_arrived`) and succeed
        once the teleport moves the character > 0.05."""
        start_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'pos_x': 0.420,
            'pos_y': 0.350,
            'dead': False,
            'combat': False,
            'health': 1500,
            'max_health': 1500,
        }
        inn_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'pos_x': 0.665,
            'pos_y': 0.452,
            'dead': False,
            'combat': False,
            'health': 1500,
            'max_health': 1500,
        }
        cast_called = []
        teleported = [False]
        rt = _base_cli_runtime([start_st])
        rt.read = lambda allow_ui_open=True: dict(inn_st if teleported[0] else start_st)
        rt.wait_ready = lambda **_kw: dict(start_st)

        def fake_send_hearth(_rt):
            cast_called.append(True)
            teleported[0] = True
            return {'ok': True}

        def fake_guarded_wait(_rt, _dur, *, stop_fn=None, **_kw):
            st = rt.read()
            if stop_fn and stop_fn(st):
                return {'reason': 'stop_condition', 'state': st, 'ambushed': False}
            return {'reason': 'elapsed', 'state': st, 'ambushed': False}

        def run_real_hearth(runtime, *, arrived_fn, **_kw):
            with mock.patch('wowclient.recovery.guarded_wait', side_effect=fake_guarded_wait):
                return cast_hearthstone_guarded(
                    runtime,
                    arrived_fn=arrived_fn,
                    max_attempts=1,
                    send_hearth_fn=fake_send_hearth,
                )

        args = self._make_hearth_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.cast_hearthstone_guarded', side_effect=run_real_hearth):
            rc = cli.cmd_hearth(args)

        self.assertEqual(rc, 0)
        self.assertEqual(len(cast_called), 1)
        self.assertEqual(rt.report['hearth']['reason'], 'arrived')
        self.assertNotEqual(rt.report['hearth']['reason'], 'already_arrived')


# ---------------------------------------------------------------------------
# 2. cli._walk_to_mailbox_if_needed: Theramore Inn indoor doorway exit
# ---------------------------------------------------------------------------
class TestFix2TheramoreInnMailboxExit(unittest.TestCase):
    def _state_at_world(self, wx, wy):
        nx, ny = world_to_zone_norm(wx, wy, HASH_ZONE_DUSTWALLOW)
        return {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'pos_x': nx,
            'pos_y': ny,
            'dead': False,
            'combat': False,
        }

    def test_inside_theramore_inn_exits_door_with_nav3d_none_and_reaches_mailbox(self):
        """Standing inside Theramore Inn (-3620, -4455) walks THERAMORE_INN_JANENE_TO_PLAZA[:6]
        with nav3d=None, trim_start=False, detour_strafe=False, and stops once <=3.5 yd."""
        spec = get_mailbox_profile('theramore')
        start_st = self._state_at_world(-3620.0, -4455.0)
        after_door_st = self._state_at_world(spec.stand_world_xy[0] + 1.0, spec.stand_world_xy[1] - 1.0)
        rt = _base_cli_runtime([start_st])

        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(after_door_st)}

        fake_nav = mock.Mock()
        with mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk):
            res = cli._walk_to_mailbox_if_needed(rt, spec, walk_timeout=90.0)

        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'reached_after_inn_exit')
        self.assertLessEqual(res['dist_yd'], 3.5)
        self.assertEqual(len(walk_calls), 1)
        wps, kw = walk_calls[0]
        self.assertEqual(wps, tuple(THERAMORE_INN_JANENE_TO_PLAZA[:6]))
        self.assertIsNone(kw['nav3d'])
        self.assertFalse(kw['trim_start'])
        self.assertFalse(kw['detour_strafe'])
        self.assertFalse(kw['cast_armor'])
        self.assertAlmostEqual(kw['arrival_radius'], yards_to_norm_radius(1.6, HASH_ZONE_DUSTWALLOW))
        self.assertAlmostEqual(kw['max_step_s'], 0.45)
        self.assertAlmostEqual(kw['timeout'], 60.0)
        fake_nav.plan_path_norm.assert_not_called()

    def test_inside_theramore_inn_continues_outdoor_leg_when_door_exit_still_over_3_5_yd(self):
        """If doorway exit finishes >3.5 yd from mailbox stand point, follows up with
        the outdoor nav3d walk to stand_world_xy."""
        spec = get_mailbox_profile('theramore')
        start_st = self._state_at_world(-3624.0, -4462.0)
        porch_st = self._state_at_world(-3616.0, -4443.0)  # 5.5 yd away from (-3616.0, -4437.5)
        final_st = self._state_at_world(spec.stand_world_xy[0], spec.stand_world_xy[1])
        rt = _base_cli_runtime([start_st])

        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            if len(walk_calls) == 1:
                return {'result': 'completed', 'final': dict(porch_st)}
            return {'result': 'completed', 'final': dict(final_st)}

        fake_nav = mock.Mock()
        mid_norm = world_to_zone_norm(-3616.0, -4440.0, HASH_ZONE_DUSTWALLOW)
        fake_nav.plan_path_norm.return_value = {'ok': True, 'waypoints_norm': [mid_norm]}

        with mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk):
            res = cli._walk_to_mailbox_if_needed(rt, spec, walk_timeout=80.0)

        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], 'completed')
        self.assertTrue(res['nav3d_used'])
        self.assertIsNotNone(res['inn_exit'])
        self.assertEqual(len(walk_calls), 2)
        # First call: indoor doorway exit with nav3d=None
        self.assertEqual(walk_calls[0][0], tuple(THERAMORE_INN_JANENE_TO_PLAZA[:6]))
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        # Second call: outdoor leg with nav3d enabled
        self.assertIs(walk_calls[1][1]['nav3d'], fake_nav)
        fake_nav.plan_path_norm.assert_called_once()

    def test_inside_theramore_inn_aborts_when_door_exit_fails(self):
        spec = get_mailbox_profile('theramore')
        start_st = self._state_at_world(-3620.0, -4455.0)
        rt = _base_cli_runtime([start_st])

        fake_nav = mock.Mock()
        with mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', return_value={'result': 'timeout', 'final': start_st}) as m_walk:
            res = cli._walk_to_mailbox_if_needed(rt, spec)

        self.assertFalse(res['ok'])
        self.assertEqual(res['result'], 'inn_exit_timeout')
        self.assertEqual(m_walk.call_count, 1)
        fake_nav.plan_path_norm.assert_not_called()

    def test_outdoor_theramore_skips_indoor_doorway_exit(self):
        """Standing outdoors at (-3616.0, -4443.0) (y > -4446.5) does NOT run inn doorway exit."""
        spec = get_mailbox_profile('theramore')
        outdoor_st = self._state_at_world(-3616.0, -4443.0)
        final_st = self._state_at_world(spec.stand_world_xy[0], spec.stand_world_xy[1])
        rt = _base_cli_runtime([outdoor_st])

        fake_nav = mock.Mock()
        fake_nav.plan_path_norm.return_value = {'ok': False}
        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(final_st)}

        with mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk):
            res = cli._walk_to_mailbox_if_needed(rt, spec)

        self.assertTrue(res['ok'])
        self.assertIsNone(res['inn_exit'])
        self.assertEqual(len(walk_calls), 1)
        self.assertIs(walk_calls[0][1]['nav3d'], fake_nav)


# ---------------------------------------------------------------------------
# 3. town.py: MAILBOX_MAX_SCREEN_Y = 820 & theramore mailbox scan_points
# ---------------------------------------------------------------------------
class TestFix3TheramoreMailboxLowCameraScan(unittest.TestCase):
    def test_mailbox_max_screen_y_and_theramore_profile_scan_points(self):
        self.assertEqual(MAILBOX_MAX_SCREEN_Y, 820)
        spec = MAILBOX_PROFILES['theramore']
        low_pts = [(sx, sy) for sx, sy in spec.scan_points if sy > 600]
        self.assertGreaterEqual(len(low_pts), 6)
        self.assertIn((1080, 680), spec.scan_points)
        self.assertIn((1070, 740), spec.scan_points)
        self.assertIn((960, 720), spec.scan_points)
        # All Theramore scan points must pass the MAILBOX_MAX_SCREEN_Y filter
        for sx, sy in spec.scan_points:
            self.assertLessEqual(sy, MAILBOX_MAX_SCREEN_Y)

    def test_interact_with_mailbox_attempts_low_y_points_up_to_820_and_rejects_above_820(self):
        spec = get_mailbox_profile('theramore')
        nx, ny = world_to_zone_norm(spec.stand_world_xy[0], spec.stand_world_xy[1], HASH_ZONE_DUSTWALLOW)
        mb_heading = math.atan2(
            spec.world_xy[1] - spec.stand_world_xy[1],
            spec.world_xy[0] - spec.stand_world_xy[0],
        ) % math.tau

        frame_n = [1]
        now = [10.0]

        def fake_read(**_kw):
            frame_n[0] += 1
            return {
                'frame_num': frame_n[0],
                'zone_hash': HASH_ZONE_DUSTWALLOW,
                'pos_x': nx,
                'pos_y': ny,
                'facing': mb_heading,
                'dead': False,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
                'player_guid': 12345,
            }

        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
            read=fake_read,
            phase=lambda *_a, **_kw: None,
            can_send_input=lambda **_kw: True,
            move_mouse_rel=lambda *_a, **_kw: None,
            click_mouse=lambda *_a, **_kw: None,
            tap_key=lambda *_a, **_kw: None,
            send_key=lambda *_a, **_kw: None,
        )

        # Case A: theramore profile opens on the second low-Y point (1070, 740)
        verify_calls = [0]

        def fake_verify(_st):
            verify_calls[0] += 1
            return verify_calls[0] >= 2

        with mock.patch('wowclient.town.aim_and_click', return_value=SimpleNamespace(ok=True, reason='clicked', steps=2)), \
             mock.patch('wowclient.town.ensure_telemetry_unoccluded_after_mailbox', return_value={'ok': True, 'taps': 0, 'state': fake_read()}):
            res = interact_with_mailbox(
                rt,
                mailbox='theramore',
                world_xy_fn=lambda s: zone_norm_to_world(s['pos_x'], s['pos_y'], HASH_ZONE_DUSTWALLOW),
                verify_open_fn=fake_verify,
            )

        self.assertTrue(res['ok'])
        self.assertEqual([a['screen_pt'] for a in res['attempts']], [[1080, 680], [1070, 740]])

        # Case B: points strictly above 820 are still filtered out
        res_high = interact_with_mailbox(
            rt,
            scan_points=((960, 821), (1080, 900)),
        )
        self.assertFalse(res_high['ok'])
        self.assertEqual(res_high['reason'], 'no_safe_scan_points')


# ---------------------------------------------------------------------------
# 4. cli.cmd_sell_junk (Piter 3D route) & cli.cmd_town --theramore (Citadel exit + lead-in)
# ---------------------------------------------------------------------------
class TestFix4TheramorePiterAndTowerRouting(unittest.TestCase):
    def _state_at_world(self, wx, wy, *, subzone_hash=55929):
        nx, ny = world_to_zone_norm(wx, wy, HASH_ZONE_DUSTWALLOW)
        return {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': subzone_hash,
            'pos_x': nx,
            'pos_y': ny,
            'facing': 0.0,
            'dead': False,
            'combat': False,
        }

    def _make_sell_junk_args(self, **overrides):
        base = dict(
            merchant='piter',
            npc=None,
            face_heading=None,
            zone=None,
            player_guid=None,
            port=None,
            restore_foreground=False,
            walk_to_vendor=True,
            already_open=False,
            no_repair=False,
            keep_open=False,
            max_sales=12,
            budget=120.0,
            include_common=False,
            max_sell_quality=None,
            sell_profile=None,
            scanner_mode='builtin_addon',
            out=None,
            enter_first=False,
            after='none',
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def _make_town_theramore_args(self, **overrides):
        base = dict(
            theramore=True,
            action='train-mage',
            player_guid=None,
            port=None,
            restore_foreground=False,
            skip_walk_in=False,
            skip_walk_out=True,
            tower_start_idx=0,
            walk_timeout=90.0,
            max_trains=5,
            out=None,
            enter_first=False,
            after='none',
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_sell_junk_piter_from_deep_inn_prepends_inn_pts_and_uses_3d_plaza_plan(self):
        """Deep inside Theramore Inn (-3626, -4466) prepends 2 indoor lead points,
        exits with nav3d=None and trim_start=False, then plans plaza->Piter via nav3d."""
        deep_inn_st = self._state_at_world(-3626.0, -4466.0)
        plaza_st = self._state_at_world(-3669.34, -4465.62)
        piter_st = self._state_at_world(*zone_norm_to_world(*THERAMORE_FM_TO_PITER[-1], HASH_ZONE_DUSTWALLOW))
        rt = _base_cli_runtime([deep_inn_st, piter_st])

        fake_nav = mock.Mock()
        planned_world = [(-3669.34, -4465.62, 12.04), (-3710.0, -4490.0, 12.1), (-3735.0, -4510.0, 12.1)]
        fake_nav.plan_path_world.return_value = {'ok': True, 'waypoints_world': planned_world}

        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(plaza_st if len(walk_calls) == 1 else piter_st)}

        args = self._make_sell_junk_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.vendor_sell_junk', return_value={'result': 'sold_junk', 'sold': 2}):
            rc = cli.cmd_sell_junk(args)

        self.assertEqual(rc, 0)
        self.assertEqual(len(walk_calls), 2)

        # Call 1: Inn exit with 2 extra indoor lead points, nav3d=None, trim_start=False
        expected_lead = (
            world_to_zone_norm(-3628.27, -4464.27, HASH_ZONE_DUSTWALLOW),
            world_to_zone_norm(-3626.67, -4464.01, HASH_ZONE_DUSTWALLOW),
        )
        self.assertEqual(walk_calls[0][0], expected_lead + tuple(THERAMORE_INN_JANENE_TO_PLAZA))
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        self.assertFalse(walk_calls[0][1]['trim_start'])
        self.assertFalse(walk_calls[0][1]['detour_strafe'])

        # 3D plaza -> Piter path planned with map_id=1
        piter_w = zone_norm_to_world(*THERAMORE_FM_TO_PITER[-1], HASH_ZONE_DUSTWALLOW)
        fake_nav.plan_path_world.assert_called_once_with(
            (-3669.34, -4465.62, 12.04),
            (piter_w[0], piter_w[1], 12.1),
            map_id=1,
        )

        # Call 2: Plaza -> Piter using 3D planned waypoints and nav3d=fake_nav
        expected_piter_norm = tuple(
            world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in planned_world
        )
        self.assertEqual(walk_calls[1][0], expected_piter_norm)
        self.assertIs(walk_calls[1][1]['nav3d'], fake_nav)

    def test_sell_junk_piter_from_mailbox_sets_trim_start_true_and_falls_back_when_plan_fails(self):
        """Standing outside inn by mailbox (-3616.0, -4437.5): no extra inn_pts,
        inn_trim=True, and falls back to THERAMORE_FM_TO_PITER if 3D plaza plan fails."""
        mb_st = self._state_at_world(-3616.0, -4437.5)
        piter_st = self._state_at_world(*zone_norm_to_world(*THERAMORE_FM_TO_PITER[-1], HASH_ZONE_DUSTWALLOW))
        rt = _base_cli_runtime([mb_st, piter_st])

        fake_nav = mock.Mock()
        fake_nav.plan_path_world.return_value = {'ok': False}
        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(piter_st)}

        args = self._make_sell_junk_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.vendor_sell_junk', return_value={'result': 'no_junk_found'}):
            rc = cli.cmd_sell_junk(args)

        self.assertEqual(rc, 0)
        self.assertEqual(len(walk_calls), 2)
        self.assertEqual(walk_calls[0][0], tuple(THERAMORE_INN_JANENE_TO_PLAZA))
        self.assertTrue(walk_calls[0][1]['trim_start'])
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        # Fallback to THERAMORE_FM_TO_PITER when plaza_plan is not ok
        self.assertEqual(walk_calls[1][0], tuple(THERAMORE_FM_TO_PITER))
        self.assertIs(walk_calls[1][1]['nav3d'], fake_nav)

    def test_sell_junk_piter_inn_exit_failure_returns_error_early(self):
        inn_st = self._state_at_world(-3620.0, -4455.0)
        rt = _base_cli_runtime([inn_st])

        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=mock.Mock()), \
             mock.patch('wowclient.cli.walk_route_guarded', return_value={'result': 'timeout', 'final': inn_st}) as m_walk, \
             mock.patch('wowclient.cli.vendor_sell_junk') as m_sell:
            rc = cli.cmd_sell_junk(self._make_sell_junk_args())

        self.assertEqual(rc, 1)
        self.assertEqual(rt.report['sell_junk']['result'], 'walk_to_vendor_inn_exit_timeout')
        self.assertEqual(m_walk.call_count, 1)
        m_sell.assert_not_called()

    def test_sell_junk_piter_from_flight_master_skips_inn_exit(self):
        fm_w = zone_norm_to_world(*THERAMORE_FM_TO_PITER[0], HASH_ZONE_DUSTWALLOW)
        fm_st = self._state_at_world(*fm_w)
        rt = _base_cli_runtime([fm_st, fm_st])
        fake_nav = mock.Mock()
        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(fm_st)}

        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.vendor_sell_junk', return_value={'result': 'sold_junk'}):
            rc = cli.cmd_sell_junk(self._make_sell_junk_args())

        self.assertEqual(rc, 0)
        self.assertEqual(len(walk_calls), 1)
        self.assertEqual(walk_calls[0][0], tuple(THERAMORE_FM_TO_PITER))
        fake_nav.plan_path_world.assert_not_called()

    def test_cmd_town_theramore_exits_foothold_citadel_53274_and_plans_epsilon_0_5_lead_in(self):
        """Starting inside Foothold Citadel (`subzone_hash == 53274`) first walks the exact
        4-point reverse archway exit, then plans a 3D lead-in with `epsilon_yd=0.5` when
        > 12 yd from `THERAMORE_FM_TO_TOWER`, and disables `trim_start` on the combined route."""
        # Piter position inside Foothold Citadel (far from tower base > 75 yd)
        citadel_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 53274,
            'pos_x': 0.67405,
            'pos_y': 0.47895,
            'facing': 0.0,
            'dead': False,
            'combat': False,
        }
        # After citadel exit, simulate standing > 12 yd off THERAMORE_FM_TO_TOWER (e.g. plaza east)
        plaza_far_st = self._state_at_world(-3680.0, -4575.0, subzone_hash=55929)
        top_st = self._state_at_world(-3738.56, -4442.27, subzone_hash=55929)

        rt = _base_cli_runtime([citadel_st, top_st, top_st])
        fake_nav = mock.Mock()
        lead_world = [(-3680.0, -4575.0, 12.5), (-3700.0, -4540.0, 12.5)]
        fake_nav.plan_path_world.return_value = {'ok': True, 'waypoints_world': lead_world}

        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            if len(walk_calls) == 1:
                return {'result': 'completed', 'final': dict(plaza_far_st)}
            return {'result': 'completed', 'final': dict(top_st)}

        args = self._make_town_theramore_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.follow_indoor_route', return_value={'ok': True, 'steps': 30}), \
             mock.patch('wowclient.navigation.turn_to'), \
             mock.patch('wowclient.cli.train_at_mage_trainer', return_value={'result': 'trained', 'trained': 2}):
            rc = cli.cmd_town(args)

        self.assertEqual(rc, 0)
        # Call 1: exact 6-point reverse `theramore_vendor_piter_v1` Armory -> Front Door -> Plaza exit
        # with `nav3d=None` so Detour never clips Torq Ironblast's decorative gun rack.
        expected_citadel_exit = (
            (0.67428, 0.47962),
            (0.67641, 0.48175),
            (0.67834, 0.47962),
            (0.67719, 0.47610),
            (0.67468, 0.47131),
            (0.67168, 0.47352),
        )
        self.assertEqual(walk_calls[0][0], expected_citadel_exit)
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        self.assertAlmostEqual(
            walk_calls[0][1]['arrival_radius'],
            yards_to_norm_radius(1.6, HASH_ZONE_DUSTWALLOW),
        )
        self.assertAlmostEqual(walk_calls[0][1]['max_step_s'], 0.45)
        self.assertFalse(walk_calls[0][1]['trim_start'])

        # 3D lead-in planned with map_id=1, epsilon_yd=0.5
        fake_nav.plan_path_world.assert_called_once()
        plan_args, plan_kwargs = fake_nav.plan_path_world.call_args
        self.assertEqual(plan_kwargs.get('map_id'), 1)
        self.assertAlmostEqual(plan_kwargs.get('epsilon_yd'), 0.5)
        self.assertAlmostEqual(plan_args[0][2], 12.5)
        self.assertAlmostEqual(plan_args[1][2], 12.5)

        # Call 2: lead_norm prepended to THERAMORE_FM_TO_TOWER[best_i:] with trim_start=False
        plaza_far_w = zone_norm_to_world(plaza_far_st['pos_x'], plaza_far_st['pos_y'], HASH_ZONE_DUSTWALLOW)
        best_i = min(
            range(len(THERAMORE_FM_TO_TOWER)),
            key=lambda i: math.dist(
                plaza_far_w,
                zone_norm_to_world(*THERAMORE_FM_TO_TOWER[i], HASH_ZONE_DUSTWALLOW),
            ),
        )
        lead_norm = tuple(world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in lead_world)
        self.assertEqual(walk_calls[1][0], lead_norm + tuple(THERAMORE_FM_TO_TOWER[best_i:]))
        self.assertFalse(walk_calls[1][1]['trim_start'])

    def test_cmd_town_theramore_citadel_exit_failure_aborts_before_tower_walk(self):
        citadel_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 53274,
            'pos_x': 0.67405,
            'pos_y': 0.47895,
            'facing': 0.0,
            'dead': False,
            'combat': False,
        }
        rt = _base_cli_runtime([citadel_st])
        fake_nav = mock.Mock()

        args = self._make_town_theramore_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', return_value={'result': 'stuck', 'final': citadel_st}) as m_walk, \
             mock.patch('wowclient.cli.train_at_mage_trainer') as m_train:
            rc = cli.cmd_town(args)

        self.assertEqual(rc, 1)
        self.assertEqual(rt.report['training']['result'], 'walk_to_tower_citadel_exit_stuck')
        self.assertEqual(m_walk.call_count, 1)
        fake_nav.plan_path_world.assert_not_called()
        m_train.assert_not_called()

    def test_cmd_town_theramore_near_route_skips_citadel_and_3d_lead_in(self):
        """Standing on THERAMORE_FM_TO_TOWER[0] (subzone != 53274, dist <= 12 yd) skips
        both citadel_exit and 3D lead-in, keeping trim_start=True."""
        fm_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 55929,
            'pos_x': THERAMORE_FM_TO_TOWER[0][0],
            'pos_y': THERAMORE_FM_TO_TOWER[0][1],
            'facing': 0.0,
            'dead': False,
            'combat': False,
        }
        top_st = self._state_at_world(-3738.56, -4442.27, subzone_hash=55929)
        rt = _base_cli_runtime([fm_st, top_st, top_st])
        fake_nav = mock.Mock()
        walk_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(top_st)}

        args = self._make_town_theramore_args()
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.follow_indoor_route', return_value={'ok': True, 'steps': 30}), \
             mock.patch('wowclient.navigation.turn_to'), \
             mock.patch('wowclient.cli.train_at_mage_trainer', return_value={'result': 'no_available_spells'}):
            rc = cli.cmd_town(args)

        self.assertEqual(rc, 0)
        fake_nav.plan_path_world.assert_not_called()
        self.assertEqual(walk_calls[0][0], tuple(THERAMORE_FM_TO_TOWER))
        self.assertTrue(walk_calls[0][1]['trim_start'])


# ---------------------------------------------------------------------------
# 5. action_bar_sync.py + spellbook.py: bag probe + WorldFrame clear + per-slot clear
# ---------------------------------------------------------------------------
class TestFix5ActionBarSyncAndSpellbookCursor(unittest.TestCase):
    def test_clear_displaced_cursor_accepts_worldframe_24312_and_zero_only(self):
        """`_clear_displaced_cursor_zero_chat` must accept `mouse_focus_hash in (0, 24312)`
        (WorldFrame) while rejecting UI frames, combat, and dead states."""
        now = [10.0]
        reads = [
            {'cursor_busy': True, 'mouse_focus_hash': 24312, 'combat': False, 'dead': False},
            {'cursor_busy': False, 'mouse_focus_hash': 24312, 'combat': False, 'dead': False},
        ]
        idx = [0]

        def fake_read(**_kw):
            st = reads[min(idx[0], len(reads) - 1)]
            idx[0] += 1
            return dict(st)

        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
            read=fake_read,
            can_send_input=lambda **_kw: True,
            move_mouse_rel=lambda *_a, **_kw: None,
            click_mouse=lambda *_a, **_kw: None,
            tap_key=lambda *_a, **_kw: None,
        )

        captured_focus = {}

        def fake_aim_and_click(target, *, focus_check, **_kw):
            captured_focus['fn'] = focus_check
            return SimpleNamespace(ok=True, reason='clicked', steps=1)

        with mock.patch('wowclient.cursor.aim_and_click', side_effect=fake_aim_and_click):
            res = _clear_displaced_cursor_zero_chat(rt, deadline=now[0] + 3.0)

        self.assertEqual(res, {'ok': True, 'cleared': True, 'reason': 'cursor_cleared'})
        fc = captured_focus['fn']
        self.assertTrue(fc({'mouse_focus_hash': 0, 'combat': False, 'dead': False}))
        self.assertTrue(fc({'mouse_focus_hash': 24312, 'combat': False, 'dead': False}))
        self.assertFalse(fc({'mouse_focus_hash': 99999, 'combat': False, 'dead': False}))
        self.assertFalse(fc({'mouse_focus_hash': 24312, 'combat': True, 'dead': False}))
        self.assertFalse(fc({'mouse_focus_hash': 24312, 'combat': False, 'dead': True}))

    def test_scanner_signature_contract_matches_discover_bag_item_zero_chat(self):
        """Static contract check: ReadOnlyLuaMerchantScanner accepts `builtin_detect_kinds`
        (not `builtin_accept_kinds`) and defines `read_merchant_status`."""
        params = inspect.signature(ReadOnlyLuaMerchantScanner.__init__).parameters
        self.assertIn('builtin_detect_kinds', params)
        self.assertNotIn('builtin_accept_kinds', params)
        self.assertTrue(callable(getattr(ReadOnlyLuaMerchantScanner, 'read_merchant_status', None)))

    def test_discover_bag_item_zero_chat_uses_builtin_detect_kinds_vk_b_and_read_merchant_status(self):
        """When initial `scanner.setup()` fails, taps `VK_B` to open Backpack (waking
        WowProbeTown), retries setup, calls `read_merchant_status()`, and finds the item."""
        now = [50.0]
        slept = []
        tapped = []
        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: (slept.append(float(dt)), now.__setitem__(0, now[0] + float(dt))),
            tap_key=lambda vk, **kw: tapped.append((vk, kw)),
        )

        scanner_init_kwargs = {}
        setup_calls = [0]
        status_calls = [0]
        teardown_calls = [0]
        toggled_bags = []

        class FakeScanner:
            def __init__(self, runtime, **kwargs):
                scanner_init_kwargs.update(kwargs)

            def setup(self):
                setup_calls[0] += 1
                # First setup fails until VK_B opens Backpack
                return {'ok': setup_calls[0] >= 2}

            def read_merchant_status(self):
                status_calls[0] += 1
                return {'bag_slots': [16, 12, 0, 0, 0], 'open_bags_mask': 0b00001}

            def scan_bag(self, bag_idx):
                if bag_idx == 0:
                    return {
                        'items': [
                            {'bag': 0, 'slot': 3, 'item_id': 8077, 'frame_idx': 1, 'item_idx': 14, 'raw_x': 1234, 'raw_y': 567},
                        ]
                    }
                return {'items': []}

            def teardown(self):
                teardown_calls[0] += 1

        with mock.patch('wowclient.town.ReadOnlyLuaMerchantScanner', FakeScanner), \
             mock.patch('wowclient.town._make_zero_chat_bag_toggler', return_value=lambda b: toggled_bags.append(b)):
            loc = _discover_bag_item_zero_chat(rt, 8077, deadline=now[0] + 10.0)

        self.assertEqual(scanner_init_kwargs['scanner_mode'], 'builtin_addon')
        self.assertEqual(
            scanner_init_kwargs['builtin_detect_kinds'],
            (RO_STRIP_KIND_MERCHANT_STATUS, RO_STRIP_KIND_BAG_BAR, RO_STRIP_KIND_BAG_PAGE),
        )
        self.assertEqual(setup_calls[0], 2)
        self.assertEqual(tapped, [(VK_B, {'require_fresh': False})])
        self.assertIn(0.35, slept)
        self.assertEqual(status_calls[0], 1)
        self.assertIsNotNone(loc)
        self.assertEqual(loc['bag'], 0)
        self.assertEqual(loc['slot'], 3)
        self.assertEqual(loc['raw_xy'], (1234, 567))

        # Cleanup closes bag 0 that VK_B opened and tears down scanner
        loc['_cleanup']()
        self.assertEqual(toggled_bags, [0])
        self.assertEqual(teardown_calls[0], 1)

    def test_discover_bag_item_zero_chat_vk_b_typeerror_fallback_and_second_setup_failure(self):
        """If runtime.tap_key doesn't accept `require_fresh` kwarg, falls back to positional
        `tap_key(VK_B)`; if second setup still fails, runs cleanup and returns None."""
        now = [50.0]
        tapped = []

        def legacy_tap_key(vk):
            tapped.append(vk)

        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
            tap_key=legacy_tap_key,
        )
        toggled_bags = []
        teardown_calls = [0]

        class FailingScanner:
            def __init__(self, runtime, **kwargs):
                pass

            def setup(self):
                return {'ok': False}

            def teardown(self):
                teardown_calls[0] += 1

        with mock.patch('wowclient.town.ReadOnlyLuaMerchantScanner', FailingScanner), \
             mock.patch('wowclient.town._make_zero_chat_bag_toggler', return_value=lambda b: toggled_bags.append(b)):
            loc = _discover_bag_item_zero_chat(rt, 8077, deadline=now[0] + 10.0)

        self.assertIsNone(loc)
        self.assertEqual(tapped, [VK_B])
        self.assertEqual(toggled_bags, [0])
        self.assertEqual(teardown_calls[0], 1)

    def test_spellbook_bind_spells_to_bar_clears_displaced_cursor_per_slot_and_in_finally(self):
        """`bind_spells_to_bar` clears displaced cursor right after each successful drag
        (before binding the next slot) and again in `finally` after closing spellbook."""
        now = [100.0]
        events = []

        # Sequence of runtime.read(allow_ui_open=True) calls:
        #   1. initial strip-nudge read -> cursor_busy=False
        #   2. post-drag #1 read -> cursor_busy=True  (triggers per-slot clear!)
        #   3. post-drag #2 read -> cursor_busy=False (does NOT trigger clear)
        #   4. finally post-VK_P read -> cursor_busy=True (triggers finally clear!)
        read_states = [
            {'dead': False, 'combat': False, 'cursor_busy': False},
            {'dead': False, 'combat': False, 'cursor_busy': True},
            {'dead': False, 'combat': False, 'cursor_busy': False},
            {'dead': False, 'combat': False, 'cursor_busy': True},
        ]
        read_idx = [0]

        def fake_read(allow_ui_open=True):
            st = read_states[min(read_idx[0], len(read_states) - 1)]
            read_idx[0] += 1
            return dict(st)

        base_ready = {'dead': False, 'combat': False, 'cursor_busy': False}
        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
            read=fake_read,
            wait_ready=lambda **_kw: dict(base_ready),
            phase=lambda *_a, **_kw: None,
            can_send_input=lambda **_kw: True,
            tap_key=lambda vk, **_kw: events.append(('tap_key', vk)),
            move_mouse_rel=lambda *_a, **_kw: None,
            click_mouse=lambda *_a, **_kw: None,
            input_backend=SimpleNamespace(mouse_button=lambda *_a, **_kw: None, move_mouse_rel=lambda *_a, **_kw: None),
            io=SimpleNamespace(capture=lambda *_a, **_kw: None, directory=Path('results/fake')),
            telemetry=SimpleNamespace(capture=lambda *_a, **_kw: None, display_check=lambda: {'ready': True}),
        )

        drag_count = [0]

        def fake_drag(*_a, **_kw):
            drag_count[0] += 1
            events.append(('drag', drag_count[0]))
            return SimpleNamespace(ok=True, reason='dropped', steps=3, state={'ui_cursor_x': 100, 'ui_cursor_y': 100, 'mouse_focus_hash': 1})

        def fake_clear(runtime, *, deadline):
            events.append(('clear_cursor', round(deadline - now[0], 2)))
            return {'ok': True, 'cleared': True, 'reason': 'cursor_cleared'}

        bindings = [
            {'tab': 2, 'spell_button': 1, 'slot': 2},
            {'tab': 4, 'spell_button': 2, 'slot': 62},
        ]
        with mock.patch('wowclient.spellbook.aim_and_click', return_value=SimpleNamespace(ok=True, reason='clicked', state={})), \
             mock.patch('wowclient.spellbook.drag_ui_to_ui', side_effect=fake_drag), \
             mock.patch('wowclient.action_bar_sync._clear_displaced_cursor_zero_chat', side_effect=fake_clear):
            rec = bind_spells_to_bar(rt, bindings)

        self.assertEqual(rec['result'], 'bound')
        # Exact event sequence proves per-slot clear ran BETWEEN drag 1 and drag 2,
        # skipped after drag 2 (cursor_busy=False), and ran after closing VK_P in finally.
        self.assertEqual(
            events,
            [
                ('tap_key', VK_P),
                ('drag', 1),
                ('clear_cursor', 3.0),
                ('drag', 2),
                ('tap_key', VK_P),
                ('clear_cursor', 3.0),
            ],
        )


# ---------------------------------------------------------------------------
# 6. field_session.py: OOC alive enemy_nameplates_on == False -> VK_V auto-heal
# ---------------------------------------------------------------------------
class TestFix6FieldSessionNameplateVAutoHeal(unittest.TestCase):
    def _make_ooc_state(self, prof, *, enemy_nameplates_on, nameplate_cvar_telemetry=True, combat=False, dead=False):
        wp0 = prof['points'][0]
        return {
            'pos_x': wp0[0],
            'pos_y': wp0[1],
            'facing': 0.0,
            'speed': 0.0,
            'zone_hash': prof['zone_hash'],
            'map_id': prof.get('map_id', 0),
            'dead': dead,
            'combat': combat,
            'health': 1200,
            'max_health': 1200,
            'mana': 1800,
            'max_mana': 1800,
            'level': 40,
            'chat_open': False,
            'game_menu': False,
            'nameplate_cvar_telemetry': nameplate_cvar_telemetry,
            'enemy_nameplates_on': enemy_nameplates_on,
            'consumable_sync_telemetry': False,
        }

    def _run_session_with_states(self, frames, *, allow_live_window_ops=True, enforce_parity_gate=True):
        prof = load_field_profile('wetlands-greenbelt')
        now = [100.0]
        idx = [0]
        tapped = []

        def fake_wait_ready(**_kw):
            st = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return dict(st)

        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + float(dt)),
            wait_ready=fake_wait_ready,
            read=fake_wait_ready,
            tap_key=lambda vk, **kw: tapped.append((vk, kw)),
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=allow_live_window_ops,
            run_name='lv40_nameplate_heal_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.estimate_ground_z.return_value = 10.0

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.run_patrol', return_value={'result': 'budget_elapsed', 'final': dict(frames[-1])}), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': dict(frames[-1])}):
                rep = run_field_session(
                    rt,
                    prof,
                    budget_s=30.0,
                    max_laps=1,
                    after='guard',
                    navigator=nav,
                    enforce_parity_gate=enforce_parity_gate,
                )
        finally:
            set_active_turn_controller(prev_ctrl)
        return rep, tapped

    def test_ooc_alive_nameplates_off_auto_taps_vk_v_and_passes_parity_gate(self):
        """When OOC & alive with `nameplate_cvar_telemetry=True` and `enemy_nameplates_on=False`,
        auto-taps `VK_V` (duration=0.06), refreshes state, sets `startup_nameplate_v_auto_healed=True`,
        and passes `validate_live_character_parity`."""
        prof = load_field_profile('wetlands-greenbelt')
        s_off = self._make_ooc_state(prof, enemy_nameplates_on=False)
        s_on = self._make_ooc_state(prof, enemy_nameplates_on=True)

        rep, tapped = self._run_session_with_states([s_off, s_on])

        self.assertEqual(tapped, [(VK_V, {'duration': 0.06})])
        self.assertTrue(rep.get('startup_nameplate_v_auto_healed'))
        self.assertTrue(rep['live_char_parity']['ok'])
        self.assertNotEqual(rep['task_result'], 'live_char_parity_failed')

    def test_ooc_alive_nameplates_still_off_after_vk_v_fails_parity_gate(self):
        """If `enemy_nameplates_on` remains False after auto-tapping `VK_V`, records
        `startup_nameplate_v_auto_healed=False` and aborts with `live_char_parity_failed`."""
        prof = load_field_profile('wetlands-greenbelt')
        s_off = self._make_ooc_state(prof, enemy_nameplates_on=False)

        rep, tapped = self._run_session_with_states([s_off, s_off])

        self.assertEqual(tapped, [(VK_V, {'duration': 0.06})])
        self.assertIs(rep.get('startup_nameplate_v_auto_healed'), False)
        self.assertFalse(rep['live_char_parity']['ok'])
        self.assertEqual(rep['task_result'], 'live_char_parity_failed')

    def test_vk_v_not_tapped_when_guarded_conditions_fail(self):
        """Must NOT tap VK_V when nameplates are already on, telemetry is unavailable,
        `allow_live_window_ops=False`, or player is in combat."""
        prof = load_field_profile('wetlands-greenbelt')

        # 1) Already ON
        rep1, tap1 = self._run_session_with_states([self._make_ooc_state(prof, enemy_nameplates_on=True)])
        self.assertEqual(tap1, [])
        self.assertNotIn('startup_nameplate_v_auto_healed', rep1)
        self.assertTrue(rep1['live_char_parity']['ok'])

        # 2) Telemetry unavailable
        rep2, tap2 = self._run_session_with_states([
            self._make_ooc_state(prof, enemy_nameplates_on=False, nameplate_cvar_telemetry=False),
        ])
        self.assertEqual(tap2, [])
        self.assertNotIn('startup_nameplate_v_auto_healed', rep2)

        # 3) allow_live_window_ops=False
        rep3, tap3 = self._run_session_with_states(
            [self._make_ooc_state(prof, enemy_nameplates_on=False)],
            allow_live_window_ops=False,
        )
        self.assertEqual(tap3, [])
        self.assertEqual(rep3['task_result'], 'live_char_parity_failed')

        # 4) In combat (must not blindly tap V while under attack)
        rep4, tap4 = self._run_session_with_states([
            self._make_ooc_state(prof, enemy_nameplates_on=False, combat=True),
        ])
        self.assertEqual(tap4, [])
        self.assertNotIn('startup_nameplate_v_auto_healed', rep4)


# ---------------------------------------------------------------------------
# 7. Gadgetzan Krinkle low-Y goblin scan points & Theramore descend-tower
# ---------------------------------------------------------------------------
class TestFix7GadgetzanKrinkleScanAndDescendTower(unittest.TestCase):
    def _make_sell_junk_args(self, **overrides):
        base = dict(
            merchant='krinkle',
            npc=None,
            face_heading=None,
            zone=None,
            player_guid=None,
            port=None,
            restore_foreground=False,
            walk_to_vendor=False,
            already_open=False,
            no_repair=False,
            keep_open=False,
            max_sales=12,
            budget=120.0,
            include_common=False,
            max_sell_quality=None,
            sell_profile=None,
            scanner_mode='builtin_addon',
            out=None,
            enter_first=False,
            after='none',
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def _make_descend_args(self, **overrides):
        base = dict(
            theramore=True,
            action='descend-tower',
            player_guid=None,
            port=None,
            restore_foreground=False,
            skip_walk_in=False,
            skip_walk_out=False,
            tower_start_idx=0,
            walk_timeout=90.0,
            max_trains=5,
            out=None,
            enter_first=False,
            after='none',
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_sell_junk_krinkle_and_gadgetzan_prepend_low_y_goblin_scan_points(self):
        """Both `--merchant krinkle` and `--merchant gadgetzan` must prepend low-Y
        (y in [600..690]) hover scan points ahead of DEFAULT_FLIGHT_MASTER_SCAN_POINTS
        so short goblin Krinkle Goodsteel is hovered instead of taller NPCs behind him."""
        expected_low_y_prefix = (
            (1015, 650),
            (960, 650),
            (910, 650),
            (1015, 600),
            (960, 600),
            (910, 600),
            (1040, 680),
            (960, 690),
        )
        tanaris_st = {
            'zone_hash': HASH_ZONE_TANARIS,
            'pos_x': 0.5142,
            'pos_y': 0.2879,
            'facing': 0.0,
            'dead': False,
            'combat': False,
        }
        for merchant_key in ('krinkle', 'gadgetzan'):
            with self.subTest(merchant=merchant_key):
                rt = _base_cli_runtime([tanaris_st, tanaris_st])
                captured = {}

                def fake_vendor_sell_junk(runtime, **kwargs):
                    captured.update(kwargs)
                    return {'result': 'sold_junk', 'sold': 1}

                args = self._make_sell_junk_args(merchant=merchant_key)
                with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt)), \
                     mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
                     mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
                     mock.patch('wowclient.cli._emit'), \
                     mock.patch('wowclient.cli.vendor_sell_junk', side_effect=fake_vendor_sell_junk):
                    rc = cli.cmd_sell_junk(args)

                self.assertEqual(rc, 0)
                self.assertEqual(captured['npc_name'], 'Krinkle Goodsteel')
                scan_pts = tuple(captured['scan_points'])
                self.assertEqual(
                    scan_pts[: len(expected_low_y_prefix)],
                    expected_low_y_prefix,
                )
                default_tail = tuple(DEFAULT_FLIGHT_MASTER_SCAN_POINTS)
                goblin_prefix = scan_pts[: -len(default_tail)]
                self.assertTrue(
                    all(y >= 600 for _x, y in goblin_prefix),
                    f'Prepended goblin scan points must all have y>=600: {goblin_prefix}',
                )
                self.assertTrue(
                    any(y >= 720 for _x, y in goblin_prefix),
                    f'Goblin scan points must include lower-screen y>=720 coverage: {goblin_prefix}',
                )
                self.assertEqual(
                    scan_pts[-len(default_tail) :],
                    default_tail,
                )

    def test_cli_parser_town_theramore_descend_tower_and_breakpoint_idx(self):
        """CLI parser accepts `town --theramore --action descend-tower` with default
        and explicit `--tower-start-idx`."""
        parser = cli.build_parser()
        args_default = parser.parse_args(['town', '--theramore', '--action', 'descend-tower'])
        self.assertTrue(args_default.theramore)
        self.assertEqual(args_default.action, 'descend-tower')
        self.assertEqual(args_default.tower_start_idx, 0)
        self.assertIs(args_default.func, cli.cmd_town)

        args_resume = parser.parse_args([
            'town',
            '--theramore',
            '--action',
            'descend-tower',
            '--tower-start-idx',
            '14',
        ])
        self.assertTrue(args_resume.theramore)
        self.assertEqual(args_resume.action, 'descend-tower')
        self.assertEqual(args_resume.tower_start_idx, 14)
        self.assertIs(args_resume.func, cli.cmd_town)

    def test_cmd_town_theramore_descend_tower_auto_nearest_and_explicit_breakpoint(self):
        """`town --theramore --action descend-tower` centers onto the nearest (or explicit
        `--tower-start-idx`) tower waypoint with nav3d=None & 0.9 yd radius, descends in
        reverse via `follow_indoor_route` without calling trainer, and sanitizes tuple keys."""
        tower_route = get_indoor_route('theramore_mage_tower')
        auto_idx = min(14, len(tower_route.waypoints_world) - 1)
        wp_auto = tower_route.waypoints_world[auto_idx]
        nx, ny = world_to_zone_norm(wp_auto[0], wp_auto[1], HASH_ZONE_DUSTWALLOW)
        mid_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 55929,
            'pos_x': nx,
            'pos_y': ny,
            'facing': 0.0,
            'dead': False,
            'combat': False,
        }

        # 1) Auto-nearest breakpoint (`tower_start_idx=0`) -> succeeds and sanitizes tuple keys
        rt_auto = _base_cli_runtime([mid_st])
        walk_calls = []
        indoor_calls = []

        def fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((tuple(waypoints), dict(kwargs)))
            return {'result': 'completed', 'final': dict(mid_st)}

        def fake_follow(route, step_fn, **kwargs):
            indoor_calls.append((route, dict(kwargs)))
            return {
                'ok': True,
                'steps': auto_idx,
                'attempts_by_step': {(auto_idx, auto_idx - 1): 1},
            }

        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt_auto)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=None), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.follow_indoor_route', side_effect=fake_follow), \
             mock.patch('wowclient.cli.train_at_mage_trainer') as m_train:
            rc_auto = cli.cmd_town(self._make_descend_args(tower_start_idx=0))

        self.assertEqual(rc_auto, 0)
        m_train.assert_not_called()
        self.assertEqual(len(walk_calls), 1)
        expected_center_norm = world_to_zone_norm(wp_auto[0], wp_auto[1], HASH_ZONE_DUSTWALLOW)
        self.assertEqual(walk_calls[0][0], (expected_center_norm,))
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        self.assertFalse(walk_calls[0][1]['detour_strafe'])
        self.assertFalse(walk_calls[0][1]['trim_start'])
        self.assertAlmostEqual(walk_calls[0][1]['max_step_s'], 0.25)
        self.assertAlmostEqual(
            walk_calls[0][1]['arrival_radius'],
            yards_to_norm_radius(0.9, HASH_ZONE_DUSTWALLOW),
        )
        self.assertEqual(len(indoor_calls), 1)
        self.assertEqual(indoor_calls[0][0].waypoints_world, tower_route.waypoints_world)
        self.assertEqual(indoor_calls[0][1]['direction'], 'reverse')
        self.assertEqual(indoor_calls[0][1]['start_idx'], auto_idx)
        self.assertEqual(indoor_calls[0][1]['max_retries_per_step'], 5)
        self.assertEqual(rt_auto.report['training']['result'], 'descended')
        self.assertEqual(
            rt_auto.report['training']['descend_tower']['attempts_by_step'],
            {f'{auto_idx}->{auto_idx - 1}': 1},
        )

        # 2) Explicit breakpoint (`tower_start_idx=10`) + failure propagation -> rc=1
        explicit_idx = min(10, len(tower_route.waypoints_world) - 1)
        wp_exp = tower_route.waypoints_world[explicit_idx]
        rt_exp = _base_cli_runtime([mid_st])
        walk_calls.clear()
        indoor_calls.clear()

        def fake_follow_fail(route, step_fn, **kwargs):
            indoor_calls.append((route, dict(kwargs)))
            return {'ok': False, 'reason': 'stuck_on_spiral_rail'}

        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_make_live_runtime_ctx(rt_exp)), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=None), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.follow_indoor_route', side_effect=fake_follow_fail), \
             mock.patch('wowclient.cli.train_at_mage_trainer') as m_train2:
            rc_exp = cli.cmd_town(self._make_descend_args(tower_start_idx=explicit_idx))

        self.assertEqual(rc_exp, 1)
        m_train2.assert_not_called()
        self.assertEqual(
            walk_calls[0][0],
            (world_to_zone_norm(wp_exp[0], wp_exp[1], HASH_ZONE_DUSTWALLOW),),
        )
        self.assertEqual(indoor_calls[0][1]['direction'], 'reverse')
        self.assertEqual(indoor_calls[0][1]['start_idx'], explicit_idx)
        self.assertEqual(rt_exp.report['training']['result'], 'descend_tower_failed')


if __name__ == '__main__':
    unittest.main()
