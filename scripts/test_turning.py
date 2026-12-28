"""Unit tests for the pluggable system-level turning module (`wowclient.turning`)."""
import math
import unittest

from wowclient.turning import (
    MouseTurnOps,
    TurnCalibration,
    TurnController,
    get_active_turn_controller,
    set_active_turn_controller,
    turn_and_confirm_pluggable,
)


class _FakeClock:
    def __init__(self, start=100.0):
        self.t = float(start)

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += float(dt)


class _FakeWorld:
    """Simulates WoW facing response to both RMB mouse drag (arbitrary px/rad & sign)
    and keyboard `VK_LEFT`/`VK_RIGHT` pulses."""

    def __init__(self, facing=0.0, *, px_per_rad=240.0, sign=-1.0, mouse_broken=False):
        self.facing = facing % math.tau
        self.px_per_rad = float(px_per_rad)
        self.sign = float(sign)
        self.mouse_broken = bool(mouse_broken)
        self.rmb_down = False
        self.rmb_transitions = []
        self.mouse_moves = []
        self.centered = 0
        self.seq = 1
        self.key_events = []

    def read(self):
        self.seq += 1
        return {
            'facing': self.facing,
            'sequence': self.seq,
            'dead': False,
            'chat_open': False,
            'game_menu': False,
        }

    def set_rmb(self, down):
        self.rmb_down = bool(down)
        self.rmb_transitions.append(bool(down))

    def move_rel(self, dx, dy):
        self.mouse_moves.append((int(dx), int(dy)))
        if self.rmb_down and not self.mouse_broken:
            self.facing = (self.facing + self.sign * (dx / self.px_per_rad)) % math.tau

    def center(self):
        self.centered += 1
        return True

    def send_key(self, vk, down):
        self.key_events.append((vk, down))

    def ops(self):
        return MouseTurnOps(
            move_rel=self.move_rel,
            set_right_button=self.set_rmb,
            center_cursor=self.center,
            can_send=lambda: True,
        )


