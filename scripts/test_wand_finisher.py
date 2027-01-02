"""Unit tests for the pluggable Frost Mage wand finisher module."""
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.wand_finisher import (
    WandFinisherConfig,
    should_use_wand_finisher,
    try_wand_finish,
)


def _base_state(**overrides):
    state = dict(
        health=1600,
        max_health=2000,
        power=1500,
        max_power=3000,
        combat=True,
        dead=False,
        casting=False,
        chat_open=False,
        game_menu=False,
        target_exists=True,
        target_dead=False,
        target_attackable=True,
        target_guid='0xMOB1',
        target_health=90,
        target_max_health=2000,
        spell_range=1,
        target_distance=18.0,
        xp=1000,
        level=48,
    )
    state.update(overrides)
    return state


def _enabled_cfg(**overrides):
    kwargs = dict(enabled=True, wand_key='F8')
    kwargs.update(overrides)
    return WandFinisherConfig(**kwargs)


class TestWandFinisherDecision(unittest.TestCase):
    def test_disabled_by_default_and_missing_wand_key(self):
        default_cfg = WandFinisherConfig()
        self.assertFalse(default_cfg.enabled)
        self.assertIsNone(default_cfg.wand_key)

        ok, reason = should_use_wand_finisher(_base_state(), default_cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'disabled')

        no_key_cfg = WandFinisherConfig(enabled=True, wand_key=None)
        ok, reason = should_use_wand_finisher(_base_state(), no_key_cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'no_wand_key')

        blank_key_cfg = WandFinisherConfig(enabled=True, wand_key='   ')
        ok, reason = should_use_wand_finisher(_base_state(), blank_key_cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'no_wand_key')

    def test_healthy_single_mob_at_or_below_5pct_with_fire_blast_on_cd(self):
        cfg = _enabled_cfg()
        # 90 / 2000 = 4.5% <= 5.0%
        ok, reason = should_use_wand_finisher(
            _base_state(target_health=90, target_max_health=2000),
            cfg,
            fire_blast_ready=False,
            attacker_count=1,
            shots_used=0,
        )
        self.assertTrue(ok)
        self.assertEqual(reason, 'wand_execute_ok')

        # Exact 5.0% boundary (100 / 2000) and exact 50.0% player HP (1000 / 2000)
        ok_edge, reason_edge = should_use_wand_finisher(
            _base_state(health=1000, max_health=2000, target_health=100, target_max_health=2000),
            cfg,
            fire_blast_ready=False,
            attacker_count=1,
        )
        self.assertTrue(ok_edge)
        self.assertEqual(reason_edge, 'wand_execute_ok')

    def test_fire_blast_ready_defers_to_fire_blast(self):
        cfg = _enabled_cfg(fire_blast_on_cd=True)
        ok, reason = should_use_wand_finisher(
            _base_state(),
            cfg,
            fire_blast_ready=True,
            attacker_count=1,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, 'fire_blast_ready')

        # When fire_blast_on_cd gate is explicitly disabled, wand is allowed
        cfg_no_defer = _enabled_cfg(fire_blast_on_cd=False)
        ok2, reason2 = should_use_wand_finisher(
            _base_state(),
            cfg_no_defer,
            fire_blast_ready=True,
            attacker_count=1,
        )
        self.assertTrue(ok2)
        self.assertEqual(reason2, 'wand_execute_ok')

    def test_refuses_when_player_hp_below_50pct(self):
        cfg = _enabled_cfg(min_player_hp_pct=50.0)
        ok, reason = should_use_wand_finisher(
            _base_state(health=999, max_health=2000),  # 49.95%
            cfg,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, 'player_hp_too_low')

    def test_refuses_on_multi_mob_attackers(self):
        cfg = _enabled_cfg(max_attackers=1)
        for count in (2, 3):
            ok, reason = should_use_wand_finisher(
                _base_state(),
                cfg,
                attacker_count=count,
            )
            self.assertFalse(ok)
            self.assertEqual(reason, 'too_many_attackers')

    def test_refuses_when_target_hp_above_5pct(self):
        cfg = _enabled_cfg(target_hp_pct_max=5.0)
        ok, reason = should_use_wand_finisher(
            _base_state(target_health=101, target_max_health=2000),  # 5.05%
            cfg,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, 'target_hp_pct_too_high')

    def test_target_hp_abs_max_cap(self):
        cfg = _enabled_cfg(target_hp_pct_max=5.0, target_hp_abs_max=180)
        # 250 / 10000 = 2.5% (passes pct), but 250 > 180 (fails abs cap)
        ok_high, reason_high = should_use_wand_finisher(
            _base_state(target_health=250, target_max_health=10000),
            cfg,
        )
        self.assertFalse(ok_high)
        self.assertEqual(reason_high, 'target_hp_abs_too_high')

        # Exact 180 boundary passes
        ok_eq, reason_eq = should_use_wand_finisher(
            _base_state(target_health=180, target_max_health=10000),
            cfg,
        )
        self.assertTrue(ok_eq)
        self.assertEqual(reason_eq, 'wand_execute_ok')

    def test_range_combat_casting_and_shot_budget_guards(self):
        cfg = _enabled_cfg(require_in_range=True, max_shots=2)

        ok, reason = should_use_wand_finisher(_base_state(spell_range=0), cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'out_of_range')

        # Frostbolt 36yd spell_range==1 but target is 33yd (> 30yd wand max)
        ok, reason = should_use_wand_finisher(
            _base_state(spell_range=1, target_distance=33.0), cfg
        )
        self.assertFalse(ok)
        self.assertEqual(reason, 'out_of_range')

        # Range check skipped when require_in_range=False
        ok, reason = should_use_wand_finisher(
            _base_state(spell_range=0, target_distance=35.0),
            _enabled_cfg(require_in_range=False),
        )
        self.assertTrue(ok)
        self.assertEqual(reason, 'wand_execute_ok')

        ok, reason = should_use_wand_finisher(_base_state(combat=False), cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'not_in_combat')

        ok, reason = should_use_wand_finisher(_base_state(dead=True), cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'player_dead')

        ok, reason = should_use_wand_finisher(_base_state(casting=True), cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'player_casting')

        ok, reason = should_use_wand_finisher(_base_state(chat_open=True), cfg)
        self.assertFalse(ok)
        self.assertEqual(reason, 'ui_blocked')

        ok, reason = should_use_wand_finisher(_base_state(), cfg, shots_used=2)
        self.assertFalse(ok)
        self.assertEqual(reason, 'max_shots_reached')


class TestTryWandFinishExecutor(unittest.TestCase):
    def test_kills_target_in_one_shot(self):
        cfg = _enabled_cfg(wand_key='F8', max_shots=2, shoot_wait_s=1.6)
        taps = []
        now = [0.0]

        def tap(k):
            taps.append(k)

        def sleep(dt):
            now[0] += dt

        def read():
            # Target dies on the second tick (0.4s after shot)
            if now[0] >= 0.39:
                return _base_state(target_health=0, target_dead=True, combat=False, xp=1250)
            return _base_state(target_health=90)

        res = try_wand_finish(
            _base_state(target_health=90),
            cfg,
            tap_key_fn=tap,
            read_fn=read,
            sleep_fn=sleep,
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['used'])
        self.assertTrue(res['killed'])
        self.assertEqual(res['shots'], 1)
        self.assertEqual(res['reason'], 'target_killed')
        self.assertTrue(res['state']['target_dead'])
        self.assertEqual(taps, ['F8'])
        self.assertLess(now[0], cfg.shoot_wait_s)

    def test_stops_cleanly_on_player_hp_drop(self):
        cfg = _enabled_cfg(wand_key='F8', min_player_hp_pct=50.0, max_shots=2, shoot_wait_s=1.6)
        taps = []
        now = [0.0]

        def sleep(dt):
            now[0] += dt

        def read():
            # Mob crits player below 50% on tick 2
            if now[0] >= 0.39:
                return _base_state(health=800, max_health=2000, target_health=45)
            return _base_state(health=1600, max_health=2000, target_health=90)

        res = try_wand_finish(
            _base_state(health=1600, max_health=2000, target_health=90),
            cfg,
            tap_key_fn=taps.append,
            read_fn=read,
            sleep_fn=sleep,
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['used'])
        self.assertFalse(res['killed'])
        self.assertEqual(res['shots'], 1)
        self.assertEqual(res['reason'], 'player_hp_too_low')
        self.assertEqual(res['state']['health'], 800)
        self.assertEqual(taps, ['F8'])

    def test_stops_cleanly_at_max_shots(self):
        cfg = _enabled_cfg(wand_key='F8', max_shots=2, finish_extension_shots=0, shoot_wait_s=1.0)
        taps = []
        now = [0.0]

        def sleep(dt):
            now[0] += dt

        def read():
            hp = max(10, 90 - 30 * len(taps))
            return _base_state(target_health=hp)

        res = try_wand_finish(
            _base_state(target_health=90),
            cfg,
            tap_key_fn=taps.append,
            read_fn=read,
            sleep_fn=sleep,
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['used'])
        self.assertFalse(res['killed'])
        self.assertEqual(res['shots'], 2)
        self.assertEqual(res['extension_shots'], 0)
        self.assertEqual(res['reason'], 'max_shots_reached')
        self.assertEqual(taps, ['F8', 'F8'])
        self.assertAlmostEqual(now[0], 2.0, places=5)

    def test_stops_cleanly_on_player_death_and_combat_exit(self):
        cfg = _enabled_cfg(wand_key='F8', max_shots=2, shoot_wait_s=1.0)

        # Player dies on first tick
        res_dead = try_wand_finish(
            _base_state(),
            cfg,
            tap_key_fn=lambda _: None,
            read_fn=lambda: _base_state(dead=True, health=0),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res_dead['used'])
        self.assertFalse(res_dead['killed'])
        self.assertEqual(res_dead['shots'], 1)
        self.assertEqual(res_dead['reason'], 'player_dead')

        # Combat exits without kill confirmation (e.g. evade/reset)
        res_exit = try_wand_finish(
            _base_state(),
            cfg,
            tap_key_fn=lambda _: None,
            read_fn=lambda: _base_state(combat=False, target_dead=False, target_health=90),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(res_exit['used'])
        self.assertFalse(res_exit['killed'])
        self.assertEqual(res_exit['shots'], 1)
        self.assertEqual(res_exit['reason'], 'combat_exited')

    def test_refuses_without_tapping_when_gate_blocks_or_budget_partial(self):
        taps = []
        res_blocked = try_wand_finish(
            _base_state(),
            _enabled_cfg(),
            tap_key_fn=taps.append,
            read_fn=_base_state,
            sleep_fn=lambda _: None,
            fire_blast_ready=True,
        )
        self.assertFalse(res_blocked['used'])
        self.assertFalse(res_blocked['killed'])
        self.assertEqual(res_blocked['shots'], 0)
        self.assertEqual(res_blocked['reason'], 'fire_blast_ready')
        self.assertEqual(taps, [])

        # Respects pre-existing shots_used=1 with max_shots=2 (extension disabled) -> fires only 1 more shot
        res_partial = try_wand_finish(
            _base_state(),
            _enabled_cfg(max_shots=2, finish_extension_shots=0, shoot_wait_s=0.4),
            tap_key_fn=taps.append,
            read_fn=lambda: _base_state(target_health=40),
            sleep_fn=lambda _: None,
            shots_used=1,
        )
        self.assertTrue(res_partial['used'])
        self.assertFalse(res_partial['killed'])
        self.assertEqual(res_partial['shots'], 1)
        self.assertEqual(res_partial['extension_shots'], 0)
        self.assertEqual(res_partial['reason'], 'max_shots_reached')
        self.assertEqual(taps, ['F8'])


class TestWandFinisherConfigParsing(unittest.TestCase):
    def test_from_dict_round_trip_and_immutability(self):
        original = WandFinisherConfig(
            enabled=True,
            wand_key='F8',
            target_hp_pct_max=6.5,
            target_hp_abs_max=180,
            min_player_hp_pct=55.0,
            max_attackers=1,
            require_in_range=True,
            fire_blast_on_cd=False,
            max_shots=3,
            finish_extension_shots=1,
            shoot_wait_s=1.4,
        )
        as_dict = original.to_dict()
        restored = WandFinisherConfig.from_dict(as_dict)
        self.assertEqual(restored, original)

        # Frozen dataclass immutability
        with self.assertRaises(FrozenInstanceError):
            restored.enabled = False  # type: ignore[misc]

    def test_from_dict_defaults_unknown_keys_and_nested_keys_fallback(self):
        self.assertEqual(WandFinisherConfig.from_dict({}), WandFinisherConfig())
        self.assertEqual(WandFinisherConfig.from_dict(None), WandFinisherConfig())

        profile_like = {
            'enabled': True,
            'target_hp_abs_max': '180',
            'unknown_future_field': 12345,
            'keys': {'wand_key': ' F9 '},
        }
        cfg = WandFinisherConfig.from_dict(profile_like)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.wand_key, 'F9')
        self.assertEqual(cfg.target_hp_abs_max, 180)
        self.assertEqual(cfg.target_hp_pct_max, 5.0)
        self.assertEqual(cfg.min_player_hp_pct, 50.0)
        self.assertEqual(cfg.max_shots, 2)
        self.assertEqual(cfg.finish_extension_shots, 2)
        self.assertEqual(cfg.shoot_wait_s, 1.6)

        self.assertEqual(WandFinisherConfig.from_dict({'finish_extension_shots': 0}).finish_extension_shots, 0)
        self.assertEqual(WandFinisherConfig.from_dict({'finish_extension_shots': -3}).finish_extension_shots, 0)

        blank = WandFinisherConfig.from_dict({'enabled': True, 'wand_key': '  '})
        self.assertIsNone(blank.wand_key)


