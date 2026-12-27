"""Offline unit tests for HR-024: Reusable 3D Deeprun Tram Navigation (`wowclient.deeprun_tram`)."""
import inspect
import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

import wowclient
from wowclient import deeprun_tram as tram_mod
from wowclient.constants import VK_ESCAPE, VK_LEFT, VK_RETURN, VK_RIGHT, VK_W
from wowclient.deeprun_tram import (
    DEEPRUN_TRAM_MAP_ID,
    IF_TRENCH_RAMP_RECOVERY_WORLD,
    SW_TRENCH_RAMP_RECOVERY_WORLD,
    build_trench_recovery_path,
    ensure_pre_motion_ui_hygiene,
    is_in_deeprun_tram,
    is_in_track_trench,
    load_deeprun_tram_data,
    navigate_deeprun_tram,
    plan_deeprun_tram_transit,
    send_canonical_key,
    tap_canonical_key,
    walk_world_waypoints_3d,
    world_dist_2d,
    world_heading_to,
)


class _KeyDownUpRuntime:
    """Fake runtime exposing canonical `key_down` / `key_up` helpers."""

    def __init__(self, state_seq=None):
        self.events = []
        self.state_seq = list(state_seq or [])
        self.last_state = {'map_id': 369, 'facing': math.pi, 'world_xyz': (68.3, 2490.91, -4.2)}

    def key_down(self, vk):
        self.events.append(('down', vk))

    def key_up(self, vk):
        self.events.append(('up', vk))

    def read(self, allow_ui_open=True):
        if self.state_seq:
            self.last_state = dict(self.state_seq.pop(0))
        return dict(self.last_state)

    def sleep(self, _dt):
        pass


class _SendKeyRuntime:
    """Fake ClientRuntime exposing canonical `send_key(vk, down, require_fresh=...)`."""

    def __init__(self):
        self.events = []

    def send_key(self, vk, down, *, require_fresh=True):
        self.events.append((vk, bool(down), bool(require_fresh)))

    def sleep(self, _dt):
        pass


class TestDeeprunTramDataAndPlans(unittest.TestCase):
    def test_exported_from_wowclient_package(self):
        self.assertIs(wowclient.deeprun_tram, tram_mod)
        self.assertIs(wowclient.navigate_deeprun_tram, navigate_deeprun_tram)
        self.assertIs(wowclient.plan_deeprun_tram_transit, plan_deeprun_tram_transit)

    def test_loads_validated_mmap_data_and_all_four_portals(self):
        data = load_deeprun_tram_data(force_reload=True)
        self.assertEqual(data.map_id, DEEPRUN_TRAM_MAP_ID)
        self.assertEqual(data.portals['stormwind_to_tram'].areatrigger_id, 2173)
        self.assertEqual(data.portals['tram_to_stormwind'].areatrigger_id, 2171)
        self.assertEqual(data.portals['tram_to_ironforge'].areatrigger_id, 2166)
        self.assertEqual(data.portals['ironforge_to_tram'].areatrigger_id, 2175)
        self.assertGreaterEqual(len(data.tunnel_walk_waypoints_world), 40)
        self.assertIn('sw_entry_to_east_track_platform', data.platform_boarding_paths_world)
        self.assertIn('if_east_track_platform_to_exit', data.platform_boarding_paths_world)

    def test_plan_sw_to_if_exact_boarding_exit_and_trench_ramp(self):
        plan = plan_deeprun_tram_transit('sw_to_if', track='east', mode='tram_ride')
        self.assertEqual(plan.direction, 'sw_to_if')
        self.assertEqual(plan.entry_portal.areatrigger_id, 2173)
        self.assertEqual(plan.exit_portal.areatrigger_id, 2166)
        self.assertEqual(plan.boarding_path_world[0][:2], (68.3, 2490.91))
        self.assertEqual(plan.boarding_point_world[:2], (16.5, 2490.91))
        self.assertEqual(plan.exit_path_world[0][:2], (16.5, 10.5))
        self.assertEqual(plan.exit_path_world[-1][:2], (76.03, 10.5))
        self.assertEqual(plan.trench_recovery_path_world, IF_TRENCH_RAMP_RECOVERY_WORLD)
        self.assertEqual(
            plan.trench_recovery_path_world,
            (
                (10.4, 44.0, -13.8),
                (27.66, 36.38, -4.19),
                (40.8, 14.4, -4.2),
                (76.03, 10.5, -4.2),
            ),
        )

    def test_plan_if_to_sw_exact_boarding_exit_and_trench_ramp(self):
        plan = plan_deeprun_tram_transit('if_to_sw', track='east', mode='tram_ride')
        self.assertEqual(plan.direction, 'if_to_sw')
        self.assertEqual(plan.entry_portal.areatrigger_id, 2175)
        self.assertEqual(plan.exit_portal.areatrigger_id, 2171)
        self.assertAlmostEqual(plan.boarding_path_world[0][0], 69.25, places=2)
        self.assertAlmostEqual(plan.boarding_path_world[0][1], 10.26, places=2)
        self.assertEqual(plan.boarding_point_world[:2], (16.5, 10.5))
        self.assertEqual(plan.exit_path_world[0][:2], (16.5, 2490.91))
        self.assertAlmostEqual(plan.exit_path_world[-1][0], 80.16, places=2)
        self.assertAlmostEqual(plan.exit_path_world[-1][1], 2490.88, places=2)
        self.assertEqual(plan.trench_recovery_path_world, SW_TRENCH_RAMP_RECOVERY_WORLD)

    def test_invalid_direction_track_or_mode_raises(self):
        with self.assertRaises(ValueError):
            plan_deeprun_tram_transit('north_to_south')
        with self.assertRaises(ValueError):
            plan_deeprun_tram_transit('sw_to_if', track='center')
        with self.assertRaises(ValueError):
            plan_deeprun_tram_transit('sw_to_if', mode='teleport')

    def test_trench_detection_and_recovery_paths(self):
        self.assertFalse(is_in_track_trench((16.5, 10.5, -4.05)))
        self.assertTrue(is_in_track_trench((4.5, 10.5, -13.8)))
        self.assertTrue(is_in_track_trench((0.0, 1200.0, -135.4)))
        self.assertTrue(is_in_deeprun_tram({'map_id': 369}))
        self.assertFalse(is_in_deeprun_tram({'map_id': 0}))

        # Ironforge-end trench drop -> exact 4-point ramp to AT 2166.
        if_rec = build_trench_recovery_path((4.5, 12.0, -13.8), direction='sw_to_if')
        self.assertEqual(if_rec, IF_TRENCH_RAMP_RECOVERY_WORLD)

        # Mid-tunnel trench drop heading to Ironforge -> walks tunnel then climbs exact ramp.
        mid_if = build_trench_recovery_path((0.0, 600.0, -54.33), direction='sw_to_if')
        self.assertGreater(len(mid_if), len(IF_TRENCH_RAMP_RECOVERY_WORLD))
        self.assertEqual(mid_if[-4:], IF_TRENCH_RAMP_RECOVERY_WORLD)

        # Stormwind-end trench drop -> validated SW ramp to AT 2171.
        sw_rec = build_trench_recovery_path((4.5, 2480.0, -13.8), direction='if_to_sw')
        self.assertEqual(sw_rec, SW_TRENCH_RAMP_RECOVERY_WORLD)


