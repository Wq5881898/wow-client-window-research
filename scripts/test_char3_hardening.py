"""Targeted regression tests for Char#3 hardening (P0-1, P0-3, P1-5, P1-7)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class TestP01Nav3DBypassSeed(unittest.TestCase):
    def test_bypass_cache_none_still_loads_versioned_seed_readonly(self):
        from wowclient.nav3d import DEFAULT_BYPASS_SEED, Detour3DNavigator

        self.assertTrue(DEFAULT_BYPASS_SEED.is_file(), f'missing {DEFAULT_BYPASS_SEED}')
        seed_raw = DEFAULT_BYPASS_SEED.read_bytes()
        seed_data = json.loads(seed_raw.decode('utf-8'))
        self.assertGreaterEqual(len(seed_data), 120)

        nav = Detour3DNavigator(bypass_cache_path=None, exclusions=[])
        self.assertEqual(len(nav._learned), len(seed_data))

        # Read-only guarantee: _save_cache() with bypass_cache_path=None writes nothing.
        nav._learned['__synthetic_dirty_key__'] = [[0.0, 0.0, 0.0]]
        nav._save_cache()
        self.assertEqual(DEFAULT_BYPASS_SEED.read_bytes(), seed_raw)

    def test_explicit_seed_none_isolates_learned_cache(self):
        from wowclient.nav3d import Detour3DNavigator

        nav = Detour3DNavigator(
            bypass_cache_path=None,
            seed_bypass_path=None,
            exclusions=[],
        )
        self.assertEqual(nav._learned, {})

    def test_custom_cache_overlays_versioned_seed(self):
        from wowclient.nav3d import DEFAULT_BYPASS_SEED, Detour3DNavigator

        seed_data = json.loads(DEFAULT_BYPASS_SEED.read_text(encoding='utf-8'))
        sample_key = next(iter(seed_data.keys()))
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / 'learned_bypasses.json'
            cache_path.write_text(
                json.dumps({sample_key: [[1.0, 2.0, 3.0]], 'custom_key': [[4.0, 5.0, 6.0]]}),
                encoding='utf-8',
            )
            nav = Detour3DNavigator(bypass_cache_path=cache_path, exclusions=[])
            self.assertEqual(nav._learned[sample_key], [[1.0, 2.0, 3.0]])
            self.assertEqual(nav._learned['custom_key'], [[4.0, 5.0, 6.0]])
            self.assertGreaterEqual(len(nav._learned), len(seed_data) + 1)


class TestP03ParityGateAndMidSessionHardening(unittest.TestCase):
    def _make_session_fixture(self, init_overrides=None):
        from wowclient.field_session import load_field_profile

        prof = load_field_profile('wetlands-greenbelt')
        wp0 = prof['points'][0]
        frame = {
            'pos_x': wp0[0],
            'pos_y': wp0[1],
            'facing': 0.0,
            'speed': 0.0,
            'zone_hash': prof['zone_hash'],
            'map_id': 0,
            'dead': False,
            'combat': False,
            'level': 24,
            'health': 548,
            'max_health': 548,
            'power': 1000,
            'max_power': 1000,
            'mana': 1000,
            'max_mana': 1000,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'extra_buff_telemetry': True,
            'has_unspent_talents': False,
            'spell_bits': 0x00FF,
            'known_spells': (116, 133, 168, 1459, 12472),
            'chat_open': False,
            'game_menu': False,
        }
        if init_overrides:
            frame.update(init_overrides)
        rt = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(frame),
            read=lambda **_kw: dict(frame),
            phase=lambda *_a, **_kw: None,
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='char3_hardening_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.estimate_ground_z.return_value = 10.0
        return prof, frame, rt, nav

    def test_field_session_fail_fast_on_p0_live_parity_errors_when_ooc_alive(self):
        from wowclient.field_session import field_exit_code, run_field_session
        from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller

        prof, frame, rt, nav = self._make_session_fixture({
            'enemy_nameplates_on': False,
            'has_unspent_talents': True,
            'known_spells': (116, 133, 168, 1459),  # Lv24 missing Icy Veins
        })
        patrol_called = [0]

        def fake_patrol(_rt, _cfg, **_kw):
            patrol_called[0] += 1
            return {'result': 'completed', 'final': dict(frame)}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                     'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0},
                 }):
                rep = run_field_session(
                    rt, prof, budget_s=120.0, max_laps=1, after='guard',
                    navigator=nav, expected_max_health=548, baseline_store_path=None,
                )
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertEqual(rep['task_result'], 'live_char_parity_failed')
        self.assertEqual(patrol_called[0], 0)
        self.assertFalse(rep['live_char_parity']['ok'])
        self.assertEqual(field_exit_code(rep), 1)
        codes = {e['code'] for e in rep['live_char_parity']['errors']}
        self.assertIn('enemy_nameplates_off', codes)
        self.assertIn('unspent_talents', codes)
        self.assertIn('missing_icy_veins', codes)

    def test_field_session_nonblocking_warnings_do_not_fail_fast(self):
        from wowclient.field_session import run_field_session
        from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller

        # ok=True (nameplates ON, no unspent talents, Frost Armor + Icy Veins known),
        # but missing Arcane Intellect (warning) + slot mismatch (warning).
        prof, frame, rt, nav = self._make_session_fixture({
            'known_spells': (116, 133, 168, 12472),
            'action_slot_probe_slot': 2,
            'action_slot_probe_kind': 0,
            'action_slot_probe_id': 0,
        })
        patrol_called = [0]

        def fake_patrol(_rt, _cfg, **_kw):
            patrol_called[0] += 1
            return {'result': 'max_laps_complete', 'final': dict(frame)}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                     'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0},
                 }):
                rep = run_field_session(
                    rt, prof, budget_s=120.0, max_laps=1, after='guard',
                    navigator=nav, expected_max_health=548, baseline_store_path=None,
                )
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertTrue(rep['live_char_parity']['ok'], rep['live_char_parity'])
        self.assertGreaterEqual(len(rep['live_char_parity']['warnings']), 1)
        self.assertEqual(patrol_called[0], 1)
        self.assertEqual(rep['task_result'], 'max_laps_complete')

    def test_field_session_never_blocks_emergency_combat_dead_or_recovery_only(self):
        from wowclient.field_session import run_field_session
        from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            # (A) In combat / under attack: must run HR-005 guard, never live_char_parity_failed.
            prof, frame_c, rt_c, nav_c = self._make_session_fixture({
                'combat': True,
                'enemy_nameplates_on': False,
                'has_unspent_talents': True,
            })
            with mock.patch('wowclient.field_session.run_patrol', return_value={'result': 'max_laps_complete', 'final': dict(frame_c, combat=False)}), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                     'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0},
                 }):
                rep_c = run_field_session(
                    rt_c, prof, budget_s=120.0, max_laps=1, after='guard',
                    navigator=nav_c, expected_max_health=548, baseline_store_path=None,
                )
            self.assertNotEqual(rep_c['task_result'], 'live_char_parity_failed')
            self.assertIsNotNone(rep_c.get('initial_combat_guard'))

            # (B) Dead character (even with recovery_only=False): must never fail-fast on parity gate.
            prof, frame_d, rt_d, nav_d = self._make_session_fixture({
                'dead': True,
                'enemy_nameplates_on': False,
            })
            with mock.patch('wowclient.field_session.release_spirit_servo', return_value={'result': 'release_failed'}), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                     'result': 'guard_completed', 'final': {'combat': False, 'dead': True, 'speed': 0},
                 }):
                rep_d = run_field_session(
                    rt_d, prof, budget_s=120.0, max_laps=1, after='guard',
                    navigator=nav_d, recovery_only=False, expected_max_health=548, baseline_store_path=None,
                )
            self.assertNotEqual(rep_d['task_result'], 'live_char_parity_failed')

            # (C) recovery_only=True while alive OOC with P0 errors: must NOT block emergency rescue.
            prof, frame_r, rt_r, nav_r = self._make_session_fixture({
                'dead': False,
                'enemy_nameplates_on': False,
                'has_unspent_talents': True,
            })
            with mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0},
            }):
                rep_r = run_field_session(
                    rt_r, prof, budget_s=120.0, max_laps=1, after='guard',
                    navigator=nav_r, recovery_only=True, expected_max_health=548, baseline_store_path=None,
                )
            self.assertNotEqual(rep_r['task_result'], 'live_char_parity_failed')
            self.assertEqual(rep_r['task_result'], 'recovery_completed')
        finally:
            set_active_turn_controller(prev_ctrl)

    def test_patrol_level_up_ooc_reconciles_action_bar_hot_activating_icy_veins(self):
        from wowclient.constants import ActionBarConfig, HASH_ZONE_WESTFALL, SPELL_ICY_VEINS
        from wowclient.patrol import PatrolConfig, run_patrol

        t = [0.0]
        read_idx = [0]
        wp0 = (0.40, 0.50)
        wp1 = (0.41, 0.50)

        def make_frame(lvl, known):
            return {
                'player_guid': 1,
                'attacker_guid': 0,
                'attacker_serial': 0,
                'attacker_at': 0,
                'pos_x': wp0[0],
                'pos_y': wp0[1],
                'facing': 0.0,
                'speed': 0.0,
                'map_id': 0,
                'zone_hash': HASH_ZONE_WESTFALL,
                'subzone_hash': 0,
                'dead': False,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
                'casting': False,
                'level': lvl,
                'xp': 100,
                'xp_max': 1000,
                'health': 500,
                'max_health': 500,
                'power': 800,
                'max_power': 800,
                'frost_armor': True,
                'arcane_intellect': True,
                'known_spells': tuple(known),
                'spell_bits': 0x00FF,
                'sequence': read_idx[0] + 1,
                'game_ms': int(t[0] * 1000),
                'has_target': False,
                'target_guid': 0,
            }

        def read_fn(**_kw):
            read_idx[0] += 1
            # Start at Lv19 without Icy Veins; after startup, ding Lv20 with Icy Veins (12472) known.
            if read_idx[0] <= 2:
                return make_frame(19, (116, 133, 168, 1459))
            return make_frame(20, (116, 133, 168, 1459, SPELL_ICY_VEINS))

        class _MockIO:
            def capture(self, *_a, **_kw):
                return None

        rt = SimpleNamespace(
            running=True,
            clock=lambda: t[0],
            sleep=lambda dt: t.__setitem__(0, t[0] + float(dt)),
            wait_ready=read_fn,
            read=read_fn,
            send_key=lambda *_a, **_kw: None,
            report={},
            persist=lambda **_kw: None,
            io=_MockIO(),
            telemetry=SimpleNamespace(capture=lambda *_a, **_kw: None),
            phase=lambda *_a, **_kw: None,
        )

        bar = ActionBarConfig(icy_veins_key=None)
        cfg = PatrolConfig(
            waypoints=(wp0,),
            bounds_box=(0.30, 0.50, 0.40, 0.60),
            zone_hash=HASH_ZONE_WESTFALL,
            allowed_subzones=None,
            time_budget_s=2.0,
            max_laps=1,
            slow_push_clear=True,
            action_bar=bar,
            armor_refresh_s=0.0,
            ai_refresh_s=0.0,
            auto_spend_talents=False,
            use_consumables=False,
            enable_nameplate_scan=False,
            tab_interval_s=999.0,
        )

        def fake_rest(_rt, **_kw):
            t[0] += 10.0  # finish patrol after OOC safe point
            return read_fn()

        with mock.patch('wowclient.patrol.ensure_mage_ready', side_effect=lambda *_a, **_kw: {'ready': True, 'after': read_fn()}), \
             mock.patch('wowclient.patrol.rest_until_ready', side_effect=fake_rest):
            summary = run_patrol(rt, cfg)

        self.assertIsNotNone(cfg.action_bar.icy_veins_key)
        reconciles = summary.get('level_up_ability_reconciles') or []
        self.assertTrue(reconciles, summary)
        self.assertEqual(reconciles[0]['level'], 20)
        self.assertIn('icy_veins_key', reconciles[0]['activated'])

    def test_field_session_persists_level_up_bar_reconcile_across_patrol_segments(self):
        from wowclient.constants import SPELL_ICY_VEINS
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller

        prof = dict(load_field_profile('westfall-15-19'))
        prof['action_bar_overrides'] = dict(prof.get('action_bar_overrides') or {}, icy_veins_key='none')
        wp0 = prof['points'][0]
        lv19_frame = {
            'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
            'level': 19, 'health': 420, 'max_health': 420, 'power': 700, 'max_power': 700,
            'nameplate_cvar_telemetry': True, 'enemy_nameplates_on': True,
            'extra_buff_telemetry': True, 'has_unspent_talents': False,
            'spell_bits': 0x00FF, 'known_spells': (116, 133, 168, 1459),
            'chat_open': False, 'game_menu': False,
        }
        lv20_frame = dict(lv19_frame, level=20, known_spells=(116, 133, 168, 1459, SPELL_ICY_VEINS))
        cur_frame = [lv19_frame]

        rt = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(cur_frame[0]),
            read=lambda **_kw: dict(cur_frame[0]),
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='fs_levelup_bar_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.estimate_ground_z.return_value = 10.0

        seen_icy_veins_keys = []

        def fake_patrol(_rt, cfg, **_kw):
            seen_icy_veins_keys.append(cfg.action_bar.icy_veins_key)
            if len(seen_icy_veins_keys) == 1:
                cur_frame[0] = lv20_frame
                return {'result': 'retreat_reattach_required', 'final': dict(lv20_frame)}
            return {'result': 'max_laps_complete', 'final': dict(lv20_frame)}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                     'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0},
                 }):
                rep = run_field_session(
                    rt, prof, budget_s=120.0, max_laps=1, after='guard',
                    navigator=nav, expected_max_health=420, baseline_store_path=None,
                )
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertEqual(len(seen_icy_veins_keys), 2)
        self.assertIsNone(seen_icy_veins_keys[0])
        self.assertIsNotNone(seen_icy_veins_keys[1])
        self.assertIn('icy_veins_key', rep['live_ability_reconcile']['activated'])

    def _run_mock_wand_fight(self, *, level, wand_deals_dmg, clock_box, cooldowns):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_1, VK_2, parse_key_spec
        from wowclient.wand_finisher import WandFinisherConfig

        guid = 0xF130000000001234
        wand_key_vk = parse_key_spec('0')
        bar = ActionBarConfig(
            fireball_key=VK_1,
            frostbolt_key=VK_1,
            fire_blast_key=VK_2,
            prefer_frostbolt=True,
            icy_veins_key=None,
            ice_barrier_key=None,
            blink_key=None,
            cone_of_cold_key=None,
            mana_gem_enabled=False,
        )
        wand_cfg = WandFinisherConfig(
            enabled=True,
            wand_key='0',
            target_hp_pct_max=20.0,
            auto_two_shot_threshold=True,
            two_shot_hp_pct_cap=20.0,
            min_player_hp_pct=50.0,
            fire_blast_on_cd=False,
            prefer_wand_over_fire_blast_in_two_shot=True,
            max_shots=2,
            shoot_wait_s=1.0,
            projectile_wait_s=0.0,
        )

        target_hp = [25]
        target_dead = [False]
        keys_sent = []
        seq = [1]
        casts_started = [0]
        ev_ring = []

        def cur_state():
            seq[0] += 1
            return {
                'guid': 1,
                'sequence': seq[0],
                'game_ms': int(clock_box[0] * 1000),
                'pos_x': 0.5,
                'pos_y': 0.5,
                'facing': 0.0,
                'speed': 0.0,
                'dead': False,
                'combat': not target_dead[0],
                'chat_open': False,
                'game_menu': False,
                'casting': False,
                'level': level,
                'health': 500,
                'max_health': 500,
                'power': 800,
                'max_power': 800,
                'xp': 1200 if target_dead[0] else 1000,
                'xp_max': 5000,
                'has_target': not target_dead[0],
                'target_exists': True,
                'target_guid': 0 if target_dead[0] else guid,
                'target_dead': target_dead[0],
                'target_attackable': not target_dead[0],
                'target_hostile': True,
                'target_health': 0 if target_dead[0] else target_hp[0],
                'target_max_health': 500,
                'target_distance': 20.0,
                'spell_range': 1,
                'fire_blast_in_range': 1,
                'known_spells': (116, 133, 2136, 168),
                'spell_bits': 0x00FF,
                'attacker_serial': 1,
                'attacker_guid': guid if not target_dead[0] else 0,
                'attacker_at': int(clock_box[0] * 1000) - 100,
                'cast_started': casts_started[0],
                'cast_succeeded': 0,
                'cast_failed': 0,
                'last_error_reason': 0,
                'event_serial': 1 + casts_started[0],
                'events': tuple(ev_ring[-4:]),
                'ui_errors': 0,
                'gcd_remaining_ms': 0,
            }

        def send_fn(vk, down):
            if down:
                keys_sent.append(vk)
                if vk == wand_key_vk:
                    if wand_deals_dmg:
                        target_hp[0] = 0
                        target_dead[0] = True
                elif vk in (VK_1, VK_2):
                    casts_started[0] += 1
                    ev_ring.append(dict(serial=1 + casts_started[0], kind=1, spell=116, reason=0))
                    target_hp[0] = 0
                    target_dead[0] = True

        def sleep_fn(dt):
            clock_box[0] += float(dt)

        class _NoopLease:
            def __init__(self, fn, _dur):
                self._fn = fn

            def __enter__(self):
                self._fn(True)
                return self

            def __exit__(self, *_a):
                self._fn(False)
                return False

        res = engage_single_target(
            cur_state(),
            guid,
            read=cur_state,
            send=send_fn,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            action_bar=bar,
            wand_finisher_config=wand_cfg,
            session_cooldowns=cooldowns,
            clock=lambda: clock_box[0],
            sleep=sleep_fn,
            lease_type=_NoopLease,
            budget_s=5.0,
        )
        return res, keys_sent, wand_key_vk

    def test_combat_wand_skipped_automatically_below_level_5(self):
        for low_lvl in (1, 3, 4):
            clock_box = [100.0]
            cooldowns = {}
            res, keys_sent, wand_vk = self._run_mock_wand_fight(
                level=low_lvl,
                wand_deals_dmg=True,
                clock_box=clock_box,
                cooldowns=cooldowns,
            )
            self.assertNotIn(wand_vk, keys_sent, f'Lv{low_lvl} must never attempt wand')
            self.assertEqual(res.skill_stats.get('wand_finisher_attempts', 0), 0)

    def test_combat_wand_no_damage_triggers_session_backoff_and_recovers_after_cooldown(self):
        clock_box = [1000.0]
        cooldowns = {}

        # Fight 1: Lv15 with unbound/0-damage wand -> triggers wand_no_damage and sets 600s session backoff
        res1, keys1, wand_vk = self._run_mock_wand_fight(
            level=15,
            wand_deals_dmg=False,
            clock_box=clock_box,
            cooldowns=cooldowns,
        )
        self.assertEqual(res1.skill_stats.get('wand_finisher_attempts', 0), 1)
        self.assertIn('wand_no_damage_until', cooldowns)
        self.assertGreaterEqual(cooldowns['wand_no_damage_until'], 1599.0)
        self.assertEqual(cooldowns.get('wand_no_damage_count'), 1)

        # Fight 2 (10s later, still within 600s backoff): wand must be skipped with 0 taps
        clock_box[0] += 10.0
        res2, keys2, _ = self._run_mock_wand_fight(
            level=15,
            wand_deals_dmg=False,
            clock_box=clock_box,
            cooldowns=cooldowns,
        )
        self.assertEqual(res2.skill_stats.get('wand_finisher_attempts', 0), 0)
        self.assertNotIn(wand_vk, keys2)

        # Fight 3 (after 600s backoff expires and wand now deals damage): wand retries and clears backoff
        clock_box[0] = float(cooldowns['wand_no_damage_until']) + 1.0
        res3, keys3, _ = self._run_mock_wand_fight(
            level=15,
            wand_deals_dmg=True,
            clock_box=clock_box,
            cooldowns=cooldowns,
        )
        self.assertEqual(res3.skill_stats.get('wand_finisher_attempts', 0), 1)
        self.assertIn(wand_vk, keys3)
        self.assertNotIn('wand_no_damage_until', cooldowns)


class TestP15GenericLeadInAndDirtyDataCleanup(unittest.TestCase):
    def test_plan_outdoor_walk_lead_in_noop_when_within_12yd(self):
        from wowclient.cli import _plan_outdoor_walk_lead_in
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, world_to_zone_norm

        p0 = world_to_zone_norm(-3200.0, -3500.0, HASH_ZONE_DUSTWALLOW)
        p1 = world_to_zone_norm(-3250.0, -3500.0, HASH_ZONE_DUSTWALLOW)
        near_pos = world_to_zone_norm(-3205.0, -3500.0, HASH_ZONE_DUSTWALLOW)
        nav = mock.Mock()
        nav.available.return_value = True

        pts, trim_override, info = _plan_outdoor_walk_lead_in(
            {'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': near_pos[0], 'pos_y': near_pos[1]},
            (p0, p1),
            nav3d=nav,
            zone_hash=HASH_ZONE_DUSTWALLOW,
        )
        self.assertEqual(pts, (p0, p1))
        self.assertIsNone(trim_override)
        self.assertIsNone(info)
        nav.plan_path_norm.assert_not_called()

    def test_plan_outdoor_walk_lead_in_over_12yd_for_dustwallow_and_tanaris(self):
        from wowclient.cli import _plan_outdoor_walk_lead_in
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS, world_to_zone_norm

        for zh, start_w, route_w in (
            (HASH_ZONE_DUSTWALLOW, (-3150.0, -3450.0), [(-3200.0, -3500.0), (-3250.0, -3520.0), (-3300.0, -3540.0)]),
            (HASH_ZONE_TANARIS, (-7100.0, -3700.0), [(-7150.0, -3750.0), (-7200.0, -3800.0), (-7250.0, -3850.0)]),
        ):
            start_n = world_to_zone_norm(*start_w, zh)
            route_n = tuple(world_to_zone_norm(*pt, zh) for pt in route_w)
            mid_n = world_to_zone_norm((start_w[0] + route_w[0][0]) / 2.0, (start_w[1] + route_w[0][1]) / 2.0, zh)

            nav = mock.Mock()
            nav.available.return_value = True
            nav.plan_path_norm.return_value = {
                'ok': True,
                'max_slope_deg': 18.5,
                'waypoints_norm': (start_n, mid_n, route_n[0]),
            }

            pts, trim_override, info = _plan_outdoor_walk_lead_in(
                {'zone_hash': zh, 'pos_x': start_n[0], 'pos_y': start_n[1]},
                route_n,
                nav3d=nav,
                zone_hash=zh,
            )
            self.assertFalse(trim_override)
            self.assertIsNotNone(info)
            self.assertTrue(info['used'])
            self.assertEqual(info['zone_hash'], zh)
            self.assertGreater(info['off_route_yd'], 12.0)
            self.assertEqual(pts[0], mid_n)
            self.assertEqual(pts[1], route_n[0])
            self.assertEqual(pts[2:], route_n[1:])

    def test_cmd_walk_applies_generic_lead_in_and_writes_report_walk_not_boat(self):
        from wowclient.cli import _load_canonical_walk_route, build_parser, cmd_walk
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, world_to_zone_norm, zone_norm_to_world

        route_pts = _load_canonical_walk_route('dustwallow-36-38-to-39-41-ooze')
        wp0_w = zone_norm_to_world(*route_pts[0], HASH_ZONE_DUSTWALLOW)
        # Position 40 yd off-route from WP0
        off_n = world_to_zone_norm(wp0_w[0] + 40.0, wp0_w[1], HASH_ZONE_DUSTWALLOW)
        lead_mid = world_to_zone_norm(wp0_w[0] + 20.0, wp0_w[1], HASH_ZONE_DUSTWALLOW)
        init_st = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'pos_x': off_n[0],
            'pos_y': off_n[1],
            'dead': False,
            'combat': False,
        }

        class _FakeRuntime:
            def __init__(self):
                self.report = {}
                self.io = SimpleNamespace(capture=lambda *_a, **_kw: None)
                self.telemetry = SimpleNamespace(capture=lambda *_a, **_kw: None)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def wait_ready(self, **_kw):
                return dict(init_st)

            def clock(self):
                return 0.0

        fake_rt = _FakeRuntime()
        fake_nav = mock.Mock()
        fake_nav.available.return_value = True
        fake_nav.plan_path_norm.return_value = {
            'ok': True,
            'max_slope_deg': 14.0,
            'waypoints_norm': (off_n, lead_mid, route_pts[0]),
        }

        walk_calls = []

        def fake_walk_route_guarded(_rt, pts, **kw):
            walk_calls.append((pts, kw))
            return {'result': 'completed', 'final': dict(init_st)}

        parser = build_parser()
        args = parser.parse_args(['walk', '--route', 'dustwallow-36-38-to-39-41-ooze'])
        emitted = []

        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk_route_guarded), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_walk(args)

        self.assertEqual(rc, 0)
        self.assertEqual(len(walk_calls), 1)
        passed_pts, passed_kw = walk_calls[0]
        self.assertEqual(passed_pts[0], lead_mid)
        self.assertFalse(passed_kw['trim_start'])
        self.assertIn('walk', fake_rt.report)
        self.assertNotIn('boat', fake_rt.report)
        self.assertEqual(fake_rt.report['walk']['safe_finish'], {'result': 'guard_completed'})
        self.assertTrue(fake_rt.report['walk']['lead_in_3d']['used'])

    def test_indoor_routes_stormwind_zone_hash_is_25509(self):
        from wowclient.constants import HASH_ZONE_STORMWIND
        from wowclient.narrow_route import load_indoor_routes

        raw_path = SCRIPTS_DIR / 'wowclient' / 'routes' / 'indoor_routes_v1.json'
        doc = json.loads(raw_path.read_text(encoding='utf-8'))
        for key in ('stormwind_mage_tower', 'stormwind_gryphon_tower'):
            self.assertEqual(doc['routes'][key]['zone_hash'], HASH_ZONE_STORMWIND)
            self.assertEqual(doc['routes'][key]['zone_hash'], 25509)

        loaded = load_indoor_routes(force_reload=True)
        self.assertEqual(loaded['stormwind_mage_tower'].zone_hash, 25509)
        self.assertEqual(loaded['stormwind_gryphon_tower'].zone_hash, 25509)

    def test_nav3d_exclusions_wmo_bridge_static_regression_gate(self):
        from wowclient.nav3d import path_exclusion_hits

        ex_path = SCRIPTS_DIR / 'wowclient' / 'routes' / 'nav3d_exclusions.json'
        ex_list = json.loads(ex_path.read_text(encoding='utf-8'))['exclusions']
        by_id = {e['id']: e for e in ex_list}

        # Genuine swamp low-bridge traps MUST be preserved.
        for trap_id in ('dustwallow_north_point_low_bridge', 'dustwallow_east_meadow_wooden_bridge'):
            self.assertIn(trap_id, by_id, f'must preserve swamp trap {trap_id}')

        # Audited misclassified paved-highway bridges MUST NOT reappear.
        for removed_id in ('vmap_tree_213053', 'vmap_tree_231900', 'vmap_tree_231901', 'vmap_tree_241655'):
            self.assertNotIn(removed_id, by_id, f'paved-highway bridge {removed_id} must not be excluded')

        # Only explicitly whitelisted genuine swamp/off-road .wmo bridges may appear.
        allowed_wmo_ids = {
            'vmap_tree_222215',  # inside dustwallow_north_point_low_bridge trap
            'vmap_tree_213054',  # inside dustwallow_east_meadow_wooden_bridge trap
            'vmap_tree_213055',  # inside dustwallow_east_meadow_wooden_bridge trap
            'vmap_tree_213056',  # off-highway swamp footbridge
            'vmap_tree_212446',  # off-highway Swampbridge01.wmo
            'vmap_tree_212447',  # off-highway Swampbridge01.wmo
            'vmap_tree_213057',  # off-highway Swampbridge01.wmo
            'vmap_tree_213058',  # off-highway Swampbridge01.wmo
        }
        wmo_entries = [e for e in ex_list if str(e.get('model', '')).lower().endswith('.wmo')]
        unexpected = [e for e in wmo_entries if e['id'] not in allowed_wmo_ids]
        self.assertEqual(unexpected, [], f'unexpected .wmo bridge exclusions: {unexpected}')
        for e in wmo_entries:
            self.assertNotIn('elwynnlionbridge', str(e.get('model', '')).lower())

        # Paved Theramore -> dustwallow-36-38 highway must have 0 exclusion hits.
        r36 = json.loads(
            (SCRIPTS_DIR / 'wowclient' / 'routes' / 'theramore_to_dustwallow_36_38_v1.json')
            .read_text(encoding='utf-8')
        )
        hits = path_exclusion_hits(r36['waypoints_world'], 1, ex_list)
        self.assertEqual(hits, [], f'theramore_to_dustwallow_36_38 hit exclusions: {hits}')


class TestP17AddonLuaSyncCheck(unittest.TestCase):
    def test_check_addon_lua_sync_skipped_when_client_dir_missing(self):
        from wowclient.field_session import check_addon_lua_sync

        with tempfile.TemporaryDirectory() as td:
            missing_dir = Path(td) / 'does_not_exist'
            res = check_addon_lua_sync(client_addon_dir=missing_dir)
        self.assertEqual(res['status'], 'skipped')
        self.assertTrue(res['ok'])
        self.assertIsNone(res['warning_code'])
        self.assertEqual(res['warnings'], [])

    def test_check_addon_lua_sync_ok_when_sha256_matches(self):
        from wowclient.field_session import ADDON_SYNC_LUA_FILES, DEFAULT_REPO_ADDON_DIR, check_addon_lua_sync

        with tempfile.TemporaryDirectory() as td:
            client_dir = Path(td)
            for fname in ADDON_SYNC_LUA_FILES:
                (client_dir / fname).write_bytes((DEFAULT_REPO_ADDON_DIR / fname).read_bytes())
            res = check_addon_lua_sync(client_addon_dir=client_dir)
        self.assertEqual(res['status'], 'ok')
        self.assertTrue(res['ok'])
        self.assertIsNone(res['warning_code'])
        self.assertEqual(res['warnings'], [])
        for fname in ADDON_SYNC_LUA_FILES:
            self.assertTrue(res['files'][fname]['matched'])

    def test_check_addon_lua_sync_warns_addon_lua_out_of_sync(self):
        from wowclient.field_session import ADDON_SYNC_LUA_FILES, DEFAULT_REPO_ADDON_DIR, check_addon_lua_sync

        with tempfile.TemporaryDirectory() as td:
            client_dir = Path(td)
            for fname in ADDON_SYNC_LUA_FILES:
                (client_dir / fname).write_bytes((DEFAULT_REPO_ADDON_DIR / fname).read_bytes())
            (client_dir / 'WowProbeLive.lua').write_text('-- stale addon copy\n', encoding='utf-8')
            res = check_addon_lua_sync(client_addon_dir=client_dir)
        self.assertEqual(res['status'], 'warning')
        self.assertFalse(res['ok'])
        self.assertEqual(res['warning_code'], 'addon_lua_out_of_sync')
        self.assertEqual(len(res['warnings']), 1)
        self.assertEqual(res['warnings'][0]['code'], 'addon_lua_out_of_sync')
        self.assertEqual(res['warnings'][0]['file'], 'WowProbeLive.lua')
        self.assertFalse(res['files']['WowProbeLive.lua']['matched'])
        self.assertTrue(res['files']['WowProbeTown.lua']['matched'])

    def test_field_session_records_addon_sync_warning_without_blocking(self):
        from wowclient.field_session import load_field_profile, run_field_session
        from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller

        prof = load_field_profile('wetlands-greenbelt')
        wp0 = prof['points'][0]
        frame = {
            'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
            'level': 24, 'health': 548, 'max_health': 548, 'power': 1000, 'max_power': 1000,
            'nameplate_cvar_telemetry': True, 'enemy_nameplates_on': True,
            'extra_buff_telemetry': True, 'has_unspent_talents': False,
            'spell_bits': 0x00FF, 'known_spells': (116, 133, 168, 1459, 12472),
            'chat_open': False, 'game_menu': False,
        }
        rt = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(frame),
            read=lambda **_kw: dict(frame),
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='addon_sync_nonblocking_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.estimate_ground_z.return_value = 10.0
        patrol_called = [0]

        def fake_patrol(_rt, _cfg, **_kw):
            patrol_called[0] += 1
            return {'result': 'max_laps_complete', 'final': dict(frame)}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with tempfile.TemporaryDirectory() as td:
                client_dir = Path(td)
                (client_dir / 'WowProbeLive.lua').write_text('-- outdated\n', encoding='utf-8')
                (client_dir / 'WowProbeTown.lua').write_text('-- outdated\n', encoding='utf-8')
                with mock.patch.dict(os.environ, {'WOWCLIENT_ADDON_DIR': str(client_dir)}), \
                     mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                     mock.patch('wowclient.field_session.ensure_safe_finish', return_value={
                         'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0},
                     }):
                    rep = run_field_session(
                        rt, prof, budget_s=120.0, max_laps=1, after='guard',
                        navigator=nav, expected_max_health=548, baseline_store_path=None,
                    )
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertEqual(patrol_called[0], 1)
        self.assertEqual(rep['task_result'], 'max_laps_complete')
        self.assertEqual(rep['addon_sync_check']['warning_code'], 'addon_lua_out_of_sync')
        self.assertEqual(len(rep['addon_sync_check']['warnings']), 2)


if __name__ == '__main__':
    unittest.main()
