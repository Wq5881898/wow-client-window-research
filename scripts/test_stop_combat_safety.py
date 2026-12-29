"""HR-005 P0 regression tests: NEVER abort mid-pull / mid-combat on `/stop`,
and ALWAYS transition into defensive `guard_standby` when `after='guard'`."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.owner import ClientRuntime, has_active_or_pending_combat
from wowclient.recovery import ensure_safe_finish, guard_standby


class _FakeLease:
    def __init__(self, fn, _dur):
        self._fn = fn
        self.expired = SimpleNamespace(wait=lambda _dt: True)

    def __enter__(self):
        self._fn(True)
        return self

    def __exit__(self, *a):
        self._fn(False)
        return False


def _frame(**overrides):
    base = {
        'sequence': 1, 'game_ms': 1000, 'health': 712, 'max_health': 712,
        'power': 2000, 'max_power': 2190, 'combat': False, 'dead': False,
        'casting': False, 'speed': 0.0, 'pos_x': 0.36, 'pos_y': 0.12,
        'facing': 0.0, 'chat_open': False, 'game_menu': False,
        'frost_armor': True, 'armor_active': True, 'arcane_intellect': True,
        'target_exists': False, 'target_attackable': False, 'target_dead': False,
        'target_attacking_player': False, 'target_guid': '', 'attacker_guid': '',
        'consumables_telemetry': True, 'has_food': True, 'has_water': True,
        'money': 1000, 'bag_items': 20, 'events': [], 'ui_errors': 0,
        'player_guid': '0x000000000000000F', 'zone_hash': 7960,
    }
    base.update(overrides)
    return base


class _FakeRuntime:
    def __init__(self, frames, command='stop'):
        self._frames = [dict(f) for f in frames]
        self._idx = 0
        self._seq = 0
        self.command = command
        self.handed_off = False
        self._t = 0.0
        self.latest = dict(self._frames[0])
        self.report = {}
        self.io = SimpleNamespace(capture=lambda *a, **kw: None)
        self.telemetry = SimpleNamespace(display_check=lambda: {'ready': False})

    @property
    def running(self):
        return self.command == 'run'

    @property
    def running_for_combat(self):
        if self.command == 'run':
            return True
        if self.command == 'stop':
            return has_active_or_pending_combat(self.latest)
        return False

    def clock(self):
        return self._t

    def sleep(self, dt):
        self._t += float(dt)

    def phase(self, *_a, **_kw):
        pass

    def persist(self, **_kw):
        pass

    def send_key(self, *_a, **_kw):
        pass

    def tap_key(self, *_a, **_kw):
        pass

    def read(self, **_kw):
        self._seq += 1
        if self._idx < len(self._frames):
            st = dict(self._frames[self._idx])
            self._idx += 1
        else:
            st = dict(self._frames[-1])
        st['sequence'] = self._seq
        st['game_ms'] = 1000 + self._seq * 100
        self.latest = st
        return st

    def wait_ready(self, **_kw):
        return self.read()


class TestHR005StopNeverDropsPullOrGuard(unittest.TestCase):
    def test_running_for_combat_stays_true_during_mid_cast_opener_on_stop(self):
        st_pull = _frame(
            combat=False, casting=True,
            target_exists=True, target_attackable=True, target_dead=False,
            target_guid='0xF1300002A901054C',
        )
        self.assertTrue(has_active_or_pending_combat(st_pull))
        rt = _FakeRuntime([st_pull], command='stop')
        self.assertTrue(rt.running_for_combat)
        # Once target dies and casting ends with combat=False, stop is allowed
        rt.latest = _frame(combat=False, casting=False, target_exists=False)
        self.assertFalse(rt.running_for_combat)

    def test_ensure_safe_finish_on_stop_waits_for_in_flight_pull_drains_combat_and_enters_guard(self):
        """Reproduces STV v1 incident: `/stop` arrives while Frostbolt is mid-cast (`combat=False, casting=True`).
        Must wait for projectile landing (`combat=True`), drain combat cleanly, AND enter `guard_standby`."""
        frames = [
            _frame(combat=False, casting=True, target_exists=True, target_attackable=True, target_dead=False),
            _frame(combat=False, casting=False, target_exists=True, target_attackable=True, target_dead=False),
            _frame(combat=True, casting=False, target_exists=True, target_attackable=True, target_dead=False, health=680),
            _frame(combat=False, casting=False, target_exists=False, health=680),
        ]
        rt = _FakeRuntime(frames, command='stop')
        drained = []

        def fake_drain(_rt, **_kw):
            drained.append(True)
            st_clear = _frame(combat=False, casting=False, target_exists=False, health=680)
            _rt._frames = [st_clear]
            _rt._idx = 0
            _rt.latest = st_clear
            return st_clear, [{'outcome': 'killed', 'xp_gain': 210}]

        with mock.patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain), \
             mock.patch('wowclient.recovery.rest_until_ready', side_effect=lambda _rt, **_kw: _frame(combat=False, health=712)):
            res = ensure_safe_finish(
                rt,
                after='guard',
                guard_duration_s=0.35,
                lease_type=_FakeLease,
            )

        self.assertTrue(drained, 'Must catch in-flight pull landing and drain combat!')
        self.assertIsNotNone(res['guard'], 'Must enter guard_standby after /stop when after=guard!')
        self.assertEqual(res['result'], 'guard_completed')

    def test_guard_standby_on_stop_defends_against_ambush_and_never_skips(self):
        """When entered via `ensure_safe_finish(..., after='guard')` on `/stop`,
        guard_standby MUST stay live and counterattack ambushes until duration expires."""
        frames = [
            _frame(combat=False),
            _frame(combat=False),
            _frame(combat=True, health=650),
            _frame(combat=False, health=650),
        ]
        rt = _FakeRuntime(frames, command='stop')
        fought_ambushes = []

        def fake_drain(_rt, **_kw):
            fought_ambushes.append(True)
            st_clear = _frame(combat=False, health=650)
            _rt.latest = st_clear
            return st_clear, [{'outcome': 'killed', 'xp_gain': 200}]

        with mock.patch('wowclient.recovery._drain_combat_first', side_effect=fake_drain), \
             mock.patch('wowclient.recovery.rest_until_ready', side_effect=lambda _rt, **_kw: _frame(combat=False, health=712)):
            res = ensure_safe_finish(
                rt,
                after='guard',
                guard_duration_s=0.30,
                lease_type=_FakeLease,
            )

        self.assertTrue(fought_ambushes, 'Post-stop guard_standby must counterattack ambushes!')
        self.assertEqual(res['result'], 'guard_completed')


if __name__ == '__main__':
    unittest.main()