class TestCanonicalKeysAndPreMotionUIHygiene(unittest.TestCase):
    def test_module_never_uses_raw_keybd_event(self):
        import ast

        tree = ast.parse(inspect.getsource(tram_mod))
        called_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    called_names.add(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    called_names.add(node.func.attr)
        self.assertNotIn('keybd_event', called_names)

    def test_canonical_key_dispatch_supports_key_down_up_and_send_key(self):
        rt1 = _KeyDownUpRuntime()
        tap_canonical_key(rt1, VK_W, duration_s=0.01)
        self.assertEqual(rt1.events, [('down', VK_W), ('up', VK_W)])

        rt2 = _SendKeyRuntime()
        send_canonical_key(rt2, VK_LEFT, True, require_fresh=True)
        send_canonical_key(rt2, VK_LEFT, False, require_fresh=False)
        self.assertEqual(rt2.events, [(VK_LEFT, True, True), (VK_LEFT, False, False)])

    def test_pre_motion_ui_hygiene_dismisses_lua_error_popup_and_chat_before_motion(self):
        # Sequence: Lua Error open -> dismissed via callback -> chat open -> dismissed via ESC -> clean.
        states = [
            {'map_id': 369, 'lua_error_open': True, 'chat_open': True, 'popup_open': False},
            {'map_id': 369, 'lua_error_open': False, 'chat_open': True, 'popup_open': False},
            {'map_id': 369, 'lua_error_open': False, 'chat_open': False, 'popup_open': False},
        ]
        rt = _KeyDownUpRuntime(states)
        lua_dismissed = []

        res = ensure_pre_motion_ui_hygiene(
            rt,
            dismiss_lua_error_fn=lambda st: lua_dismissed.append(st['lua_error_open']),
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'ui_dismissed')
        self.assertEqual(lua_dismissed, [True])
        self.assertEqual(res['actions'], ('dismiss_lua_error_cb', 'esc_for_chat'))
        self.assertEqual(rt.events, [('down', VK_ESCAPE), ('up', VK_ESCAPE)])

    def test_pre_motion_ui_hygiene_chat_uses_esc_then_enter_fallback_and_blocks_if_stuck(self):
        stuck_states = [
            {'map_id': 369, 'chat_open': True},
            {'map_id': 369, 'chat_open': True},
            {'map_id': 369, 'chat_open': True},
        ]
        rt = _KeyDownUpRuntime(stuck_states)
        res = ensure_pre_motion_ui_hygiene(rt, max_attempts=2)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'ui_focus_blocked')
        self.assertEqual(res['actions'], ('esc_for_chat', 'enter_for_chat'))
        self.assertEqual(
            rt.events,
            [('down', VK_ESCAPE), ('up', VK_ESCAPE), ('down', VK_RETURN), ('up', VK_RETURN)],
        )

    def test_walk_world_waypoints_3d_refuses_movement_keys_when_ui_stuck(self):
        rt = _KeyDownUpRuntime([{'map_id': 369, 'lua_error_open': True, 'world_xyz': (68.3, 2490.91, -4.2)}])
        res = walk_world_waypoints_3d(rt, [(68.3, 2490.91, -4.2), (16.5, 2490.91, -4.05)])
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'ui_focus_blocked')
        # Only ESC attempts were sent — zero movement keys (VK_W / VK_LEFT / VK_RIGHT)!
        sent_vks = {vk for _kind, vk in rt.events}
        self.assertNotIn(VK_W, sent_vks)
        self.assertNotIn(VK_LEFT, sent_vks)
        self.assertNotIn(VK_RIGHT, sent_vks)

    def test_walk_world_waypoints_3d_turns_and_walks_with_canonical_keys(self):
        # Simulated character starts at (68.3, 2490.91, -4.2) facing North (0.0);
        # needs to turn toward -X (pi) and walk to (16.5, 2490.91, -4.05).
        sim = {
            'x': 68.3,
            'y': 2490.91,
            'z': -4.2,
            'facing': 0.0,
            'map_id': 369,
        }
        rt = _KeyDownUpRuntime()

        def key_down(vk):
            rt.events.append(('down', vk))
            if vk == VK_LEFT:
                sim['facing'] = (sim['facing'] + 0.8) % math.tau
            elif vk == VK_RIGHT:
                sim['facing'] = (sim['facing'] - 0.8) % math.tau
            elif vk == VK_W:
                sim['x'] += 6.0 * math.cos(sim['facing'])
                sim['y'] += 6.0 * math.sin(sim['facing'])

        rt.key_down = key_down
        res = walk_world_waypoints_3d(
            rt,
            [(64.0, 2490.91, -4.2), (42.67, 2490.91, -4.2), (16.5, 2490.91, -4.05)],
            read_state_fn=lambda: {
                'map_id': sim['map_id'],
                'facing': sim['facing'],
                'world_xyz': (sim['x'], sim['y'], sim['z']),
            },
            arrival_radius_yd=3.5,
            heading_tolerance_rad=0.45,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'arrived')
        self.assertLessEqual(world_dist_2d((sim['x'], sim['y'], sim['z']), (16.5, 2490.91, -4.05)), 3.5)
        # Verify every pressed key was properly released (balanced down/up counts).
        downs = [vk for kind, vk in rt.events if kind == 'down']
        ups = [vk for kind, vk in rt.events if kind == 'up']
        self.assertEqual(len(downs), len(ups))
        self.assertIn(VK_W, downs)
        self.assertAlmostEqual(world_heading_to((68.3, 2490.91, -4.2), (16.5, 2490.91, -4.05)), math.pi, places=4)


