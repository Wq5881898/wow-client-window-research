"""Unit tests for the reactive Frost Mage Counterspell (2139 / F9) module."""
import contextlib
from dataclasses import FrozenInstanceError
import sys
from pathlib import Path
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.combat import engage_single_target
from wowclient.constants import (
    ActionBarConfig,
    EVENT_CAST_SUCCEEDED,
    EVENT_UI_ERROR,
    REASON_RANGE,
    SPELL_COUNTERSPELL,
    VK_F9,
    VK_W,
    parse_key_spec,
)
from wowclient.counterspell import (
    CounterspellConfig,
    CounterspellTracker,
    should_counterspell,
    try_counterspell_target,
)


def _base_state(**overrides):
    state = dict(
        protocol=22,
        guid=1,
        health=1500,
        max_health=1800,
        power=2000,
        max_power=2600,
        level=37,
        xp=1000,
        xp_max=50000,
        combat=True,
        dead=False,
        speed=0.0,
        casting=False,
        chat_open=False,
        game_menu=False,
        spell_range=1,
        fire_blast_in_range=0,
        target_exists=True,
        target_dead=False,
        target_attackable=True,
        target_guid='0xCASTER1',
        target_health=1100,
        target_max_health=1400,
        target_distance=26.0,
        target_casting_telemetry=True,
        target_casting=True,
        facing=0.0,
        known_spells=(116, 2136, SPELL_COUNTERSPELL),
        attacker_serial=1,
        attacker_guid='0xCASTER1',
        game_ms=10000,
        attacker_at=9900,
        cast_started=0,
        cast_succeeded=0,
        cast_failed=0,
        last_error_reason=0,
        event_serial=10,
        events=(),
        ui_errors=0,
    )
    state.update(overrides)
    return state


@contextlib.contextmanager
def _instant_lease(fn, _dur):
    fn(True)
    try:
        yield
    finally:
        fn(False)


class TestCounterspellConfigAndDecision(unittest.TestCase):
    def test_defaults_immutability_and_round_trip(self):
        cfg = CounterspellConfig()
        self.assertTrue(cfg.enabled)
        self.assertAlmostEqual(cfg.cooldown_s, 24.0)
        self.assertAlmostEqual(cfg.max_range_yd, 30.0)
        self.assertAlmostEqual(cfg.max_close_step_s, 0.95)
        self.assertEqual(cfg.min_cast_mana, 120)
        self.assertAlmostEqual(cfg.min_player_hp_pct, 35.0)
        self.assertFalse(cfg.interrupt_own_cast)
        with self.assertRaises(FrozenInstanceError):
            cfg.enabled = False  # type: ignore[misc]
        self.assertEqual(CounterspellConfig.from_dict(cfg.to_dict()), cfg)

    def test_strict_telemetry_known_spell_key_cd_hp_mana_and_range_guards(self):
        cfg = CounterspellConfig()
        tr = CounterspellTracker(cooldown_s=24.0)

        # Missing telemetry or target not casting -> never disturb rotation
        self.assertEqual(
            should_counterspell(_base_state(target_casting_telemetry=False), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'no_telemetry'),
        )
        self.assertEqual(
            should_counterspell(_base_state(target_casting=False), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'target_not_casting'),
        )

        # Unbound key / unlearned 2139 / player casting / low mana / low HP / CD
        self.assertEqual(
            should_counterspell(_base_state(), cfg, key=None, tracker=tr, now=10.0),
            (False, 'key_unbound'),
        )
        self.assertEqual(
            should_counterspell(_base_state(known_spells=(116, 2136)), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'spell_not_known'),
        )
        self.assertEqual(
            should_counterspell(_base_state(casting=True), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'player_casting'),
        )
        self.assertEqual(
            should_counterspell(_base_state(power=119), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'low_mana'),
        )
        self.assertEqual(
            should_counterspell(_base_state(health=600, max_health=1800), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'player_hp_too_low'),
        )

        # Range classification: <=30yd -> in_range, 30..36yd -> close_in_needed, >36yd -> out_of_range
        self.assertEqual(
            should_counterspell(_base_state(target_distance=29.5), cfg, key=VK_F9, tracker=tr, now=10.0),
            (True, 'in_range'),
        )
        self.assertEqual(
            should_counterspell(
                _base_state(target_distance=34.0), cfg, key=VK_F9, tracker=tr, now=10.0, in_bounds=lambda _s: True
            ),
            (True, 'close_in_needed'),
        )
        self.assertEqual(
            should_counterspell(
                _base_state(target_distance=34.0), cfg, key=VK_F9, tracker=tr, now=10.0, in_bounds=lambda _s: False
            ),
            (False, 'out_of_bounds'),
        )
        self.assertEqual(
            should_counterspell(_base_state(target_distance=38.0), cfg, key=VK_F9, tracker=tr, now=10.0),
            (False, 'out_of_range'),
        )
        # Uncertain range (no finite dist and spell_range != 1) -> never join rotation
        self.assertEqual(
            should_counterspell(
                _base_state(target_distance=6553.5, spell_range=2, fire_blast_in_range=2),
                cfg, key=VK_F9, tracker=tr, now=10.0,
            ),
            (False, 'out_of_range'),
        )

        # Cooldown enforcement
        tr.record_success(10.0)
        self.assertEqual(
            should_counterspell(_base_state(), cfg, key=VK_F9, tracker=tr, now=25.0),
            (False, 'on_cooldown'),
        )
        self.assertEqual(
            should_counterspell(_base_state(), cfg, key=VK_F9, tracker=tr, now=34.1),
            (True, 'in_range'),
        )