class TestPluggableTurning(unittest.TestCase):
    def test_mouse_rmb_auto_calibrates_any_dpi_and_turns_180_fast(self):
        for dpi_px_per_rad in (95.0, 240.0, 520.0):
            world = _FakeWorld(facing=0.2, px_per_rad=dpi_px_per_rad, sign=-1.0)
            clk = _FakeClock()
            ctrl = TurnController(mode='mouse_rmb', mouse_ops=world.ops())
            goal = (0.2 + math.pi) % math.tau
            confirmed, pulses = ctrl.turn_to(
                goal,
                world.read(),
                read=world.read,
                send=world.send_key,
                allowed=lambda s: True,
                deadline=clk() + 2.0,
                clock=clk,
                sleep=clk.sleep,
                tolerance=0.12,
            )
            self.assertIsNotNone(confirmed, f'failed for px_per_rad={dpi_px_per_rad}')
            err = abs(((goal - confirmed['facing'] + math.pi) % math.tau) - math.pi)
            self.assertLessEqual(err, 0.12)
            self.assertTrue(ctrl.mouse.calibration.calibrated)
            self.assertAlmostEqual(ctrl.mouse.calibration.px_per_rad, dpi_px_per_rad, delta=dpi_px_per_rad * 0.05)
            # Guaranteed RMB released and cursor centered.
            self.assertFalse(world.rmb_down)
            self.assertEqual(world.rmb_transitions, [True, False])
            self.assertEqual(world.centered, 1)
            self.assertEqual(ctrl.stats.mouse_turns, 1)
            self.assertEqual(ctrl.stats.mouse_fallbacks, 0)
            self.assertGreaterEqual(len(pulses), 2)

    def test_mouse_rmb_falls_back_to_keyboard_when_facing_does_not_move(self):
        world = _FakeWorld(facing=0.0, mouse_broken=True)
        clk = _FakeClock()
        ctrl = TurnController(mode='hybrid', mouse_ops=world.ops())

        kb_called = []
        def _fake_kb(goal_facing, state, **kw):
            kb_called.append(goal_facing)
            return dict(state, facing=goal_facing), [{'backend': 'keyboard_mock'}]
        ctrl.keyboard.turn_to = _fake_kb

        confirmed, pulses = ctrl.turn_to(
            math.pi,
            world.read(),
            read=world.read,
            send=world.send_key,
            allowed=lambda s: True,
            deadline=clk() + 2.0,
            clock=clk,
            sleep=clk.sleep,
            tolerance=0.12,
        )
        self.assertIsNotNone(confirmed)
        self.assertFalse(world.rmb_down)  # RMB guaranteed released even on fallback
        self.assertEqual(ctrl.stats.mouse_fallbacks, 1)
        self.assertEqual(ctrl.stats.keyboard_turns, 1)
        self.assertEqual(len(kb_called), 1)
        self.assertTrue(any(p.get('backend') == 'keyboard_mock' for p in pulses))

    def test_hybrid_uses_keyboard_for_small_angles_and_mouse_for_large_turns(self):
        world = _FakeWorld(facing=0.0, px_per_rad=200.0)
        clk = _FakeClock()
        ctrl = TurnController(mode='hybrid', mouse_ops=world.ops(), fast_turn_min_rad=0.45)

        kb_calls = []
        def _fake_kb(goal_facing, state, **kw):
            kb_calls.append(goal_facing)
            world.facing = goal_facing
            return dict(state, facing=goal_facing), [{'backend': 'keyboard'}]
        ctrl.keyboard.turn_to = _fake_kb

        # Small 15 deg turn (0.26 rad < 0.45) -> keyboard
        c1, _ = ctrl.turn_to(
            0.26, world.read(), read=world.read, send=world.send_key,
            allowed=lambda s: True, deadline=clk() + 2.0, clock=clk, sleep=clk.sleep, tolerance=0.12,
        )
        self.assertIsNotNone(c1)
        self.assertEqual(len(kb_calls), 1)
        self.assertEqual(ctrl.stats.mouse_turns, 0)

        # Large 180 deg turn -> mouse_rmb
        c2, _ = ctrl.turn_to(
            0.26 + math.pi, world.read(), read=world.read, send=world.send_key,
            allowed=lambda s: True, deadline=clk() + 2.0, clock=clk, sleep=clk.sleep, tolerance=0.12,
        )
        self.assertIsNotNone(c2)
        self.assertEqual(len(kb_calls), 1)
        self.assertEqual(ctrl.stats.mouse_turns, 1)

    def test_global_pluggable_controller_swap_and_default_mouse_rmb(self):
        import os
        from unittest.mock import patch
        from wowclient.turning import _env_default_mode

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WOWCLIENT_TURN_MODE', None)
            self.assertEqual(_env_default_mode(), 'mouse_rmb')
            self.assertEqual(TurnController().mode, 'mouse_rmb')
        with patch.dict(os.environ, {'WOWCLIENT_TURN_MODE': 'keyboard'}):
            self.assertEqual(_env_default_mode(), 'keyboard')

        prev = get_active_turn_controller()
        try:
            world = _FakeWorld(facing=0.0, px_per_rad=180.0)
            clk = _FakeClock()
            custom = TurnController(mode='mouse_rmb', mouse_ops=world.ops())
            set_active_turn_controller(custom)
            confirmed, _ = turn_and_confirm_pluggable(
                math.pi, world.read(), read=world.read, send=world.send_key,
                allowed=lambda s: True, deadline=clk() + 2.0, clock=clk, sleep=clk.sleep, tolerance=0.15,
            )
            self.assertIsNotNone(confirmed)
            self.assertEqual(custom.stats.mouse_turns, 1)
        finally:
            set_active_turn_controller(prev)


if __name__ == '__main__':
    unittest.main()
