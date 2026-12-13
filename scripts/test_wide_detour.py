import math
import unittest

from wowclient.constants import ELWYNN_XY_RATIO, VK_W
from wowclient.detour import attempt_detour_unstuck
from wowclient.navigation import forward_vector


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
        chat_open=False, game_menu=False, speed=0.0,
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


if __name__ == '__main__':
    unittest.main()