class TestTryCounterspellExecutor(unittest.TestCase):
    def test_in_range_casts_f9_immediately_and_starts_24s_cd(self):
        cfg = CounterspellConfig()
        tr = CounterspellTracker()
        now = [50.0]
        events = []
        serial = [10]
        target_casting = [True]
        keys = []

        def read():
            return _base_state(
                target_distance=24.0,
                target_casting=target_casting[0],
                event_serial=serial[0],
                events=tuple(events),
            )

        def send(k, down):
            if down:
                keys.append(k)
                if k == VK_F9:
                    serial[0] += 1
                    events.append(dict(serial=serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_COUNTERSPELL, reason=0))
                    target_casting[0] = False

        res = try_counterspell_target(
            read(),
            '0xCASTER1',
            cfg,
            read=read,
            send=send,
            running=lambda: True,
            key=VK_F9,
            tracker=tr,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=_instant_lease,
        )
        self.assertTrue(res['attempted'])
        self.assertTrue(res['succeeded'])
        self.assertFalse(res['closed_in'])
        self.assertEqual(res['reason'], 'succeeded')
        self.assertEqual(keys, [VK_F9])
        self.assertFalse(tr.ready(read(), now[0] + 10.0, spell_id=SPELL_COUNTERSPELL, require_known=True))

    def test_close_in_from_34yd_enters_30yd_while_casting_and_counterspells(self):
        cfg = CounterspellConfig(max_close_step_s=0.95, poll_interval_s=0.05)
        tr = CounterspellTracker()
        now = [100.0]
        dist = [34.0]
        target_casting = [True]
        serial = [20]
        events = []
        w_held = [False]
        keys = []

        def read():
            return _base_state(
                target_distance=dist[0],
                speed=(7.0 if w_held[0] else 0.0),
                target_casting=target_casting[0],
                event_serial=serial[0],
                events=tuple(events),
            )

        def send(k, down):
            if down:
                keys.append(k)
            if k == VK_W:
                w_held[0] = bool(down)
            elif k == VK_F9 and down:
                serial[0] += 1
                events.append(dict(serial=serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_COUNTERSPELL, reason=0))
                target_casting[0] = False

        def sleep_fn(dt):
            now[0] += dt
            if w_held[0]:
                dist[0] = max(20.0, dist[0] - 7.0 * dt)

        res = try_counterspell_target(
            read(),
            '0xCASTER1',
            cfg,
            read=read,
            send=send,
            running=lambda: True,
            key=VK_F9,
            tracker=tr,
            in_bounds=lambda _s: True,
            clock=lambda: now[0],
            sleep=sleep_fn,
            lease_type=_instant_lease,
        )
        self.assertTrue(res['closed_in'])
        self.assertTrue(res['attempted'])
        self.assertTrue(res['succeeded'])
        self.assertLessEqual(res['close_step_s'], 0.95)
        self.assertLessEqual(dist[0], 30.0)
        self.assertEqual(keys, [VK_W, VK_F9])

    def test_close_in_aborts_immediately_on_stop_cast_out_of_bounds_or_obstacle_stall(self):
        cfg = CounterspellConfig(max_close_step_s=0.95, poll_interval_s=0.05)

        # Case A: target finishes casting mid-step -> stop W immediately, NEVER press F9
        now_a = [0.0]
        ticks_a = [0]
        keys_a = []

        def read_a():
            ticks_a[0] += 1
            return _base_state(
                target_distance=34.0,
                speed=7.0,
                target_casting=(ticks_a[0] <= 2),
            )

        res_a = try_counterspell_target(
            _base_state(target_distance=34.0, target_casting=True),
            '0xCASTER1',
            cfg,
            read=read_a,
            send=lambda k, d: keys_a.append((k, d)),
            running=lambda: True,
            key=VK_F9,
            tracker=CounterspellTracker(),
            in_bounds=lambda _s: True,
            clock=lambda: now_a[0],
            sleep=lambda dt: now_a.__setitem__(0, now_a[0] + dt),
            lease_type=_instant_lease,
        )
        self.assertTrue(res_a['closed_in'])
        self.assertFalse(res_a['attempted'])
        self.assertEqual(res_a['reason'], 'target_stopped_casting')
        self.assertNotIn(VK_F9, [k for k, _ in keys_a])

        # Case B: steps out of safe bounds -> aborts immediately, NEVER press F9
        now_b = [0.0]
        ticks_b = [0]
        keys_b = []
        res_b = try_counterspell_target(
            _base_state(target_distance=34.0, target_casting=True),
            '0xCASTER1',
            cfg,
            read=lambda: (ticks_b.__setitem__(0, ticks_b[0] + 1) or _base_state(target_distance=33.0, speed=7.0)),
            send=lambda k, d: keys_b.append((k, d)),
            running=lambda: True,
            key=VK_F9,
            tracker=CounterspellTracker(),
            in_bounds=lambda _s: ticks_b[0] < 2,
            clock=lambda: now_b[0],
            sleep=lambda dt: now_b.__setitem__(0, now_b[0] + dt),
            lease_type=_instant_lease,
        )
        self.assertTrue(res_b['closed_in'])
        self.assertFalse(res_b['attempted'])
        self.assertEqual(res_b['reason'], 'out_of_bounds')
        self.assertNotIn(VK_F9, [k for k, _ in keys_b])

        # Case C: obstacle stall (speed==0 past grace + stall window) -> aborts cleanly
        now_c = [0.0]
        keys_c = []
        res_c = try_counterspell_target(
            _base_state(target_distance=34.0, target_casting=True),
            '0xCASTER1',
            cfg,
            read=lambda: _base_state(target_distance=34.0, speed=0.0, target_casting=True),
            send=lambda k, d: keys_c.append((k, d)),
            running=lambda: True,
            key=VK_F9,
            tracker=CounterspellTracker(),
            in_bounds=lambda _s: True,
            clock=lambda: now_c[0],
            sleep=lambda dt: now_c.__setitem__(0, now_c[0] + dt),
            lease_type=_instant_lease,
        )
        self.assertTrue(res_c['closed_in'])
        self.assertFalse(res_c['attempted'])
        self.assertEqual(res_c['reason'], 'obstacle_stall')
        self.assertLess(res_c['close_step_s'], 0.95)
        self.assertNotIn(VK_F9, [k for k, _ in keys_c])

    def test_engage_single_target_triggers_counterspell_only_when_telemetry_confirms_cast(self):
        guid = 0xF130000000000909
        bolt_key = parse_key_spec('3')
        now = [10.0]
        hp = [250]
        dead = [False]
        combat = [True]
        cast_end = [0.0]
        target_casting = [True]
        bolt_casts = [0]
        serial = [1]
        ev_ring = []
        keys_pressed = []

        def read():
            casting = now[0] < cast_end[0]
            return dict(
                protocol=22,
                guid=1, target_guid=guid, health=1500, max_health=1800,
                power=2000, max_power=2600, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                chat_open=False, game_menu=False, spell_range=1, fire_blast_in_range=0,
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400, target_distance=25.0,
                target_casting_telemetry=True, target_casting=target_casting[0],
                facing=0.0, known_spells=(116, 2136, SPELL_COUNTERSPELL),
                attacker_serial=1, attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=bolt_casts[0], cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=serial[0],
                events=tuple(ev_ring[-4:]), ui_errors=0,
            )

        def send(k, down):
            if not down:
                return
            keys_pressed.append(k)
            if k == VK_F9:
                serial[0] += 1
                ev_ring.append(dict(serial=serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_COUNTERSPELL, reason=0))
                target_casting[0] = False
            elif k == bolt_key:
                bolt_casts[0] += 1
                serial[0] += 1
                ev_ring.append(dict(serial=serial[0], kind=1, spell=116, reason=0))
                cast_end[0] = now[0] + 0.25
                hp[0] = 0
                dead[0] = True
                combat[0] = False

        res = engage_single_target(
            read(),
            guid,
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=None,
                icy_veins_key=None, ice_barrier_key=None, counterspell_key=VK_F9,
            ),
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=_instant_lease,
        )
        self.assertEqual(res.skill_stats.get('counterspell_attempts'), 1)
        self.assertEqual(res.skill_stats.get('counterspell_succeeded'), 1)
        self.assertEqual(res.skill_stats.get('frostbolt_started'), 1)
        # Counterspell fired FIRST before Frostbolt!
        self.assertEqual(keys_pressed[:2], [VK_F9, bolt_key])


if __name__ == '__main__':
    unittest.main()
