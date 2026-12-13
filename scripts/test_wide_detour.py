import math
import unittest

from wowclient.constants import (
    ELWYNN_XY_RATIO,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_STRANGLETHORN,
    VK_S,
    VK_W,
    world_to_zone_norm,
    yards_to_norm_radius,
)
from wowclient.detour import attempt_detour_unstuck
from wowclient.navigation import (
    corridor_lookahead_point,
    forward_vector,
    walk_corridor_segment,
    walk_to_waypoint,
)


class InstantLease:
    def __init__(self, send, seconds, press=True):
        self.send = send
        self.seconds = seconds
        self.press = press
        self._polls = 0
        self.expired = self

    def wait(self, _timeout=0.0):
        self._polls += 1
        return self._polls >= 2

    def __enter__(self):
        if self.press:
            self.send(True)
        return self

    def __exit__(self, *_exc):
        self.send(False)


def _state(x=0.50, y=0.50, facing=0.0, **extra):
    base = dict(
        pos_x=x, pos_y=y, facing=facing, dead=False, combat=False,
        chat_open=False, game_menu=False, speed=0.0, game_ms=1000, sequence=1,
    )
    base.update(extra)
    return base


class WideDetourTests(unittest.TestCase):
    def test_layer2_disabled_wide_detour_stays_layer2_failed(self):
        st = _state(0.50, 0.50, facing=0.0)
        res = attempt_detour_unstuck(
            st,
            goal=(0.50, 0.45),
            read=lambda: dict(st),
            send=lambda _vk, _down: None,
            skip_jump=True,
            wide_detour=False,
            sleep=lambda _s: None,
            lease_type=InstantLease,
            turn_fn=lambda h, s, **_kw: s.update(facing=h),
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['stage'], 'layer2_failed')

    def test_layer3_wide_reverse_detour_clears_cliff_after_layer2_blocked(self):
        # Cliff blocks normal Layer 2 lateral moves (first 2 VK_W holds), then Layer 3
        # reverse pullback + wide flank + rejoin moves freely!
        pos = [0.50, 0.50]
        facing = [0.0]
        w_holds = [0]

        def read():
            return _state(pos[0], pos[1], facing[0])

        def turn_fn(h, _s, **_kw):
            facing[0] = h % math.tau

        def send(vk, down):
            if vk == VK_W and down:
                w_holds[0] += 1
                # Layer 2 left & right lateral moves (holds 1 & 2) are blocked by cliff
                if w_holds[0] <= 2:
                    return
                fx, fy = forward_vector(facing[0], ELWYNN_XY_RATIO)
                pos[0] += fx * 0.008
                pos[1] += fy * 0.008

        res = attempt_detour_unstuck(
            read(),
            goal=(0.50, 0.44),
            read=read,
            send=send,
            skip_jump=True,
            wide_detour=True,
            sleep=lambda _s: None,
            lease_type=InstantLease,
            turn_fn=turn_fn,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['stage'], 'layer3_wide_detour')
        self.assertTrue(res['method'].startswith('wide_detour_'))
        self.assertGreater(res['retreat_moved'], 0.0)
        self.assertGreater(res['flank_moved'], 0.0)
        self.assertGreater(res['rejoin_moved'], 0.0)

    def test_layer3_aborts_immediately_on_combat(self):
        st = _state(0.50, 0.50, facing=0.0)
        calls = [0]

        def read():
            calls[0] += 1
            out = dict(st)
            if calls[0] >= 12:
                out['combat'] = True
            return out

        res = attempt_detour_unstuck(
            st,
            goal=(0.50, 0.45),
            read=read,
            send=lambda _vk, _down: None,
            skip_jump=True,
            wide_detour=True,
            sleep=lambda _s: None,
            lease_type=InstantLease,
            turn_fn=lambda h, s, **_kw: s.update(facing=h),
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['stage'], 'aborted_gate')

    def test_stv_dbc_world_to_zone_norm_and_yard_radius(self):
        # Verify Stranglethorn Vale uses exact WorldMapArea.dbc bounds (left=2220.8333, right=-4160.4165)
        nx, ny = world_to_zone_norm(-11382.271, -216.68352, HASH_ZONE_STRANGLETHORN)
        self.assertAlmostEqual(nx, 0.3820, places=4)
        self.assertAlmostEqual(ny, 0.0502, places=4)
        # 3 yards in STV (4254 yd height) must be strictly smaller in norm units than in Elwynn (2200 yd)
        r_stv = yards_to_norm_radius(3.0, HASH_ZONE_STRANGLETHORN)
        r_elw = yards_to_norm_radius(3.0, HASH_ZONE_ELWYNN_FOREST)
        self.assertLess(r_stv, r_elw)
        self.assertAlmostEqual(r_stv, 3.0 / 4254.1660, places=6)

    def test_corridor_lookahead_pulls_back_to_bridge_centerline(self):
        # Bridge from (0.50, 0.50) due North to (0.50, 0.48); character drifted slightly east (0.5015, 0.495)
        aim, cross = corridor_lookahead_point(
            (0.5015, 0.495), (0.50, 0.50), (0.50, 0.48), lookahead=0.004, xy_ratio=ELWYNN_XY_RATIO
        )
        self.assertAlmostEqual(aim[0], 0.50, places=5)
        self.assertAlmostEqual(aim[1], 0.491, places=5)
        self.assertGreater(cross, 0.002)

    def test_walk_corridor_uses_axial_backoff_and_reaches_bridge_exit(self):
        pos = [0.50, 0.50]
        facing = [0.0]
        w_holds = [0]
        s_holds = [0]

        def read():
            return _state(pos[0], pos[1], facing[0], speed=7.0)

        def send(vk, down):
            if vk == VK_W and down:
                w_holds[0] += 1
                # First W hold stalls against bridgehead parapet; after VK_S backoff, moves freely!
                if w_holds[0] == 1:
                    return
                pos[1] -= 0.004
            elif vk == VK_S and down:
                s_holds[0] += 1
                pos[1] += 0.0005

        res = walk_corridor_segment(
            (0.50, 0.50),
            (0.50, 0.492),
            read(),
            read=read,
            send=send,
            allowed=lambda _s: True,
            arrival_radius=0.001,
            sleep=lambda _s: None,
            lease_type=InstantLease,
        )
        self.assertTrue(res.reached)
        self.assertEqual(res.reason, 'arrived')
        self.assertEqual(s_holds[0], 1)
        self.assertEqual(res.detours[0]['stage'], 'corridor_axial_backoff')

    def test_walk_to_waypoint_continuous_run_skips_stop_sleep(self):
        pos = [0.50, 0.50]
        sleeps = []

        def read():
            return _state(pos[0], pos[1], 0.0, speed=7.0)

        def send(vk, down):
            if vk == VK_W and down:
                pos[1] -= 0.0025

        res = walk_to_waypoint(
            (0.50, 0.495),
            read(),
            read=read,
            send=send,
            allowed=lambda _s: True,
            arrival_radius=0.001,
            continuous_run=True,
            sleep=lambda s: sleeps.append(s),
            lease_type=InstantLease,
        )
        self.assertTrue(res.reached)
        self.assertEqual(sleeps, [])


if __name__ == '__main__':
    unittest.main()