class TestNavigateDeeprunTramEndToEnd(unittest.TestCase):
    def test_sw_to_if_full_tram_ride_and_exit_to_at_2166(self):
        sim = {'map_id': 369, 'world_xyz': (68.3, 2490.91, -4.2), 'chat_open': True}
        rt = _KeyDownUpRuntime()
        walked_segments = []

        def read_state():
            return dict(sim)

        def key_down(vk):
            rt.events.append(('down', vk))
            if vk == VK_ESCAPE:
                sim['chat_open'] = False

        rt.key_down = key_down

        def walk_fn(waypoints, *, label, trench_guard, stop_on_exit):
            walked_segments.append((label, waypoints, trench_guard, stop_on_exit))
            sim['world_xyz'] = waypoints[-1]
            if label == 'disembark_and_exit':
                # Crossing AT 2166 transitions to Ironforge (map 0).
                sim['map_id'] = 0
                sim['world_xyz'] = (-4838.95, -1318.46, 501.87)
            return {'ok': True}

        def board_fn(plan, _st):
            self.assertEqual(plan.boarding_point_world[:2], (16.5, 2490.91))
            sim['world_xyz'] = (4.5, 2490.91, -3.5)
            return {'ok': True}

        def arrive_fn(_plan, _st):
            sim['world_xyz'] = (16.5, 10.5, -4.05)
            return {'ok': True}

        res = navigate_deeprun_tram(
            rt,
            'sw_to_if',
            read_state_fn=read_state,
            walk_waypoints_fn=walk_fn,
            wait_for_tram_fn=lambda _p, _s: {'ok': True},
            board_tram_fn=board_fn,
            wait_for_arrival_fn=arrive_fn,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'exited_tram')
        self.assertEqual(res['exit_portal_areatrigger_id'], 2166)
        self.assertFalse(res['trench_recovery_used'])
        self.assertEqual(res['ui_hygiene']['reason'], 'ui_dismissed')
        self.assertEqual([seg[0] for seg in walked_segments], ['walk_to_boarding', 'disembark_and_exit'])
        self.assertEqual(walked_segments[0][1][0][:2], (68.3, 2490.91))
        self.assertEqual(walked_segments[0][1][-1][:2], (16.5, 2490.91))
        self.assertEqual(walked_segments[1][1][-1][:2], (76.03, 10.5))

    def test_if_to_sw_full_tram_ride_and_exit_to_at_2171(self):
        sim = {'map_id': 369, 'world_xyz': (69.25, 10.26, -4.2)}
        walked_segments = []

        def walk_fn(waypoints, *, label, trench_guard, stop_on_exit):
            walked_segments.append((label, waypoints))
            sim['world_xyz'] = waypoints[-1]
            if label == 'disembark_and_exit':
                sim['map_id'] = 0
                sim['world_xyz'] = (-8364.57, 535.98, 91.80)
            return {'ok': True}

        res = navigate_deeprun_tram(
            None,
            'if_to_sw',
            read_state_fn=lambda: dict(sim),
            walk_waypoints_fn=walk_fn,
            board_tram_fn=lambda _p, _s: {'ok': True},
            wait_for_arrival_fn=lambda _p, _s: sim.__setitem__('world_xyz', (16.5, 2490.91, -4.05)) or {'ok': True},
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['direction'], 'if_to_sw')
        self.assertEqual(res['exit_portal_areatrigger_id'], 2171)
        self.assertEqual(walked_segments[0][0], 'walk_to_boarding')
        self.assertEqual(walked_segments[0][1][-1][:2], (16.5, 10.5))
        self.assertEqual(walked_segments[1][0], 'disembark_and_exit')
        self.assertAlmostEqual(walked_segments[1][1][-1][0], 80.16, places=2)
        self.assertAlmostEqual(walked_segments[1][1][-1][1], 2490.88, places=2)

    def test_trench_drop_triggers_deterministic_3d_ramp_recovery_to_ironforge_exit(self):
        # Character fell into track trench at Ironforge end (z = -13.8) during disembark!
        sim = {'map_id': 369, 'world_xyz': (16.5, 10.5, -4.05)}
        walked_segments = []

        def walk_fn(waypoints, *, label, trench_guard, stop_on_exit):
            walked_segments.append((label, waypoints))
            if label == 'disembark_and_exit':
                sim['world_xyz'] = (4.5, 12.0, -13.8)
                return {'ok': False, 'reason': 'dropped_into_trench', 'pos_xyz': (4.5, 12.0, -13.8)}
            if label == 'trench_ramp_recovery':
                sim['map_id'] = 0
                sim['world_xyz'] = (-4838.95, -1318.46, 501.87)
                return {'ok': True}
            return {'ok': True}

        res = navigate_deeprun_tram(
            None,
            'sw_to_if',
            read_state_fn=lambda: dict(sim),
            walk_waypoints_fn=walk_fn,
        )
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['trench_recovery_used'])
        self.assertEqual(res['reason'], 'exited_via_trench_ramp_recovery')
        self.assertEqual(res['trench_recovery_path'], IF_TRENCH_RAMP_RECOVERY_WORLD)
        self.assertEqual([seg[0] for seg in walked_segments], ['disembark_and_exit', 'trench_ramp_recovery'])

    def test_tunnel_walk_mode_uses_full_validated_mmap_path(self):
        sim = {'map_id': 369, 'world_xyz': (68.3, 2490.91, -4.2)}
        seen = []

        def walk_fn(waypoints, *, label, **_kw):
            seen.append((label, len(waypoints), waypoints[0], waypoints[-1]))
            sim['map_id'] = 0
            return {'ok': True}

        res = navigate_deeprun_tram(
            None,
            'sw_to_if',
            mode='tunnel_walk',
            read_state_fn=lambda: dict(sim),
            walk_waypoints_fn=walk_fn,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'exited_via_tunnel_walk')
        self.assertEqual(seen[0][0], 'tunnel_walk')
        self.assertGreaterEqual(seen[0][1], 40)
        self.assertEqual(seen[0][2][:2], (68.3, 2490.91))
        self.assertEqual(seen[0][3][:2], (76.03, 10.5))


if __name__ == '__main__':
    unittest.main()