class TestWandFinisherLiveConfigAndCombatHook(unittest.TestCase):
    def test_load_live_wand_finisher_config_reads_profile(self):
        import json
        from wowclient.constants import DEFAULT_ACTION_BAR_PROFILE_PATH, load_live_wand_finisher_config, parse_key_spec, KeyChord

        profile_enabled = bool(json.loads(DEFAULT_ACTION_BAR_PROFILE_PATH.read_text(encoding='utf-8')).get('wand_finisher', {}).get('enabled', False))
        cfg = load_live_wand_finisher_config()
        self.assertEqual(cfg.enabled, profile_enabled)
        self.assertEqual(cfg.wand_key, 'Shift+1')
        self.assertAlmostEqual(cfg.target_hp_pct_max, 12.0)
        self.assertTrue(cfg.auto_two_shot_threshold)
        parsed = parse_key_spec(cfg.wand_key)
        self.assertIsInstance(parsed, KeyChord)

    def test_combat_hook_fires_wand_finisher_and_exits_on_kill(self):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, parse_key_spec
        from wowclient.rotation import SkillCooldownTracker

        guid = 0xF130000000000001
        states = [
            dict(
                guid=1, target_guid=guid, health=2000, max_health=2000,
                power=3000, max_power=3000, level=60, xp=1000,
                combat=True, dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                target_dead=False, target_attackable=True,
                target_health=100, target_max_health=4000,
                target_distance=15.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid, game_ms=1000, attacker_at=900,
            ),
            dict(
                guid=1, target_guid=guid, health=2000, max_health=2000,
                power=3000, max_power=3000, level=60, xp=1300,
                combat=False, dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                target_dead=True, target_attackable=False,
                target_health=0, target_max_health=4000,
                target_distance=15.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=0, game_ms=1200, attacker_at=900,
            ),
        ]
        idx = [0]

        def read_fn():
            return dict(states[min(idx[0], len(states) - 1)])

        sent = []

        def send_fn(key, down):
            sent.append((key, down))
            if down:
                idx[0] = 1

        now = [10.0]

        def fake_clock():
            return now[0]

        def fake_sleep(dt):
            now[0] += dt

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        fb_tr = SkillCooldownTracker(8.0)
        fb_tr.record_success(now[0])
        wf_cfg = WandFinisherConfig(enabled=True, wand_key='Shift+1', target_hp_pct_max=5.0)
        res = engage_single_target(
            read_fn(),
            guid,
            read=read_fn,
            send=send_fn,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(prefer_frostbolt=True),
            wand_finisher_config=wf_cfg,
            session_cooldowns={'fire_blast': fb_tr},
            clock=fake_clock,
            sleep=fake_sleep,
            lease_type=fake_lease,
        )
        expected_key = parse_key_spec('Shift+1')
        self.assertTrue(any(k == expected_key and d for k, d in sent))
        self.assertEqual(res.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(res.outcome, 'target_dead_or_gone')

    def test_combat_hook_confirms_ooc_kill_and_tracks_unconfirmed_ooc(self):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig
        from wowclient.rotation import SkillCooldownTracker

        guid = 0xF130000000000002
        # Frame 0: in combat <= 5%; Frame 1: combat exited with no XP/target_dead yet;
        # Frame 2: next tick confirms target_dead=True.
        states = [
            dict(
                guid=1, target_guid=guid, health=2000, max_health=2000,
                power=3000, max_power=3000, level=60, xp=1000,
                combat=True, dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                target_dead=False, target_attackable=True,
                target_health=100, target_max_health=4000,
                target_distance=15.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid, game_ms=1000, attacker_at=900,
            ),
            dict(
                guid=1, target_guid=guid, health=2000, max_health=2000,
                power=3000, max_power=3000, level=60, xp=1000,
                combat=False, dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                target_dead=False, target_attackable=True,
                target_health=40, target_max_health=4000,
                target_distance=15.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=0, game_ms=1100, attacker_at=900,
            ),
            dict(
                guid=1, target_guid=guid, health=2000, max_health=2000,
                power=3000, max_power=3000, level=60, xp=1000,
                combat=False, dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                target_dead=True, target_attackable=False,
                target_health=0, target_max_health=4000,
                target_distance=15.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=0, game_ms=1200, attacker_at=900,
            ),
        ]
        idx = [0]

        def read_fn():
            cur = dict(states[min(idx[0], len(states) - 1)])
            if idx[0] >= 1:
                idx[0] += 1
            return cur

        def send_fn(key, down):
            if down and idx[0] == 0:
                idx[0] = 1

        now = [10.0]

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        fb_tr = SkillCooldownTracker(8.0)
        fb_tr.record_success(now[0])
        wf_cfg = WandFinisherConfig(enabled=True, wand_key='Shift+1', target_hp_pct_max=5.0)
        res = engage_single_target(
            dict(states[0]),
            guid,
            read=read_fn,
            send=send_fn,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(prefer_frostbolt=True),
            wand_finisher_config=wf_cfg,
            session_cooldowns={'fire_blast': fb_tr},
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=fake_lease,
        )
        self.assertEqual(res.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(res.outcome, 'target_dead_or_gone')

    def test_hr034_two_wand_shot_dynamic_threshold_and_observed_damage(self):
        from wowclient.constants import load_live_wand_finisher_config

        # Baseline action_bar_profile.json enables auto_two_shot_threshold, strict 3-shot adaptive cap & 12% pct floor
        cfg = load_live_wand_finisher_config(enabled=True)
        self.assertTrue(cfg.auto_two_shot_threshold)
        self.assertTrue(cfg.strict_shot_budget_cap)
        self.assertEqual(cfg.max_shots, 3)
        self.assertGreaterEqual(cfg.target_hp_pct_max, 12.0)

        # Lv32 mob at 120 / 950 HP (12.6% > 12.0% pct, <= 3 * 46 = 138 HP -> within 3-shot adaptive budget!)
        st_killable = _base_state(level=32, health=650, max_health=712, target_health=120, target_max_health=950)
        ok, reason = should_use_wand_finisher(st_killable, cfg, fire_blast_ready=False, attacker_count=1)
        self.assertTrue(ok, reason)
        self.assertEqual(reason, 'wand_execute_ok')

        # Mob at 250 / 950 HP (> 3 shots = 138 HP) -> strict 3-shot cap rejects, cast Frostbolt instead
        st_too_high = _base_state(level=32, health=650, max_health=712, target_health=250, target_max_health=950)
        ok2, reason2 = should_use_wand_finisher(st_too_high, cfg, fire_blast_ready=False, attacker_count=1)
        self.assertFalse(ok2)
        self.assertEqual(reason2, 'target_hp_exceeds_shot_budget')

        # Observed wand damage of 75/shot allows 2-shot kill up to 150 HP (15.8% <= 20% cap)
        st_obs = _base_state(level=32, health=650, max_health=712, target_health=145, target_max_health=950)
        ok3, reason3 = should_use_wand_finisher(
            st_obs, cfg, fire_blast_ready=False, attacker_count=1, observed_wand_dmg=75.0
        )
        self.assertTrue(ok3, reason3)

    def test_hr034_wand_no_damage_aborts_after_first_shot_failsafe(self):
        cfg = _enabled_cfg(auto_two_shot_threshold=True, target_hp_pct_max=12.0, max_shots=2, shoot_wait_s=1.2)
        now = [0.0]
        taps = []
        st = _base_state(level=32, health=650, max_health=712, target_health=100, target_max_health=950)

        res = try_wand_finish(
            dict(st),
            cfg,
            tap_key_fn=lambda k: taps.append(k),
            read_fn=lambda: dict(st),  # HP never drops (e.g. Shoot unbound or no wand equipped)
            sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
            clock_fn=lambda: now[0],
        )
        self.assertEqual(len(taps), 1)
        self.assertEqual(res['shots'], 1)
        self.assertEqual(res['reason'], 'wand_no_damage')
        self.assertFalse(res['killed'])


class TestProjectileLandingWaitAndWandRegressions(unittest.TestCase):
    def test_projectile_wait_gate_thresholds_and_safety_guards(self):
        from wowclient.wand_finisher import should_wait_for_projectile_before_wand

        cfg = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            min_player_hp_pct=50.0,
            max_shots=2,
            projectile_wait_s=0.75,
        )
        # Lv35 mob 1403 max HP; observed bolt=250, wand budget=max(12%*1403=168, 2*67=134)=168 -> threshold=418
        st_low = _base_state(level=35, health=1020, max_health=1020, target_health=310, target_max_health=1403)
        ok, thresh = should_wait_for_projectile_before_wand(
            st_low, cfg, observed_bolt_dmg=250.0, fire_blast_ready=False, attacker_count=1
        )
        self.assertTrue(ok)
        self.assertEqual(thresh, 418)

        # High HP mob (900 HP >> 418) -> zero wait so DPS loop stays at full speed
        st_high = _base_state(level=35, health=1020, max_health=1020, target_health=900, target_max_health=1403)
        ok_hi, thresh_hi = should_wait_for_projectile_before_wand(
            st_high, cfg, observed_bolt_dmg=250.0, fire_blast_ready=False, attacker_count=1
        )
        self.assertFalse(ok_hi)
        self.assertEqual(thresh_hi, 418)

        # Safety guards: ADD (attacker_count=2), player HP < 50%, Fire Blast ready, or disabled -> never wait
        self.assertEqual(
            should_wait_for_projectile_before_wand(st_low, cfg, observed_bolt_dmg=250.0, attacker_count=2),
            (False, 0),
        )
        st_low_player = _base_state(level=35, health=450, max_health=1020, target_health=310, target_max_health=1403)
        self.assertEqual(
            should_wait_for_projectile_before_wand(st_low_player, cfg, observed_bolt_dmg=250.0),
            (False, 0),
        )
        self.assertEqual(
            should_wait_for_projectile_before_wand(st_low, cfg, observed_bolt_dmg=250.0, fire_blast_ready=True),
            (False, 0),
        )
        self.assertEqual(
            should_wait_for_projectile_before_wand(st_low, WandFinisherConfig(enabled=False, wand_key='Shift+1'), observed_bolt_dmg=250.0),
            (False, 0),
        )

    def _run_projectile_flight_fight(self, *, start_hp, bolt_dmg, flight_s, wand_dmg=75, crit_kill=False):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, parse_key_spec
        from wowclient.rotation import SkillCooldownTracker

        guid = 0xF130000000000099
        fb_key = parse_key_spec('3')
        wand_key = parse_key_spec('Shift+1')
        now = [10.0]
        cast_start = [None]
        cast_end = [None]
        bolts_in_flight = []
        target_hp = [start_hp]
        target_dead = [False]
        combat = [True]
        xp = [1000]
        casts_started_keys = []
        wand_taps = []
        ev_serial = [1]
        ev_ring = []

        def read_fn():
            t = now[0]
            casting = bool(cast_start[0] is not None and t < cast_end[0])
            still_flying = []
            for land_t in bolts_in_flight:
                if t >= land_t:
                    if not target_dead[0]:
                        if crit_kill or target_hp[0] <= bolt_dmg:
                            target_hp[0] = 0
                            target_dead[0] = True
                            combat[0] = False
                            xp[0] = 1220
                        else:
                            target_hp[0] -= bolt_dmg
                else:
                    still_flying.append(land_t)
            bolts_in_flight[:] = still_flying
            rem_ms = max(0, int(round((cast_end[0] - t) * 1000))) if casting else 0
            return dict(
                guid=1, target_guid=guid, health=1020, max_health=1020,
                power=2000, max_power=2500, level=35, xp=xp[0], xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                cast_remaining_ms=rem_ms, gcd_remaining_ms=0,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=0,
                target_exists=True, target_dead=target_dead[0],
                target_attackable=not target_dead[0],
                target_health=target_hp[0], target_max_health=1403,
                target_distance=24.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid if combat[0] else 0,
                game_ms=int(t * 1000), attacker_at=int(t * 1000) - 100,
                event_serial=ev_serial[0], event_kind=1 if ev_ring else 0,
                event_spell=116 if ev_ring else 0,
                events=tuple(ev_ring[-4:]), ui_errors=0,
                cast_started=len(casts_started_keys), cast_succeeded=0,
                cast_failed=0, last_error_reason=0, protocol=22,
            )

        def send_fn(key, down):
            if not down:
                return
            if key == fb_key:
                casts_started_keys.append(now[0])
                ev_serial[0] += 1
                ev_ring.append(dict(serial=ev_serial[0], kind=1, spell=116, reason=0))
                cast_start[0] = now[0]
                cast_end[0] = now[0] + 0.30
                bolts_in_flight.append(cast_end[0] + flight_s)
            elif key == wand_key:
                wand_taps.append(now[0])
                target_hp[0] = max(0, target_hp[0] - wand_dmg)
                if target_hp[0] <= 0:
                    target_dead[0] = True
                    combat[0] = False
                    xp[0] = 1220

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        fb_tr = SkillCooldownTracker(8.0)
        fb_tr.record_success(now[0])
        wf_cfg = WandFinisherConfig(
            enabled=True,
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            min_player_hp_pct=50.0,
            max_shots=2,
            shoot_wait_s=1.6,
            auto_repeat_shoot=True,
            projectile_wait_s=0.75,
        )
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frostbolt_key=fb_key,
            fire_blast_key=parse_key_spec('8'),
            icy_veins_key=None,
            ice_barrier_key=None,
        )
        res = engage_single_target(
            read_fn(),
            guid,
            read=read_fn,
            send=send_fn,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=bar,
            wand_finisher_config=wf_cfg,
            session_cooldowns={'fire_blast': fb_tr, 'ema_frostbolt_dmg': 250.0},
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=fake_lease,
        )
        return res, casts_started_keys, wand_taps

    def test_projectile_lands_at_50hp_triggers_wand_without_extra_frostbolt(self):
        # Mob at 300/1403 HP (21.4%); Frostbolt lands 0.4s after cast finish for 250 -> 50 HP (3.6%).
        # Bounded projectile wait catches landing -> immediately finishes with 0-mana Wand (NO extra Frostbolt!).
        res, casts, wand_taps = self._run_projectile_flight_fight(
            start_hp=300, bolt_dmg=250, flight_s=0.40, wand_dmg=75, crit_kill=False
        )
        self.assertEqual(res.outcome, 'target_dead_or_gone')
        self.assertEqual(res.skill_stats.get('frostbolt_started'), 1)
        self.assertEqual(len(casts), 1)
        self.assertEqual(res.skill_stats.get('wand_projectile_waits'), 1)
        self.assertEqual(res.skill_stats.get('wand_finisher_attempts'), 1)
        self.assertEqual(res.skill_stats.get('wand_finisher_shots'), 1)
        self.assertEqual(res.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(len(wand_taps), 1)

    def test_projectile_crit_kill_saves_both_frostbolt_and_wand(self):
        # Mob at 300/1403 HP; Frostbolt crits 0.35s after cast finish -> dies outright.
        # Zero extra Frostbolt cast AND zero wand shots wasted!
        res, casts, wand_taps = self._run_projectile_flight_fight(
            start_hp=300, bolt_dmg=250, flight_s=0.35, crit_kill=True
        )
        self.assertEqual(res.outcome, 'target_dead_or_gone')
        self.assertEqual(res.skill_stats.get('frostbolt_started'), 1)
        self.assertEqual(len(casts), 1)
        self.assertEqual(res.skill_stats.get('wand_projectile_waits'), 1)
        self.assertEqual(res.skill_stats.get('wand_projectile_kills_saved'), 1)
        self.assertEqual(res.skill_stats.get('wand_finisher_attempts', 0), 0)
        self.assertEqual(len(wand_taps), 0)

    def test_high_hp_mob_zero_projectile_wait_continuous_frostbolts(self):
        # Mob at 950/1403 HP (>> threshold 418): first 2 bolts must NOT pause for projectile wait;
        # only once HP drops into the execute-landing band (<= 418) does projectile wait engage.
        res, casts, wand_taps = self._run_projectile_flight_fight(
            start_hp=950, bolt_dmg=300, flight_s=0.40, wand_dmg=75, crit_kill=False
        )
        self.assertEqual(res.outcome, 'target_dead_or_gone')
        # Bolt 1 starts at 950 (no wait) -> Bolt 2 starts immediately with 0s pause!
        self.assertGreaterEqual(len(casts), 2)
        self.assertLess(casts[1] - casts[0], 0.55)

    def test_try_wand_finish_waits_for_residual_gcd_and_avoids_false_no_damage(self):
        # Regression for w_attempts=2 after Fire Blast early-lead exit (gcd_remaining_ms > 0):
        # tapping wand while GCD is active is ignored by WoW, previously causing wand_no_damage.
        cfg = _enabled_cfg(wand_key='Shift+1', max_shots=2, shoot_wait_s=1.6, auto_repeat_shoot=True)
        now = [0.0]
        taps = []
        hp = [95]

        def cur_gcd_ms():
            return max(0, int(round((0.12 - now[0]) * 1000)))

        def tap(k):
            taps.append((k, cur_gcd_ms()))
            if cur_gcd_ms() == 0:
                hp[0] = 0

        def read():
            dead = hp[0] <= 0
            return _base_state(
                target_health=hp[0],
                target_dead=dead,
                combat=not dead,
                xp=1220 if dead else 1000,
                gcd_remaining_ms=cur_gcd_ms(),
            )

        res = try_wand_finish(
            read(),
            cfg,
            tap_key_fn=tap,
            read_fn=read,
            sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['killed'])
        self.assertEqual(res['shots'], 1)
        self.assertEqual(len(taps), 1)
        self.assertEqual(taps[0][1], 0)  # GCD was 0 when wand key was tapped!

    def test_auto_repeat_shoot_completes_two_shots_with_single_tap_and_single_shot_dmg(self):
        # Regression for raw Shoot on Shift+1: tapping twice would toggle Auto-Shoot OFF!
        # With auto_repeat_shoot=True, tap once -> Shot 1 hits at 0.4s (110->50), Shot 2 fires
        # automatically at 2.0s and kills the mob -> 1 tap, 2 shots, killed=True, observed_shot_dmg=60.
        cfg = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            max_shots=2,
            shoot_wait_s=1.6,
            auto_repeat_shoot=True,
        )
        now = [0.0]
        taps = []

        def read():
            if len(taps) == 1:
                if now[0] >= 1.99:
                    return _base_state(target_health=0, target_dead=True, combat=False, xp=1250)
                if now[0] >= 0.39:
                    return _base_state(target_health=50, target_max_health=1403)
            return _base_state(target_health=110, target_max_health=1403)

        res = try_wand_finish(
            _base_state(target_health=110, target_max_health=1403),
            cfg,
            tap_key_fn=taps.append,
            read_fn=read,
            sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['killed'])
        self.assertEqual(res['shots'], 2)
        self.assertEqual(taps, ['Shift+1'])  # Only 1 tap — never toggles raw Shoot OFF!
        self.assertEqual(res['observed_shot_dmg'], 60)

    def test_wand_no_damage_exhausts_fight_budget_and_wand_dmg_preserves_frostbolt_ema(self):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, parse_key_spec
        from wowclient.rotation import SkillCooldownTracker

        guid = 0xF130000000000077
        fb_key = parse_key_spec('3')
        wand_key = parse_key_spec('Shift+1')

        # Sub-case A: wand_no_damage on Shot 1 -> exhausts wand budget so combat NEVER retries wand a 2nd time,
        # and falls back to Frostbolt cleanly (w_attempts == 1, NOT 2).
        now = [10.0]
        target_hp = [90]
        target_dead = [False]
        combat = [True]
        cast_end = [0.0]
        fb_casts = [0]
        ev_ring_a = []

        def read_a():
            casting = now[0] < cast_end[0]
            return dict(
                guid=1, target_guid=guid, health=1020, max_health=1020,
                power=2000, max_power=2500, level=35, xp=1220 if target_dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=0,
                target_exists=True, target_dead=target_dead[0],
                target_attackable=not target_dead[0],
                target_health=target_hp[0], target_max_health=1403,
                target_distance=25.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=fb_casts[0], cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=1 + fb_casts[0],
                events=tuple(ev_ring_a[-4:]), ui_errors=0,
            )

        def send_a(key, down):
            if not down:
                return
            if key == fb_key:
                fb_casts[0] += 1
                ev_ring_a.append(dict(serial=1 + fb_casts[0], kind=1, spell=116, reason=0))
                cast_end[0] = now[0] + 0.25
                target_hp[0] = 0
                target_dead[0] = True
                combat[0] = False
            # key == wand_key intentionally deals 0 damage to simulate wand_no_damage

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        # Notice Fire Blast is OFF CD here, but target_distance=25.0 (>20 yd) with fire_blast_in_range=None:
        # verifies _is_fire_blast_ready_for_wand parity with rotation.py!
        cooldowns_a = {'ema_frostbolt_dmg': 250.0}
        res_a = engage_single_target(
            dict(read_a(), fire_blast_in_range=None),
            guid,
            read=lambda: dict(read_a(), fire_blast_in_range=None),
            send=send_a,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(prefer_frostbolt=True, frostbolt_key=fb_key, fire_blast_key=parse_key_spec('8'), icy_veins_key=None, ice_barrier_key=None),
            wand_finisher_config=WandFinisherConfig(enabled=True, wand_key='Shift+1', target_hp_pct_max=12.0, max_shots=2, shoot_wait_s=1.0),
            session_cooldowns=cooldowns_a,
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=fake_lease,
        )
        self.assertEqual(res_a.skill_stats.get('wand_finisher_attempts'), 1)
        self.assertEqual(res_a.skill_stats.get('wand_finisher_shots'), 1)
        self.assertEqual(res_a.skill_stats.get('frostbolt_started'), 1)
        self.assertAlmostEqual(cooldowns_a['ema_frostbolt_dmg'], 250.0, places=2)

        # Sub-case B: Wand deals 65 damage (max_shots=1, survives at 55 HP) -> ema_frostbolt_dmg MUST stay 250.0
        # (never snapped down to 65.0 by top-of-loop damage tracking!).
        now_b = [10.0]
        hp_b = [120]
        dead_b = [False]
        combat_b = [True]
        cast_end_b = [0.0]
        fb_casts_b = [0]
        ev_ring_b = []

        def read_b():
            casting = now_b[0] < cast_end_b[0]
            return dict(
                guid=1, target_guid=guid, health=1020, max_health=1020,
                power=2000, max_power=2500, level=35, xp=1220 if dead_b[0] else 1000, xp_max=50000,
                combat=combat_b[0], dead=False, speed=0.0, casting=casting,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=0,
                target_exists=True, target_dead=dead_b[0],
                target_attackable=not dead_b[0],
                target_health=hp_b[0], target_max_health=1403,
                target_distance=25.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid if combat_b[0] else 0,
                game_ms=int(now_b[0] * 1000), attacker_at=int(now_b[0] * 1000) - 100,
                cast_started=fb_casts_b[0], cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=1 + fb_casts_b[0],
                events=tuple(ev_ring_b[-4:]), ui_errors=0,
            )

        def send_b(key, down):
            if not down:
                return
            if key == wand_key:
                hp_b[0] = max(1, hp_b[0] - 65)
            elif key == fb_key:
                fb_casts_b[0] += 1
                ev_ring_b.append(dict(serial=1 + fb_casts_b[0], kind=1, spell=116, reason=0))
                cast_end_b[0] = now_b[0] + 0.25
                hp_b[0] = 0
                dead_b[0] = True
                combat_b[0] = False

        fb_tr_b = SkillCooldownTracker(8.0)
        fb_tr_b.record_success(now_b[0])
        cooldowns_b = {'fire_blast': fb_tr_b, 'ema_frostbolt_dmg': 250.0}
        res_b = engage_single_target(
            read_b(),
            guid,
            read=read_b,
            send=send_b,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(prefer_frostbolt=True, frostbolt_key=fb_key, fire_blast_key=parse_key_spec('8'), icy_veins_key=None, ice_barrier_key=None),
            wand_finisher_config=WandFinisherConfig(enabled=True, wand_key='Shift+1', target_hp_pct_max=12.0, max_shots=1, shoot_wait_s=0.4),
            session_cooldowns=cooldowns_b,
            budget_s=15.0,
            clock=lambda: now_b[0],
            sleep=lambda dt: now_b.__setitem__(0, now_b[0] + dt),
            lease_type=fake_lease,
        )
        self.assertEqual(res_b.skill_stats.get('wand_finisher_attempts'), 1)
        self.assertAlmostEqual(cooldowns_b['ema_frostbolt_dmg'], 250.0, places=2)


class TestPreferWandOverFireBlastAndProjectileWait(unittest.TestCase):
    def test_profile_enables_prefer_wand_over_fire_blast_while_default_stays_backward_compat(self):
        import json
        from wowclient.constants import DEFAULT_ACTION_BAR_PROFILE_PATH

        self.assertFalse(WandFinisherConfig().prefer_wand_over_fire_blast_in_two_shot)
        raw = json.loads(DEFAULT_ACTION_BAR_PROFILE_PATH.read_text(encoding='utf-8'))
        cfg = WandFinisherConfig.from_dict(raw.get('wand_finisher'))
        self.assertTrue(cfg.enabled)
        self.assertTrue(cfg.fire_blast_on_cd)
        self.assertTrue(cfg.prefer_wand_over_fire_blast_in_two_shot)

    def test_two_shot_band_prefers_wand_over_ready_fire_blast_and_uses_observed_wand_dmg(self):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, parse_key_spec
        from wowclient.rotation import CombatContext, FireBlastCombatSkill, SkillSpec
        from wowclient.wand_finisher import should_defer_fire_blast_for_wand

        cfg = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            fire_blast_on_cd=True,
            prefer_wand_over_fire_blast_in_two_shot=True,
            max_shots=2,
            shoot_wait_s=0.4,
        )
        # Level 37 estimate = round(37*1.9)=70 -> 2-shot=140; observed_wand_dmg=85 -> 2-shot=170.
        st_obs = _base_state(level=37, target_health=160, target_max_health=1400, fire_blast_in_range=1)
        # Without observed_wand_dmg: 160 > 140 -> defers to Fire Blast
        ok_lvl, reason_lvl = should_use_wand_finisher(st_obs, cfg, fire_blast_ready=True, attacker_count=1)
        self.assertFalse(ok_lvl)
        self.assertEqual(reason_lvl, 'fire_blast_ready')
        # With observed_wand_dmg=85: 160 <= 170 -> prefers 0-mana Wand even when Fire Blast is ready!
        ok_obs, reason_obs = should_use_wand_finisher(
            st_obs, cfg, fire_blast_ready=True, attacker_count=1, observed_wand_dmg=85.0
        )
        self.assertTrue(ok_obs)
        self.assertEqual(reason_obs, 'wand_execute_ok')
        self.assertTrue(should_defer_fire_blast_for_wand(st_obs, cfg, attacker_count=1, observed_wand_dmg=85.0))

        # Direct FireBlastCombatSkill.trigger_mode defers inside 2-shot wand band
        fb_skill = FireBlastCombatSkill(
            SkillSpec(
                name='fire_blast', kind='instant_target', key=parse_key_spec('8'),
                spell_id=2136, cooldown_s=8.0, min_mana=46, max_range_yd=20.0,
                execute_hp_pct=0.30, execute_hp_abs=260, execute_min_casts=0,
            )
        )
        ctx = CombatContext(
            guid='0xMOB1', start_hp=1600, deadline=100.0,
            wand_finisher_config=cfg, wand_shots_used=0,
            observed_wand_dmg=85.0, wand_single_mob_eligible=True,
        )
        self.assertIsNone(fb_skill.trigger_mode(st_obs, ctx, 10.0))

        # End-to-end engage_single_target: mob at 130 HP (within 2-shot wand), Fire Blast READY & in 20yd range
        # -> MUST finish with Wand (0 mana), NEVER fire Fire Blast!
        guid = 0xF130000000000101
        wand_key = parse_key_spec('Shift+1')
        fb_key = parse_key_spec('8')
        bolt_key = parse_key_spec('3')
        now = [10.0]
        hp = [130]
        dead = [False]
        combat = [True]
        keys_pressed = []

        def read_e2e():
            return dict(
                guid=1, target_guid=guid, health=1020, max_health=1020,
                power=2000, max_power=2500, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1,
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400,
                target_distance=15.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=1, events=(), ui_errors=0,
            )

        def send_e2e(key, down):
            if not down:
                return
            keys_pressed.append(key)
            if key == wand_key:
                hp[0] = max(0, hp[0] - 75)
                if hp[0] <= 0:
                    dead[0] = True
                    combat[0] = False

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        res = engage_single_target(
            read_e2e(),
            guid,
            read=read_e2e,
            send=send_e2e,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=cfg,
            session_cooldowns={'observed_wand_dmg': 75.0, 'ema_frostbolt_dmg': 250.0},
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=fake_lease,
        )
        self.assertEqual(res.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(res.skill_stats.get('fire_blast_attempts'), 0)
        self.assertNotIn(fb_key, keys_pressed)
        self.assertIn(wand_key, keys_pressed)

    def test_above_two_shot_band_still_triggers_fire_blast_execute_and_shatter(self):
        from wowclient.constants import parse_key_spec
        from wowclient.rotation import CombatContext, FireBlastCombatSkill, SkillSpec
        from wowclient.wand_finisher import should_defer_fire_blast_for_wand

        cfg = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            fire_blast_on_cd=True,
            prefer_wand_over_fire_blast_in_two_shot=True,
            max_shots=2,
        )
        # Observed wand dmg = 70 -> 2-shot ceiling = 140 HP.
        # Mob at 230 HP (16.4% of 1400): > 140 HP (above 2-shot wand), <= Fire Blast execute (<= 35% close).
        st_mid = _base_state(level=37, target_health=230, target_max_health=1400, fire_blast_in_range=1)
        ok_w, reason_w = should_use_wand_finisher(
            st_mid, cfg, fire_blast_ready=True, attacker_count=1, observed_wand_dmg=70.0
        )
        self.assertFalse(ok_w)
        self.assertEqual(reason_w, 'fire_blast_ready')
        self.assertFalse(should_defer_fire_blast_for_wand(st_mid, cfg, attacker_count=1, observed_wand_dmg=70.0))

        fb_skill = FireBlastCombatSkill(
            SkillSpec(
                name='fire_blast', kind='instant_target', key=parse_key_spec('8'),
                spell_id=2136, cooldown_s=8.0, min_mana=46, max_range_yd=20.0,
                execute_hp_pct=0.30, execute_hp_abs=260, execute_min_casts=0,
            )
        )
        ctx = CombatContext(
            guid='0xMOB1', start_hp=1600, deadline=100.0,
            wand_finisher_config=cfg, wand_shots_used=0,
            observed_wand_dmg=70.0, wand_single_mob_eligible=True,
        )
        self.assertEqual(fb_skill.trigger_mode(st_mid, ctx, 10.0), 'execute')

        # Higher-HP frozen target (600 HP = 42.8%): still triggers shatter_combo!
        st_shatter = _base_state(
            level=37, target_health=600, target_max_health=1400,
            fire_blast_in_range=1, target_frozen=True,
        )
        ctx.casts.append(dict(spell='frostbolt', result='started'))
        self.assertEqual(fb_skill.trigger_mode(st_shatter, ctx, 10.0), 'shatter_combo')

    def test_projectile_landing_wait_triggers_with_ready_fire_blast_and_finishes_with_wand(self):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, parse_key_spec
        from wowclient.wand_finisher import should_wait_for_projectile_before_wand

        cfg = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            fire_blast_on_cd=True,
            prefer_wand_over_fire_blast_in_two_shot=True,
            max_shots=2,
            shoot_wait_s=0.4,
            projectile_wait_s=0.75,
        )
        # Target at 380 HP, Frostbolt EMA = 250, observed wand dmg = 70 (2-shot = 140) -> thresh = 390.
        # Even with Fire Blast READY, should_wait_for_projectile_before_wand MUST return (True, 390)!
        st_air = _base_state(level=37, target_health=380, target_max_health=1400, fire_blast_in_range=1)
        pw_ok, pw_thresh = should_wait_for_projectile_before_wand(
            st_air, cfg, observed_bolt_dmg=250.0, fire_blast_ready=True,
            attacker_count=1, shots_used=0, observed_wand_dmg=70.0,
        )
        self.assertTrue(pw_ok)
        self.assertEqual(pw_thresh, 390)

        # End-to-end: Frostbolt finishes casting at t=10.30 (in flight until t=10.65, <=0.75s wait);
        # Fire Blast is READY in 20yd range (mob starts at 380 HP -> >35%? 27% -> wait: if mob is at
        # 520 HP initially? No, test a Frostbolt cast at 380 HP while Fire Blast is on short CD or OOR
        # until after cast ends, OR target starts at 620 HP and drops to 380 mid-cast!).
        # Scenario: target starts at 620 HP (out of Fire Blast execute/weave range before cast #1),
        # Frostbolt #1 starts; mid-cast a previous bolt lands dropping target to 380 HP; at cast end
        # Fire Blast is READY in 20yd range, Frostbolt #1 is in flight for 0.35s, then lands for 250
        # dropping target to 130 HP -> combat waits <=0.75s (wand_projectile_waits>=1), NEVER queues
        # Frostbolt #2 or Fire Blast, and finishes with 0-mana Wand!
        guid = 0xF130000000000202
        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        wand_key = parse_key_spec('Shift+1')
        now = [10.0]
        hp = [620]
        dead = [False]
        combat = [True]
        cast_end = [0.0]
        bolt_land_at = [None]
        bolt_casts = [0]
        ev_ring = []
        keys_pressed = []

        def read_pw():
            if bolt_land_at[0] is not None and now[0] >= bolt_land_at[0]:
                hp[0] = max(1, hp[0] - 250)
                bolt_land_at[0] = None
            casting = now[0] < cast_end[0]
            rem_ms = max(0, int(round((cast_end[0] - now[0]) * 1000))) if casting else 0
            # Mid-cast prior bolt dropped target from 620 to 380 so at cast end HP is 380 (<= 390)!
            if casting and bolt_casts[0] == 1 and hp[0] == 620 and rem_ms <= 120:
                hp[0] = 380
            return dict(
                protocol=22,
                guid=1, target_guid=guid, health=1020, max_health=1020,
                power=2000, max_power=2500, level=37, xp=1280 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                cast_remaining_ms=rem_ms, gcd_remaining_ms=0,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=(1 if bolt_casts[0] >= 1 else 0),
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400,
                target_distance=(18.0 if bolt_casts[0] >= 1 else 26.0),
                facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=bolt_casts[0], cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=1 + bolt_casts[0],
                events=tuple(ev_ring[-4:]), ui_errors=0,
            )

        def send_pw(key, down):
            if not down:
                return
            keys_pressed.append(key)
            if key == bolt_key:
                bolt_casts[0] += 1
                ev_ring.append(dict(serial=1 + bolt_casts[0], kind=1, spell=116, reason=0))
                cast_end[0] = now[0] + 0.30
                # Projectile lands 0.35s AFTER cast finishes (within 0.75s projectile_wait_s)
                bolt_land_at[0] = cast_end[0] + 0.35
            elif key == wand_key:
                hp[0] = max(0, hp[0] - 75)
                if hp[0] <= 0:
                    dead[0] = True
                    combat[0] = False

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        res = engage_single_target(
            read_pw(),
            guid,
            read=read_pw,
            send=send_pw,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=cfg,
            session_cooldowns={'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 250.0},
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=fake_lease,
        )
        self.assertGreaterEqual(res.skill_stats.get('wand_projectile_waits', 0), 1)
        self.assertEqual(res.skill_stats.get('frostbolt_started'), 1)
        self.assertEqual(res.skill_stats.get('fire_blast_attempts'), 0)
        self.assertEqual(res.skill_stats.get('wand_finisher_kills'), 1)
        self.assertNotIn(fb_key, keys_pressed)


class TestWandFinishExtension(unittest.TestCase):
    def test_entry_threshold_remains_strictly_unchanged_with_finish_extension_shots(self):
        cfg_ext = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=5.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            max_shots=2,
            finish_extension_shots=2,
        )
        cfg_no_ext = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=5.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            max_shots=2,
            finish_extension_shots=0,
        )
        # Level 37 estimate = 70 -> 2-shot budget = 140 HP.
        # 145 HP (> 140 and > 5% of 1400 = 70) MUST still be rejected on entry regardless of finish_extension_shots!
        st_above = _base_state(level=37, target_health=145, target_max_health=1400)
        self.assertEqual(
            should_use_wand_finisher(st_above, cfg_ext, fire_blast_ready=False, attacker_count=1),
            should_use_wand_finisher(st_above, cfg_no_ext, fire_blast_ready=False, attacker_count=1),
        )
        ok, reason = should_use_wand_finisher(st_above, cfg_ext, fire_blast_ready=False, attacker_count=1)
        self.assertFalse(ok)
        self.assertEqual(reason, 'target_hp_pct_too_high')

    def test_extension_finishes_sliver_mob_on_shot_3_and_4(self):
        # Sub-case A: auto_repeat_shoot=True, max_shots=2, finish_extension_shots=2.
        # Shot 1 hits for 70 (140->70), Shot 2 misses/resists (70->70), Shot 3 auto-fires and kills!
        cfg_auto = _enabled_cfg(
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=1.6,
            auto_repeat_shoot=True,
        )
        now = [0.0]
        taps = []

        def read_auto():
            if len(taps) == 1:
                if now[0] >= 3.59:  # Shot 3 lands during extension window (3.2..4.8)
                    return _base_state(
                        level=37, target_health=0, target_dead=True, combat=False, xp=1250,
                        target_max_health=1400,
                    )
                if now[0] >= 0.39:  # Shot 1 hit (140->70), Shot 2 (1.6..3.2) misses -> stays 70
                    return _base_state(level=37, target_health=70, target_max_health=1400)
            return _base_state(level=37, target_health=140, target_max_health=1400)

        res_a = try_wand_finish(
            _base_state(level=37, target_health=140, target_max_health=1400),
            cfg_auto,
            tap_key_fn=taps.append,
            read_fn=read_auto,
            sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res_a['used'])
        self.assertTrue(res_a['killed'])
        self.assertEqual(res_a['shots'], 3)
        self.assertEqual(res_a['extension_shots'], 1)
        self.assertEqual(res_a['reason'], 'target_killed')
        self.assertEqual(res_a['observed_shot_dmg'], 70)
        self.assertEqual(taps, ['Shift+1'])  # Never toggles Auto-Shoot OFF!

        # Sub-case B: manual tap (auto_repeat_shoot=False), partial resist on Shot 2 leaves
        # 75 HP <= 1.35 * 60 = 81 -> fires Shot 3 (75->20) and Shot 4 (20->0 kill).
        cfg_manual = _enabled_cfg(
            wand_key='F8',
            target_hp_pct_max=12.0,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=1.0,
            auto_repeat_shoot=False,
        )
        now_b = [0.0]
        taps_b = []
        hp_seq = [165, 105, 75, 20, 0]

        def read_b():
            idx = min(len(taps_b), len(hp_seq) - 1)
            hp_val = hp_seq[idx]
            dead = hp_val <= 0
            return _base_state(
                level=37,
                target_health=hp_val,
                target_max_health=1500,
                target_dead=dead,
                combat=not dead,
                xp=1250 if dead else 1000,
            )

        res_b = try_wand_finish(
            _base_state(level=37, target_health=165, target_max_health=1500),
            cfg_manual,
            tap_key_fn=taps_b.append,
            read_fn=read_b,
            sleep_fn=lambda dt: now_b.__setitem__(0, now_b[0] + dt),
            clock_fn=lambda: now_b[0],
        )
        self.assertTrue(res_b['used'])
        self.assertTrue(res_b['killed'])
        self.assertEqual(res_b['shots'], 4)
        self.assertEqual(res_b['extension_shots'], 2)
        self.assertEqual(res_b['reason'], 'target_killed')
        self.assertEqual(res_b['observed_shot_dmg'], 60)
        self.assertEqual(len(taps_b), 4)

    def test_extension_does_not_trigger_when_remaining_hp_exceeds_one_shot_threshold(self):
        # Mob starts at 160/2000 (8% <= 12%), level=48 (estimate=91, 1.35x=123),
        # but actual observed wand damage is only 30/shot -> after 2 shots mob has 100 HP
        # (> 30 * 1.35 = 40.5). MUST exit cleanly at max_shots=2 without extending!
        cfg = _enabled_cfg(
            wand_key='F8',
            target_hp_pct_max=12.0,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=1.0,
        )
        taps = []
        now = [0.0]

        def read():
            hp = max(10, 160 - 30 * len(taps))
            return _base_state(level=48, target_health=hp, target_max_health=2000)

        res = try_wand_finish(
            _base_state(level=48, target_health=160, target_max_health=2000),
            cfg,
            tap_key_fn=taps.append,
            read_fn=read,
            sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['used'])
        self.assertFalse(res['killed'])
        self.assertEqual(res['shots'], 2)
        self.assertEqual(res['extension_shots'], 0)
        self.assertEqual(res['reason'], 'max_shots_reached')
        self.assertEqual(len(taps), 2)

    def test_extension_aborts_immediately_on_add_low_hp_and_two_consecutive_zero_dmg(self):
        cfg = _enabled_cfg(
            wand_key='F8',
            target_hp_pct_max=12.0,
            min_player_hp_pct=50.0,
            max_attackers=1,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=1.0,
        )

        # Sub-case A: ADD appears right as base shots finish (remaining HP 30 <= 60 * 1.35)
        taps_add = []
        now_add = [0.0]

        def read_add():
            n = len(taps_add)
            hp = 150 - 60 * n
            attackers = 2 if n >= 2 and now_add[0] >= 1.99 else 1
            return _base_state(target_health=hp, target_max_health=2000, attacker_count=attackers)

        res_add = try_wand_finish(
            _base_state(target_health=150, target_max_health=2000, attacker_count=1),
            cfg,
            tap_key_fn=taps_add.append,
            read_fn=read_add,
            sleep_fn=lambda dt: now_add.__setitem__(0, now_add[0] + dt),
            clock_fn=lambda: now_add[0],
        )
        self.assertFalse(res_add['killed'])
        self.assertEqual(res_add['shots'], 2)
        self.assertEqual(res_add['extension_shots'], 0)
        self.assertEqual(res_add['reason'], 'too_many_attackers')

        # Sub-case B: Player HP drops below min_player_hp_pct during extension Shot 3
        taps_hp = []
        now_hp = [0.0]

        def read_hp():
            n = len(taps_hp)
            hp = max(20, 140 - 60 * min(n, 2))
            p_hp = 800 if (n >= 3 and now_hp[0] >= 2.39) else 1600
            return _base_state(health=p_hp, max_health=2000, target_health=hp, target_max_health=2000)

        res_hp = try_wand_finish(
            _base_state(health=1600, max_health=2000, target_health=140, target_max_health=2000),
            cfg,
            tap_key_fn=taps_hp.append,
            read_fn=read_hp,
            sleep_fn=lambda dt: now_hp.__setitem__(0, now_hp[0] + dt),
            clock_fn=lambda: now_hp[0],
        )
        self.assertFalse(res_hp['killed'])
        self.assertEqual(res_hp['shots'], 3)
        self.assertEqual(res_hp['extension_shots'], 1)
        self.assertEqual(res_hp['reason'], 'player_hp_too_low')

        # Sub-case C: 2 consecutive 0-damage rounds (Shot 1 hits 120->60, Shot 2 misses, Shot 3 misses)
        # MUST abort before Shot 4 with 'wand_consecutive_no_damage' (and NEVER 'wand_no_damage')!
        taps_zero = []
        now_zero = [0.0]

        def read_zero():
            hp = 60 if len(taps_zero) >= 1 else 120
            return _base_state(target_health=hp, target_max_health=2000)

        res_zero = try_wand_finish(
            _base_state(target_health=120, target_max_health=2000),
            cfg,
            tap_key_fn=taps_zero.append,
            read_fn=read_zero,
            sleep_fn=lambda dt: now_zero.__setitem__(0, now_zero[0] + dt),
            clock_fn=lambda: now_zero[0],
        )
        self.assertTrue(res_zero['used'])
        self.assertFalse(res_zero['killed'])
        self.assertEqual(res_zero['shots'], 3)
        self.assertEqual(res_zero['extension_shots'], 1)
        self.assertEqual(res_zero['reason'], 'wand_consecutive_no_damage')
        self.assertEqual(len(taps_zero), 3)

    def test_extension_respects_hard_cap_max_shots_plus_finish_extension_shots(self):
        # max_shots=2 + finish_extension_shots=2 -> hard cap 4 shots.
        # Mob takes 40, 40, 30, 15 (130->90->50->20->5); each post-base HP <= 40 * 1.35 = 54.
        # MUST exit bounded at shots=4 with reason='max_shots_reached'.
        cfg = _enabled_cfg(
            wand_key='F8',
            target_hp_pct_max=12.0,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=1.0,
        )
        taps = []
        now = [0.0]
        hp_seq = [130, 90, 50, 20, 5]

        def read():
            idx = min(len(taps), len(hp_seq) - 1)
            return _base_state(target_health=hp_seq[idx], target_max_health=2000)

        res = try_wand_finish(
            _base_state(target_health=130, target_max_health=2000),
            cfg,
            tap_key_fn=taps.append,
            read_fn=read,
            sleep_fn=lambda dt: now.__setitem__(0, now[0] + dt),
            clock_fn=lambda: now[0],
        )
        self.assertTrue(res['used'])
        self.assertFalse(res['killed'])
        self.assertEqual(res['shots'], 4)
        self.assertEqual(res['extension_shots'], 2)
        self.assertEqual(res['reason'], 'max_shots_reached')
        self.assertEqual(len(taps), 4)

    def test_combat_hook_finishes_with_extension_without_frostbolt_and_falls_back_cleanly_when_stalled(self):
        import contextlib
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, parse_key_spec
        from wowclient.rotation import SkillCooldownTracker

        fb_key = parse_key_spec('3')
        wand_key = parse_key_spec('Shift+1')

        @contextlib.contextmanager
        def fake_lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        # Sub-case A: Mob starts at 140 HP, auto_repeat_shoot=True, max_shots=2, finish_extension_shots=2.
        # Shot 1 hits 70 (140->70), Shot 2 misses, Shot 3 kills -> 0 Frostbolts cast!
        guid_a = 0xF130000000000301
        now_a = [10.0]
        wand_started_at = [None]
        bolt_casts_a = [0]

        def read_a():
            t = now_a[0]
            hp = 140
            dead = False
            combat = True
            if wand_started_at[0] is not None:
                dt = t - wand_started_at[0]
                if dt >= 3.59:
                    hp = 0
                    dead = True
                    combat = False
                elif dt >= 0.39:
                    hp = 70
            return dict(
                protocol=22,
                guid=1, target_guid=guid_a, health=1020, max_health=1020,
                power=2000, max_power=2500, level=37, xp=1280 if dead else 1000, xp_max=50000,
                combat=combat, dead=False, speed=0.0, casting=False,
                cast_remaining_ms=0, gcd_remaining_ms=0,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=0,
                target_exists=True, target_dead=dead, target_attackable=not dead,
                target_health=hp, target_max_health=1400,
                target_distance=22.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid_a if combat else 0,
                game_ms=int(t * 1000), attacker_at=int(t * 1000) - 100,
                cast_started=bolt_casts_a[0], cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=1, events=(), ui_errors=0,
            )

        wand_taps_a = []

        def send_a(key, down):
            if not down:
                return
            if key == wand_key:
                wand_taps_a.append(now_a[0])
                if wand_started_at[0] is None:
                    wand_started_at[0] = now_a[0]
            elif key == fb_key:
                bolt_casts_a[0] += 1

        fb_tr_a = SkillCooldownTracker(8.0)
        fb_tr_a.record_success(now_a[0])
        wf_cfg = WandFinisherConfig(
            enabled=True,
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=1.6,
            auto_repeat_shoot=True,
        )
        res_a = engage_single_target(
            read_a(),
            guid_a,
            read=read_a,
            send=send_a,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=fb_key, fire_blast_key=parse_key_spec('8'),
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=wf_cfg,
            session_cooldowns={'fire_blast': fb_tr_a, 'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 250.0},
            budget_s=15.0,
            clock=lambda: now_a[0],
            sleep=lambda dt: now_a.__setitem__(0, now_a[0] + dt),
            lease_type=fake_lease,
        )
        self.assertEqual(res_a.outcome, 'target_dead_or_gone')
        self.assertEqual(res_a.skill_stats.get('frostbolt_started', 0), 0)
        self.assertEqual(res_a.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(res_a.skill_stats.get('wand_finisher_shots'), 3)
        self.assertEqual(res_a.skill_stats.get('wand_finisher_extension_shots'), 1)
        self.assertEqual(len(wand_taps_a), 1)

        # Sub-case B: Shot 1 hits 60 (120->60), Shot 2 misses, Shot 3 misses -> exits extension
        # on wand_consecutive_no_damage, falls back to Frostbolt cleanly, and does NOT set 600s
        # session-level wand_no_damage_until backoff!
        guid_b = 0xF130000000000302
        now_b = [20.0]
        hp_b = [120]
        dead_b = [False]
        combat_b = [True]
        cast_end_b = [0.0]
        bolt_casts_b = [0]
        wand_hits_b = [0]
        ev_ring_b = []

        def read_b():
            t = now_b[0]
            casting = t < cast_end_b[0]
            return dict(
                protocol=22,
                guid=1, target_guid=guid_b, health=1020, max_health=1020,
                power=2000, max_power=2500, level=37, xp=1280 if dead_b[0] else 1000, xp_max=50000,
                combat=combat_b[0], dead=False, speed=0.0, casting=casting,
                cast_remaining_ms=0, gcd_remaining_ms=0,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=0,
                target_exists=True, target_dead=dead_b[0], target_attackable=not dead_b[0],
                target_health=hp_b[0], target_max_health=1400,
                target_distance=22.0, facing=0.0, known_spells=(116, 2136),
                attacker_serial=1, attacker_guid=guid_b if combat_b[0] else 0,
                game_ms=int(t * 1000), attacker_at=int(t * 1000) - 100,
                cast_started=bolt_casts_b[0], cast_succeeded=0, cast_failed=0,
                last_error_reason=0, event_serial=1 + bolt_casts_b[0],
                events=tuple(ev_ring_b[-4:]), ui_errors=0,
            )

        def send_b(key, down):
            if not down:
                return
            if key == wand_key:
                wand_hits_b[0] += 1
                if wand_hits_b[0] == 1:
                    hp_b[0] = 60  # Only Shot 1 lands; Shots 2 & 3 deal 0 dmg
            elif key == fb_key:
                bolt_casts_b[0] += 1
                ev_ring_b.append(dict(serial=1 + bolt_casts_b[0], kind=1, spell=116, reason=0))
                cast_end_b[0] = now_b[0] + 0.25
                hp_b[0] = 0
                dead_b[0] = True
                combat_b[0] = False

        fb_tr_b = SkillCooldownTracker(8.0)
        fb_tr_b.record_success(now_b[0])
        cooldowns_b = {'fire_blast': fb_tr_b, 'ema_frostbolt_dmg': 250.0}
        res_b = engage_single_target(
            read_b(),
            guid_b,
            read=read_b,
            send=send_b,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=fb_key, fire_blast_key=parse_key_spec('8'),
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=WandFinisherConfig(
                enabled=True, wand_key='Shift+1', target_hp_pct_max=12.0,
                max_shots=2, finish_extension_shots=2, shoot_wait_s=0.4, auto_repeat_shoot=False,
            ),
            session_cooldowns=cooldowns_b,
            budget_s=15.0,
            clock=lambda: now_b[0],
            sleep=lambda dt: now_b.__setitem__(0, now_b[0] + dt),
            lease_type=fake_lease,
        )
        self.assertIn(res_b.outcome, ('target_dead_or_gone', 'out_of_combat'))
        self.assertTrue(dead_b[0])
        self.assertEqual(res_b.skill_stats.get('wand_finisher_attempts'), 1)
        self.assertEqual(res_b.skill_stats.get('wand_finisher_shots'), 3)
        self.assertEqual(res_b.skill_stats.get('wand_finisher_extension_shots'), 1)
        self.assertEqual(res_b.skill_stats.get('frostbolt_started'), 1)
        self.assertNotIn('wand_no_damage_until', cooldowns_b)


class TestFireBlastSchemeBAndPostCastContinuity(unittest.TestCase):
    """Scheme B Fire Blast + Wand + Frostbolt regression suite (all 6 scenarios)."""

    @staticmethod
    def _scheme_b_wand_cfg(**overrides):
        params = dict(
            enabled=True,
            wand_key='Shift+1',
            target_hp_pct_max=12.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            min_player_hp_pct=50.0,
            max_attackers=1,
            fire_blast_on_cd=True,
            prefer_wand_over_fire_blast_in_two_shot=True,
            max_shots=2,
            finish_extension_shots=2,
            shoot_wait_s=0.35,
            auto_repeat_shoot=False,
        )
        params.update(overrides)
        return WandFinisherConfig(**params)

    @staticmethod
    def _fake_lease():
        import contextlib

        @contextlib.contextmanager
        def _lease(fn, _dur):
            fn(True)
            try:
                yield
            finally:
                fn(False)

        return _lease

    def test_scheme_b_defaults_and_opt_in_weave_config_plumbing(self):
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_START,
            EVENT_CAST_SUCCEEDED,
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            load_live_action_bar_config,
            parse_key_spec,
        )
        from wowclient.rotation import CombatContext, SkillSpec, build_combat_rotation

        self.assertFalse(ActionBarConfig().fire_blast_weave_enabled)
        self.assertFalse(CombatKiteConfig().fire_blast_weave_enabled)
        self.assertFalse(load_live_action_bar_config().fire_blast_weave_enabled)
        self.assertFalse(SkillSpec(name='fire_blast', kind='instant_target').weave_enabled)

        kite_on = CombatKiteConfig.from_dict({'fire_blast_weave_enabled': True})
        self.assertTrue(kite_on.fire_blast_weave_enabled)
        self.assertTrue(kite_on.to_dict()['fire_blast_weave_enabled'])

        # Direct trigger_mode: Scheme B default suppresses weave; opt-in ActionBarConfig enables weave
        rot_default = build_combat_rotation(ActionBarConfig(prefer_frostbolt=True, fire_blast_key=parse_key_spec('8')))
        fb_default = rot_default.get('fire_blast')
        ctx = CombatContext(guid='0xMOB', start_hp=1500, deadline=100.0)
        ctx.casts = [dict(spell='frostbolt', result='started')] * 4
        st_mid = _base_state(
            level=37, health=1400, max_health=1500, target_health=980, target_max_health=1400,
            fire_blast_in_range=1, target_distance=15.0, target_frozen=False, fingers_of_frost=False,
        )
        self.assertIsNone(fb_default.trigger_mode(st_mid, ctx, 20.0))

        rot_optin = build_combat_rotation(
            ActionBarConfig(prefer_frostbolt=True, fire_blast_key=parse_key_spec('8'), fire_blast_weave_enabled=True)
        )
        self.assertEqual(rot_optin.get('fire_blast').trigger_mode(st_mid, ctx, 20.0), 'weave')

        # CombatKiteConfig(fire_blast_weave_enabled=True) propagates into engage_single_target
        guid = 0xF130000000000501
        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        now = [10.0]
        hp = [980]
        dead = [False]
        combat = [True]
        ev_serial = [1]
        events = []
        cast_end = [0.0]

        def read_s():
            casting = now[0] < cast_end[0] and not dead[0]
            return dict(
                guid=1, target_guid=guid, health=1400, max_health=1500,
                power=2000, max_power=2500, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1, target_frozen=False, fingers_of_frost=False,
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400, target_distance=15.0,
                facing=0.0, known_spells=(116, 2136), attacker_serial=1,
                attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                event_serial=ev_serial[0], events=events[-4:], ui_errors=0,
            )

        def send_s(k, down):
            if not down:
                return
            ev_serial[0] += 1
            if k == bolt_key:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, reason=0))
                cast_end[0] = now[0] + 0.15
                hp[0] = max(600, hp[0] - 100)
            elif k == fb_key:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, reason=0))
                hp[0] = 0
                dead[0] = True
                combat[0] = False

        res = engage_single_target(
            read_s(),
            guid,
            read=read_s,
            send=send_s,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                fire_blast_after_fireballs=1, fire_blast_weave_enabled=False,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            combat_config=CombatKiteConfig(fire_blast_weave_enabled=True),
            wand_finisher_config=WandFinisherConfig(enabled=False),
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=self._fake_lease(),
        )
        self.assertEqual(res.skill_stats.get('fire_blast_succeeded'), 1)
        fb_casts = [c for c in res.casts if c.get('spell') == 'fire_blast']
        self.assertEqual(fb_casts[0].get('mode'), 'weave')

    def test_scenario_1_mid_hp_unfrozen_in_20yd_skips_fire_blast_and_casts_frostbolt(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_START,
            SPELL_FROSTBOLT,
            parse_key_spec,
        )

        guid = 0xF130000000000511
        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        wand_key = parse_key_spec('Shift+1')
        now = [10.0]
        hp = [1100]  # 78.6% -> drops to 920 (65.7%) -> 740 (52.9%) -> 560 (40.0%) -> dead on bolt #4
        player_hp = [1400]
        dead = [False]
        combat = [True]
        ev_serial = [1]
        events = []
        cast_end = [0.0]
        keys_pressed = []

        def read_s():
            casting = now[0] < cast_end[0] and not dead[0]
            return dict(
                guid=1, target_guid=guid, health=player_hp[0], max_health=1500,
                power=2000, max_power=2500, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1, target_frozen=False, fingers_of_frost=False,
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400, target_distance=14.0,
                facing=0.0, known_spells=(116, 2136), attacker_serial=2,
                attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                event_serial=ev_serial[0], events=events[-4:], ui_errors=0,
            )

        def send_s(k, down):
            if not down:
                return
            keys_pressed.append(k)
            ev_serial[0] += 1
            if k == bolt_key:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, reason=0))
                cast_end[0] = now[0] + 0.15
                player_hp[0] = 1320  # Even after taking a melee hit inside 20yd, must NOT naked weave!
                if hp[0] > 600:
                    hp[0] -= 180
                else:
                    hp[0] = 0
                    dead[0] = True
                    combat[0] = False

        res = engage_single_target(
            read_s(),
            guid,
            read=read_s,
            send=send_s,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                fire_blast_after_fireballs=1, icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=self._scheme_b_wand_cfg(),
            session_cooldowns={'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 250.0},
            budget_s=20.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=self._fake_lease(),
        )
        self.assertTrue(dead[0])
        self.assertEqual(res.skill_stats.get('fire_blast_attempts'), 0)
        self.assertNotIn(fb_key, keys_pressed)
        self.assertNotIn(wand_key, keys_pressed)
        self.assertEqual(res.skill_stats.get('frostbolt_started'), 4)

    def test_scenario_2_mid_hp_frozen_triggers_shatter_combo_fire_blast(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_START,
            EVENT_CAST_SUCCEEDED,
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            parse_key_spec,
        )

        guid = 0xF130000000000512
        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        now = [10.0]
        hp = [980]  # 70% HP
        frozen = [False]
        dead = [False]
        combat = [True]
        ev_serial = [1]
        events = []
        cast_end = [0.0]
        keys_pressed = []

        def read_s():
            casting = now[0] < cast_end[0] and not dead[0]
            return dict(
                guid=1, target_guid=guid, health=1500, max_health=1500,
                power=2000, max_power=2500, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=casting,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1, target_frozen=frozen[0], fingers_of_frost=False,
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400, target_distance=16.0,
                facing=0.0, known_spells=(116, 2136), attacker_serial=1,
                attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                event_serial=ev_serial[0], events=events[-4:], ui_errors=0,
            )

        def send_s(k, down):
            if not down:
                return
            keys_pressed.append(k)
            ev_serial[0] += 1
            if k == bolt_key:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, reason=0))
                cast_end[0] = now[0] + 0.15
                if not frozen[0]:
                    frozen[0] = True  # Frostbite proc!
                    hp[0] = 880
                else:
                    hp[0] = 0
                    dead[0] = True
                    combat[0] = False
            elif k == fb_key:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, reason=0))
                hp[0] = 480  # Shatter crit!

        res = engage_single_target(
            read_s(),
            guid,
            read=read_s,
            send=send_s,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=self._scheme_b_wand_cfg(),
            session_cooldowns={'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 250.0},
            budget_s=20.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=self._fake_lease(),
        )
        self.assertTrue(dead[0])
        self.assertEqual(res.skill_stats.get('fire_blast_shatter_combos'), 1)
        self.assertEqual(res.skill_stats.get('fire_blast_succeeded'), 1)
        self.assertEqual(keys_pressed[:2], [bolt_key, fb_key])

    def test_scenario_3_and_4_two_shot_wand_vs_fire_blast_execute_priority(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_SUCCEEDED,
            SPELL_FIRE_BLAST,
            parse_key_spec,
        )

        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        wand_key = parse_key_spec('Shift+1')

        # Scenario 3: 130/1400 HP (<= 2-shot wand 140 HP), Fire Blast ready & in 20yd -> Wand only!
        guid3 = 0xF130000000000513
        now3 = [10.0]
        hp3 = [130]
        dead3 = [False]
        combat3 = [True]
        keys3 = []

        def read3():
            return dict(
                guid=1, target_guid=guid3, health=1500, max_health=1500,
                power=2000, max_power=2500, level=37, xp=1250 if dead3[0] else 1000, xp_max=50000,
                combat=combat3[0], dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1, target_frozen=False,
                target_exists=True, target_dead=dead3[0], target_attackable=not dead3[0],
                target_health=hp3[0], target_max_health=1400, target_distance=15.0,
                facing=0.0, known_spells=(116, 2136), attacker_serial=1,
                attacker_guid=guid3 if combat3[0] else 0,
                game_ms=int(now3[0] * 1000), attacker_at=int(now3[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                event_serial=1, events=(), ui_errors=0,
            )

        def send3(k, down):
            if not down:
                return
            keys3.append(k)
            if k == wand_key:
                hp3[0] = max(0, hp3[0] - 70)
                if hp3[0] <= 0:
                    dead3[0] = True
                    combat3[0] = False

        res3 = engage_single_target(
            read3(),
            guid3,
            read=read3,
            send=send3,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=self._scheme_b_wand_cfg(),
            session_cooldowns={'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 280.0},
            budget_s=15.0,
            clock=lambda: now3[0],
            sleep=lambda dt: now3.__setitem__(0, now3[0] + dt),
            lease_type=self._fake_lease(),
        )
        self.assertTrue(dead3[0])
        self.assertEqual(res3.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(res3.skill_stats.get('fire_blast_attempts'), 0)
        self.assertEqual(res3.skill_stats.get('frostbolt_started'), 0)
        self.assertNotIn(fb_key, keys3)

        # Scenario 4: 260/1400 HP (> 2-shot wand 140 HP, <= Fire Blast execute), in 20yd -> Fire Blast kills immediately!
        guid4 = 0xF130000000000514
        now4 = [10.0]
        hp4 = [260]
        dead4 = [False]
        combat4 = [True]
        ev4 = [1]
        events4 = []
        keys4 = []

        def read4():
            return dict(
                guid=1, target_guid=guid4, health=1500, max_health=1500,
                power=2000, max_power=2500, level=37, xp=1250 if dead4[0] else 1000, xp_max=50000,
                combat=combat4[0], dead=False, speed=0.0, casting=False,
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1, target_frozen=False,
                target_exists=True, target_dead=dead4[0], target_attackable=not dead4[0],
                target_health=hp4[0], target_max_health=1400, target_distance=15.0,
                facing=0.0, known_spells=(116, 2136), attacker_serial=1,
                attacker_guid=guid4 if combat4[0] else 0,
                game_ms=int(now4[0] * 1000), attacker_at=int(now4[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                event_serial=ev4[0], events=events4[-4:], ui_errors=0,
            )

        def send4(k, down):
            if not down:
                return
            keys4.append(k)
            ev4[0] += 1
            if k == fb_key:
                events4.append(dict(serial=ev4[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, reason=0))
                hp4[0] = 0
                dead4[0] = True
                combat4[0] = False

        res4 = engage_single_target(
            read4(),
            guid4,
            read=read4,
            send=send4,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=self._scheme_b_wand_cfg(),
            session_cooldowns={'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 280.0},
            budget_s=15.0,
            clock=lambda: now4[0],
            sleep=lambda dt: now4.__setitem__(0, now4[0] + dt),
            lease_type=self._fake_lease(),
        )
        self.assertTrue(dead4[0])
        self.assertIn(res4.outcome, ('out_of_combat', 'target_dead_or_gone'))
        self.assertEqual(res4.skill_stats.get('fire_blast_executes'), 1)
        self.assertEqual(res4.skill_stats.get('wand_finisher_shots', 0), 0)
        self.assertEqual(res4.skill_stats.get('frostbolt_started', 0), 0)
        self.assertEqual(keys4, [fb_key])

    def test_scenario_5_fire_blast_partial_resist_to_two_shot_band_waits_gcd_and_finishes_with_wand(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_SUCCEEDED,
            SPELL_FIRE_BLAST,
            parse_key_spec,
        )

        guid = 0xF130000000000515
        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        wand_key = parse_key_spec('Shift+1')
        now = [10.0]
        hp = [260]
        dead = [False]
        combat = [True]
        ev_serial = [1]
        events = []
        fb_gcd_end = [0.0]
        wand_tap_gcds = []
        wand_shots = [0]
        keys_pressed = []

        def _gcd_rem_ms():
            return max(0, int(round((fb_gcd_end[0] - now[0]) * 1000.0)))

        def read_s():
            return dict(
                guid=1, target_guid=guid, health=1500, max_health=1500,
                power=2000, max_power=2500, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                combat=combat[0], dead=False, speed=0.0, casting=False,
                gcd_remaining_ms=_gcd_rem_ms(),
                chat_open=False, game_menu=False, spell_range=1,
                fire_blast_in_range=1, target_frozen=False,
                target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                target_health=hp[0], target_max_health=1400, target_distance=15.0,
                facing=0.0, known_spells=(116, 2136), attacker_serial=1,
                attacker_guid=guid if combat[0] else 0,
                game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                event_serial=ev_serial[0], events=events[-4:], ui_errors=0,
            )

        def send_s(k, down):
            if not down:
                return
            keys_pressed.append(k)
            ev_serial[0] += 1
            if k == fb_key:
                events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, reason=0))
                fb_gcd_end[0] = now[0] + 1.50
                # Partial resist: deals only 140 dmg -> mob survives at 120 HP (<= 2-shot wand 130 HP)!
                hp[0] = 120
            elif k == wand_key:
                wand_tap_gcds.append(_gcd_rem_ms())
                wand_shots[0] += 1
                # Low wand rolls trigger bounded finish_extension_shots: 120 -> 70 -> 25 -> 0 (3 shots!)
                dmg_seq = (50, 45, 35)
                dmg = dmg_seq[min(wand_shots[0] - 1, len(dmg_seq) - 1)]
                hp[0] = max(0, hp[0] - dmg)
                if hp[0] <= 0:
                    dead[0] = True
                    combat[0] = False

        cooldowns = {'observed_wand_dmg': 65.0, 'ema_frostbolt_dmg': 280.0}
        res = engage_single_target(
            read_s(),
            guid,
            read=read_s,
            send=send_s,
            running=lambda: True,
            multiple=lambda s, g: False,
            action_bar=ActionBarConfig(
                prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                icy_veins_key=None, ice_barrier_key=None,
            ),
            wand_finisher_config=self._scheme_b_wand_cfg(),
            session_cooldowns=cooldowns,
            budget_s=15.0,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=self._fake_lease(),
        )
        self.assertTrue(dead[0])
        self.assertEqual(res.skill_stats.get('fire_blast_executes'), 1)
        self.assertEqual(res.skill_stats.get('wand_finisher_kills'), 1)
        self.assertEqual(res.skill_stats.get('wand_finisher_shots'), 3)
        self.assertEqual(res.skill_stats.get('wand_finisher_extension_shots'), 1)
        self.assertEqual(res.skill_stats.get('frostbolt_started'), 0)
        self.assertNotIn(bolt_key, keys_pressed)
        # Residual Fire Blast GCD must be fully drained before Wand Shot 1 is tapped!
        self.assertEqual(wand_tap_gcds[0], 0)
        # Partial-resist Fire Blast & Wand hits must NEVER corrupt ema_frostbolt_dmg!
        self.assertAlmostEqual(cooldowns['ema_frostbolt_dmg'], 280.0, places=1)

    def test_scenario_6_fire_blast_full_resist_or_mob_heal_skips_wand_and_resumes_frostbolt(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import (
            ActionBarConfig,
            EVENT_CAST_START,
            EVENT_CAST_SUCCEEDED,
            SPELL_FIRE_BLAST,
            SPELL_FROSTBOLT,
            parse_key_spec,
        )

        bolt_key = parse_key_spec('3')
        fb_key = parse_key_spec('8')
        wand_key = parse_key_spec('Shift+1')

        # Subcase A: Full resist (260 -> 260 HP, > 2-shot wand 140 HP & > 12%) -> skip Wand, resume Frostbolt!
        # Subcase B: Target heals during Fire Blast GCD (260 -> 650 HP) -> skip Wand, resume Frostbolt!
        for case_name, post_fb_hp in (('full_resist', 260), ('mob_healed', 650)):
            with self.subTest(case=case_name):
                guid = 0xF130000000000516
                now = [10.0]
                hp = [260]
                dead = [False]
                combat = [True]
                ev_serial = [1]
                events = []
                cast_end = [0.0]
                keys_pressed = []

                def read_s():
                    casting = now[0] < cast_end[0] and not dead[0]
                    return dict(
                        guid=1, target_guid=guid, health=1500, max_health=1500,
                        power=2000, max_power=2500, level=37, xp=1250 if dead[0] else 1000, xp_max=50000,
                        combat=combat[0], dead=False, speed=0.0, casting=casting,
                        chat_open=False, game_menu=False, spell_range=1,
                        fire_blast_in_range=1, target_frozen=False,
                        target_exists=True, target_dead=dead[0], target_attackable=not dead[0],
                        target_health=hp[0], target_max_health=1400, target_distance=15.0,
                        facing=0.0, known_spells=(116, 2136), attacker_serial=1,
                        attacker_guid=guid if combat[0] else 0,
                        game_ms=int(now[0] * 1000), attacker_at=int(now[0] * 1000) - 100,
                        cast_started=0, cast_succeeded=0, cast_failed=0, last_error_reason=0,
                        event_serial=ev_serial[0], events=events[-4:], ui_errors=0,
                    )

                def send_s(k, down):
                    if not down:
                        return
                    keys_pressed.append(k)
                    ev_serial[0] += 1
                    if k == fb_key:
                        events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_SUCCEEDED, spell=SPELL_FIRE_BLAST, reason=0))
                        hp[0] = post_fb_hp
                    elif k == bolt_key:
                        events.append(dict(serial=ev_serial[0], kind=EVENT_CAST_START, spell=SPELL_FROSTBOLT, reason=0))
                        cast_end[0] = now[0] + 0.15
                        hp[0] = max(0, hp[0] - 340)
                        if hp[0] <= 0:
                            dead[0] = True
                            combat[0] = False

                res = engage_single_target(
                    read_s(),
                    guid,
                    read=read_s,
                    send=send_s,
                    running=lambda: True,
                    multiple=lambda s, g: False,
                    action_bar=ActionBarConfig(
                        prefer_frostbolt=True, frostbolt_key=bolt_key, fire_blast_key=fb_key,
                        icy_veins_key=None, ice_barrier_key=None,
                    ),
                    wand_finisher_config=self._scheme_b_wand_cfg(),
                    session_cooldowns={'observed_wand_dmg': 70.0, 'ema_frostbolt_dmg': 280.0},
                    budget_s=15.0,
                    clock=lambda: now[0],
                    sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                    lease_type=self._fake_lease(),
                )
                self.assertTrue(dead[0])
                self.assertEqual(res.skill_stats.get('fire_blast_attempts'), 1)
                self.assertEqual(res.skill_stats.get('fire_blast_executes'), 1)
                self.assertEqual(res.skill_stats.get('wand_finisher_shots', 0), 0)
                self.assertNotIn(wand_key, keys_pressed)
                self.assertGreaterEqual(res.skill_stats.get('frostbolt_started', 0), 1)
                self.assertEqual(keys_pressed[0], fb_key)
                self.assertEqual(keys_pressed[1], bolt_key)

        # Subcase C: Target heals above wand range DURING residual GCD wait inside try_wand_finish!
        now_c = [10.0]
        taps_c = []
        reads_c = [0]

        def read_c():
            reads_c[0] += 1
            # GCD clears on read #1 while mob heals from 100 HP -> 550 HP!
            return _base_state(
                level=37, health=1500, max_health=1500,
                target_health=550, target_max_health=1400, gcd_remaining_ms=0,
            )

        res_c = try_wand_finish(
            _base_state(
                level=37, health=1500, max_health=1500,
                target_health=100, target_max_health=1400, gcd_remaining_ms=40,
            ),
            self._scheme_b_wand_cfg(),
            tap_key_fn=lambda k: taps_c.append(k),
            read_fn=read_c,
            sleep_fn=lambda dt: now_c.__setitem__(0, now_c[0] + dt),
            clock_fn=lambda: now_c[0],
            fire_blast_ready=False,
            attacker_count=1,
            observed_wand_dmg=70.0,
        )
        self.assertFalse(res_c['used'])
        self.assertEqual(res_c['shots'], 0)
        self.assertEqual(res_c['reason'], 'target_hp_pct_too_high')
        self.assertEqual(taps_c, [])


if __name__ == '__main__':
    unittest.main()
