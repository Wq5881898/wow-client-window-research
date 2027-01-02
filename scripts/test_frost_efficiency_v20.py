"""Unit tests for Frost Mage efficiency optimizations, CastTimer, Talent Profiles, ROI & Protocol v20."""
import sys
from pathlib import Path
import unittest

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


class _Clock:
    def __init__(self, t=100.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def sleep(self, dt):
        self.t += max(0.0, float(dt))


class _FakeLease:
    def __init__(self, send, duration):
        self.send = send
        self.duration = duration
        self._ticks = 0

        class _Ev:
            def __init__(self, outer):
                self.outer = outer

            def wait(self, dt=0.0):
                self.outer._ticks += 1
                return self.outer._ticks > 2

        self.expired = _Ev(self)

    def __enter__(self):
        self.send(True)
        return self

    def __exit__(self, *_a):
        self.send(False)


def _state(**kw):
    base = dict(
        protocol=20,
        sequence=1,
        game_ms=10000,
        health=2000,
        max_health=2000,
        power=3000,
        combat=True,
        dead=False,
        target_health=1800,
        target_max_health=1800,
        spell_range=1,
        spell_learned=1,
        casting=False,
        speed=0.0,
        target_guid='0xF13000112A000001',
        player_guid='0x0000000000000008',
        target_exists=True,
        target_attackable=True,
        target_dead=False,
        pos_x=0.50,
        pos_y=0.50,
        facing=0.0,
        event_serial=1,
        cast_started=0,
        cast_succeeded=0,
        cast_failed=0,
        ui_errors=0,
        event_kind=0,
        event_spell=0,
        event_at=0,
        event_reason=0,
        last_error_reason=0,
        events=[],
        frost_armor=True,
        arcane_intellect=True,
        icy_veins=False,
        consumables_telemetry=True,
        has_water=True,
        has_food=True,
        drinking=False,
        eating=False,
        chat_open=False,
        game_menu=False,
        target_distance=0.0,
        known_spells=[116, 120, 122, 133, 168, 759, 1459, 1953, 2136, 11426, 11958, 12051, 12472],
        target_class=1,
        target_level=44,
        level=44,
        xp=50000,
        xp_max=91600,
        attacker_guid='0x0000000000000000',
        attacker_at=0,
        attacker_serial=0,
        extra_buff_telemetry=True,
        ice_barrier=False,
        target_frozen=False,
        fingers_of_frost=False,
        brain_freeze=False,
        mana_shield=False,
        has_unspent_talents=False,
        has_mana_gem=True,
        cast_remaining_ms=0,
        gcd_remaining_ms=0,
        fire_blast_in_range=2,
        frostbolt_cast_ms=2500,
    )
    base.update(kw)
    return base


class TestCastTimerAndAimd(unittest.TestCase):
    def test_profile_load_and_haste_calculation(self):
        from wowclient.cast_timer import CastTimer, load_spell_timing_profile

        prof = load_spell_timing_profile('mage_frost_lv40')
        self.assertEqual(prof.char_class, 'MAGE')
        self.assertEqual(prof.pre_decision_window_ms, 180)
        ct = CastTimer(prof)
        # Uses live v20 frostbolt_cast_ms when present
        self.assertEqual(ct.expected_cast_ms('frostbolt', {'frostbolt_cast_ms': 2080}), 2080.0)
        # Falls back to base - talent / haste when v20 absent
        self.assertEqual(ct.expected_cast_ms('frostbolt', {}), 2500.0)
        self.assertAlmostEqual(ct.expected_cast_ms('frostbolt', {'icy_veins': True}), 2500.0 / 1.2, places=1)
        # Extensible multi-class profile
        wl = load_spell_timing_profile('warlock_affliction_lv40')
        self.assertEqual(wl.get_spell('shadow_bolt').effective_base_ms, 2500)

    def test_aimd_additive_increase_and_in_progress_multiplicative_decrease(self):
        from wowclient.cast_timer import CastTimer

        clk = _Clock(10.0)
        ct = CastTimer('mage_frost_lv40', clock=clk)
        self.assertEqual(ct.lead_ms, 25.0)
        self.assertEqual(ct.profile.aimd.max_lead_ms, 220.0)
        self.assertEqual(ct.profile.aimd.inc_ms, 5.0)
        self.assertEqual(ct.profile.aimd.dec_factor, 0.80)
        # Record cast finish at game_ms=10000, next cast starts at 10120 (120ms gap > 35ms target)
        ct.record_cast_finish({'game_ms': 10000, 'events': [{'kind': 2, 'spell': 116, 'at': 10000}]}, 116)
        ct.start_cast('frostbolt', {'events': [{'kind': 1, 'spell': 116, 'at': 10120}]}, now=clk())
        self.assertEqual(ct.lead_ms, 30.0)
        self.assertEqual(ct.stats()['avg_cast_gap_ms'], 120.0)

        # Collision with REASON_IN_PROGRESS -> multiplicative decrease (*0.80) + 25ms RETRY_FAST
        retry_s = ct.on_in_progress_collision()
        self.assertAlmostEqual(retry_s, 0.025, places=4)
        self.assertAlmostEqual(ct.lead_ms, 30.0 * 0.80, places=2)
        # Verify AIMD can climb past 80ms up to 220ms cap, and calibrates exact server gap
        # from kind=2 in the event ring even after early_lead_release (casting=True)!
        for i in range(50):
            base = 20000 + i * 3000
            ct.record_cast_finish({'casting': True, 'game_ms': base - 100, 'events': []}, 116)
            ct.start_cast(
                'frostbolt',
                {'events': [
                    {'kind': 2, 'spell': 116, 'at': base},
                    {'kind': 1, 'spell': 116, 'at': base + 90},
                ]},
                now=clk(),
            )
        self.assertEqual(ct.lead_ms, 220.0)
        self.assertEqual(ct.cast_gaps_ms[-1], 90)
        # Clamp floor at 5ms
        for _ in range(30):
            ct.on_in_progress_collision()
        self.assertEqual(ct.lead_ms, 5.0)

    def test_pushback_detection_and_v20_reanchor_and_pre_decision(self):
        from wowclient.cast_timer import CastTimer

        clk = _Clock(50.0)
        ct = CastTimer('mage_frost_lv40', clock=clk)
        ct.start_cast('frostbolt', {'casting': True, 'cast_remaining_ms': 2500, 'frostbolt_cast_ms': 2500}, now=50.0)
        # 1.0s later, normal remaining would be 1500ms, but melee pushback pushes it to 2000ms (+500ms)!
        rem = ct.update_from_frame({'casting': True, 'cast_remaining_ms': 2000}, now=51.0)
        self.assertEqual(rem, 2000.0)
        self.assertGreaterEqual(ct.pushback_ms_this_cast, 450.0)
        self.assertEqual(ct.pushback_events, 1)
        # At T_rem = 150ms -> inside 180ms pre-decision window
        self.assertTrue(ct.in_pre_decision_window(150.0))
        self.assertFalse(ct.in_pre_decision_window(250.0))


class TestDynamicOverkillAndCombatOptimizations(unittest.TestCase):
    def test_dynamic_ema_overkill_replaces_115_cap_and_rejects_crits(self):
        from wowclient.rotation import CombatContext

        ctx = CombatContext(guid='0x1', start_hp=2000, deadline=999.0)
        # First hit is a normal Lv44 Frostbolt (330 dmg) -> 0.85 conservative kill factor
        ctx.record_damage_sample(330)
        self.assertEqual(ctx.dynamic_overkill_limit(), int(round(330 * 0.85)))
        self.assertEqual(ctx.dynamic_overkill_limit(), 280)
        # Second hit is a Shatter crit (660 dmg > 1.40 * 330) -> ignored so EMA stays ~330!
        ctx.record_damage_sample(660)
        self.assertAlmostEqual(ctx.ema_frostbolt_dmg, 330.0, places=1)
        # If first sample ever WAS a crit (660), subsequent normal hit (330 < 0.72 * 660) snaps EMA down!
        ctx2 = CombatContext(guid='0x2', start_hp=2000, deadline=999.0)
        ctx2.record_damage_sample(660)
        ctx2.record_damage_sample(330)
        self.assertAlmostEqual(ctx2.ema_frostbolt_dmg, 330.0, places=1)

    def test_cone_of_cold_disabled_by_default_and_waits_gcd_when_enabled(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_3, VK_OEM_PLUS, load_live_action_bar_config

        live_bar = load_live_action_bar_config()
        self.assertFalse(live_bar.cone_of_cold_single_target_enabled)
        self.assertFalse(live_bar.fire_blast_weave_enabled)
        self.assertTrue(live_bar.fire_blast_weave_require_close)

        # Opt-in CoC must wait ~1.55s GCD before returning to loop (preventing error_3!)
        clk = _Clock(100.0)
        guid = '0xF13000112A000001'
        sent = []
        bar = ActionBarConfig(
            prefer_frostbolt=True,
            frostbolt_key=VK_3,
            cone_of_cold_key=VK_OEM_PLUS,
            cone_of_cold_min_mana=200,
            cone_of_cold_single_target_enabled=True,
            fire_blast_key=None,
            icy_veins_key=None,
            ice_barrier_key=None,
            mana_gem_key=None,
        )
        start = _state(sequence=1, health=2000, attacker_serial=0, ice_barrier=True)

        def fake_read():
            # Target dies once clock advances past 101.6s (after 1.55s GCD wait)
            if clk() >= 101.5:
                return _state(sequence=10, combat=False, target_dead=True, target_health=0, health=1850, attacker_serial=1, attacker_guid=guid, ice_barrier=True)
            return _state(sequence=2, combat=True, target_health=1500, health=1850, attacker_serial=1, attacker_guid=guid, ice_barrier=True)

        res = engage_single_target(
            start, guid, read=fake_read, send=lambda k, d: sent.append((k, d, round(clk(), 2))),
            running=lambda: True, multiple=lambda _s, _g: False, action_bar=bar,
            clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res.skill_stats.get('cone_of_cold_attempts'), 1)
        # Elapsed time must cover >= 1.5s GCD wait (no immediate Frostbolt collision!)
        self.assertGreaterEqual(clk() - 100.0, 1.5)
        self.assertEqual(res.skill_stats.get('frostbolt_started', 0), 0)

    def test_fire_blast_v20_range_gate_and_shatter_combo(self):
        from wowclient.constants import ActionBarConfig, VK_8
        from wowclient.rotation import CombatContext, FireBlastCombatSkill, _default_combat_specs

        bar = ActionBarConfig(fire_blast_key=VK_8, fire_blast_weave_require_close=True)
        mod = FireBlastCombatSkill(_default_combat_specs(bar)['fire_blast'])
        ctx = CombatContext(guid='0x1', start_hp=2000, deadline=999.0)
        ctx.casts.append({'spell': 'frostbolt', 'result': 'started'})

        # v20 fire_blast_in_range == 0 -> suppressed immediately even if low HP or frozen!
        st_oor = _state(target_health=100, target_max_health=1800, fire_blast_in_range=0, target_frozen=True)
        self.assertIsNone(mod.trigger_mode(st_oor, ctx, 100.0))

        # v20 fire_blast_in_range == 1 + target_frozen -> shatter_combo immediately after 1st Frostbolt!
        st_frozen = _state(target_health=1500, target_max_health=1800, fire_blast_in_range=1, target_frozen=True)
        self.assertEqual(mod.trigger_mode(st_frozen, ctx, 100.0), 'shatter_combo')

        # v20 fire_blast_in_range == 1 + fingers_of_frost -> shatter_combo!
        st_fof = _state(target_health=1500, target_max_health=1800, fire_blast_in_range=1, fingers_of_frost=True)
        self.assertEqual(mod.trigger_mode(st_fof, ctx, 100.0), 'shatter_combo')

    def test_mana_gem_emergency_only_policy_all_four_scenarios(self):
        from wowclient.combat import engage_single_target, should_use_mana_gem
        from wowclient.constants import ActionBarConfig, VK_3, VK_6, VK_9, VK_F7, load_live_action_bar_config
        from wowclient.targeting import ensure_mage_ready, rest_until_ready

        # Live profile & ActionBarConfig default to emergency-only Mana Gem mode (HR-009).
        live_bar = load_live_action_bar_config()
        self.assertTrue(ActionBarConfig().mana_gem_enabled)
        self.assertTrue(ActionBarConfig().mana_gem_emergency_only)
        self.assertTrue(live_bar.mana_gem_enabled)
        self.assertTrue(live_bar.mana_gem_emergency_only)
        self.assertEqual(live_bar.mana_gem_add_mp_pct, 10)
        self.assertEqual(live_bar.mana_gem_add_mp_abs, 0)
        self.assertEqual(live_bar.mana_gem_oom_mp_pct, 10)
        self.assertEqual(live_bar.mana_gem_no_barrier_mp_pct, 10)

        # (1) Startup prep: conjures 1 backup gem when missing, spell 759 known, bag has free slot.
        clk = _Clock(100.0)
        tapped_startup = []

        class _StartupRT:
            running = True

            def __init__(self, *, has_gem, bag_items):
                self.st = _state(
                    sequence=1, level=45, combat=False, health=1535, max_health=1535,
                    power=3300, max_power=3400, consumables_telemetry=True,
                    extra_buff_telemetry=True, has_water=True, has_food=True,
                    frost_armor=True, arcane_intellect=True, has_mana_gem=has_gem,
                    bag_items=bag_items, known_spells=(116, 168, 759, 1459),
                )

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _name):
                pass

            def read(self):
                self.st = dict(self.st, sequence=self.st['sequence'] + 1)
                return self.st

            def send_key(self, _k, _d):
                pass

            def tap_key(self, vk):
                tapped_startup.append(vk)
                if vk == VK_F7:
                    self.st = dict(self.st, power=2300, has_mana_gem=True, bag_items=self.st['bag_items'] + 1)

        startup_bar = ActionBarConfig(
            mana_gem_enabled=True, mana_gem_emergency_only=True,
            conjure_mana_gem_key=VK_F7, mana_gem_key=VK_6, water_key=VK_9,
            evocation_key=None,
        )
        rt_need = _StartupRT(has_gem=False, bag_items=79)
        prep = ensure_mage_ready(
            rt_need, rt_need.st, action_bar=startup_bar, bag_full_slots=80,
            timeout=15.0, lease_type=_FakeLease,
        )
        self.assertTrue(prep['conjured_mana_gem'])
        self.assertTrue(prep['after']['has_mana_gem'])
        self.assertEqual(tapped_startup.count(VK_F7), 1)

        # Already has gem -> does NOT conjure again; full bag (80/80) -> skips safely.
        tapped_startup.clear()
        rt_have = _StartupRT(has_gem=True, bag_items=79)
        prep_have = ensure_mage_ready(
            rt_have, rt_have.st, action_bar=startup_bar, bag_full_slots=80,
            timeout=15.0, lease_type=_FakeLease,
        )
        self.assertFalse(prep_have['conjured_mana_gem'])
        self.assertEqual(tapped_startup, [])

        rt_full = _StartupRT(has_gem=False, bag_items=80)
        prep_full = ensure_mage_ready(
            rt_full, rt_full.st, action_bar=startup_bar, bag_full_slots=80,
            timeout=15.0, lease_type=_FakeLease,
        )
        self.assertFalse(prep_full['conjured_mana_gem'])
        self.assertEqual(tapped_startup, [])

        # (2) Routine healthy single-mob combat (50% MP = 1700/3400, no ADD): NEVER consumes gem!
        guid = '0xF13000112A000001'
        bar_combat = ActionBarConfig(
            mana_gem_enabled=True, mana_gem_emergency_only=True,
            prefer_frostbolt=True, frostbolt_key=VK_3, mana_gem_key=VK_6,
            icy_veins_key=None, fire_blast_key=None, ice_barrier_key=None,
        )
        ok_routine, reason_routine = should_use_mana_gem(
            _state(power=1700, max_power=3400, combat=True, has_mana_gem=True),
            max_power=3400, is_multi_add=False, action_bar=bar_combat,
        )
        self.assertFalse(ok_routine)
        self.assertEqual(reason_routine, 'healthy_combat')

        sent_routine = []
        step_r = [0]

        def read_routine():
            step_r[0] += 1
            if step_r[0] == 1:
                return _state(sequence=2, power=1700, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=True)
            return _state(sequence=3, power=1700, max_power=3400, combat=False, target_dead=True, target_health=0)

        res_routine = engage_single_target(
            _state(power=1700, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=True),
            guid, read=read_routine, send=lambda k, d: sent_routine.append((k, d)),
            running=lambda: True, multiple=lambda _s, _g: False, action_bar=bar_combat,
            session_cooldowns={'observed_max_power': 3400}, clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res_routine.skill_stats.get('mana_gem_attempts', 0), 0)
        self.assertNotIn((VK_6, True), sent_routine)

        # (3a) 2-mob ADD combat: at 26% MP (900/3400) does NOT waste gem (global 10% threshold!);
        #      below 10% MP (320/3400 = 9.4%) pops 0-GCD gem immediately!
        ok_add_mid, reason_add_mid = should_use_mana_gem(
            _state(power=900, max_power=3400, combat=True, has_mana_gem=True),
            max_power=3400, is_multi_add=True, action_bar=bar_combat,
        )
        self.assertFalse(ok_add_mid)
        self.assertEqual(reason_add_mid, 'healthy_combat')

        ok_add, reason_add = should_use_mana_gem(
            _state(power=320, max_power=3400, combat=True, has_mana_gem=True),
            max_power=3400, is_multi_add=True, action_bar=bar_combat,
        )
        self.assertTrue(ok_add)
        self.assertEqual(reason_add, 'emergency_multi_add')

        sent_add = []
        step_a = [0]

        def read_add():
            step_a[0] += 1
            if step_a[0] == 1:
                return _state(sequence=2, power=320, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=True)
            if step_a[0] == 2:
                return _state(sequence=3, power=1070, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=False)
            return _state(sequence=4, power=1070, max_power=3400, combat=False, target_dead=True, target_health=0)

        res_add = engage_single_target(
            _state(power=320, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=True),
            guid, read=read_add, send=lambda k, d: sent_add.append((k, d)),
            running=lambda: True, multiple=lambda _s, _g: False, kite_mode=True,
            action_bar=bar_combat, session_cooldowns={'observed_max_power': 3400},
            clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res_add.skill_stats.get('mana_gem_attempts'), 1)
        self.assertEqual(res_add.skill_stats.get('mana_gem_succeeded'), 1)
        self.assertIn((VK_6, True), sent_add)

        # (3b) Single-mob OOM crisis (<10% MP = 320/3400): pops 0-GCD gem immediately!
        sent_oom = []
        step_o = [0]

        def read_oom():
            step_o[0] += 1
            if step_o[0] == 1:
                return _state(sequence=2, power=320, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=True)
            if step_o[0] == 2:
                return _state(sequence=3, power=1070, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=False)
            return _state(sequence=4, power=1070, max_power=3400, combat=False, target_dead=True, target_health=0)

        res_oom = engage_single_target(
            _state(power=320, max_power=3400, combat=True, ice_barrier=True, has_mana_gem=True),
            guid, read=read_oom, send=lambda k, d: sent_oom.append((k, d)),
            running=lambda: True, multiple=lambda _s, _g: False, action_bar=bar_combat,
            session_cooldowns={'observed_max_power': 3400}, clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res_oom.skill_stats.get('mana_gem_attempts'), 1)
        self.assertEqual(res_oom.skill_stats.get('mana_gem_succeeded'), 1)
        self.assertIn((VK_6, True), sent_oom)

        # (4) Post-use OOC replenishment: starts OOM (500 MP < 1000), drinks first, then conjures 1 gem!
        tapped_rest = []

        class _PostUseRestRT:
            running = True

            def __init__(self):
                self.st = _state(
                    sequence=1, level=45, combat=False, health=1535, max_health=1535,
                    power=500, max_power=3400, consumables_telemetry=True,
                    extra_buff_telemetry=True, has_water=True, has_food=True,
                    has_mana_gem=False, drinking=False, eating=False,
                    bag_items=79, known_spells=(116, 759),
                )
                self._drink_ticks = 0

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _name):
                pass

            def read(self):
                if self.st.get('drinking'):
                    self._drink_ticks += 1
                    new_mp = min(3400, self.st['power'] + 1400)
                    still_dr = new_mp < 3100
                    self.st = dict(self.st, power=new_mp, drinking=still_dr)
                self.st = dict(self.st, sequence=self.st['sequence'] + 1)
                return self.st

            def tap_key(self, vk):
                tapped_rest.append(vk)
                if vk == VK_9:
                    self.st = dict(self.st, drinking=True)
                elif vk == VK_F7:
                    self.st = dict(self.st, drinking=False, power=max(0, self.st['power'] - 960), has_mana_gem=True, bag_items=80)

        rt_post = _PostUseRestRT()
        after_rest = rest_until_ready(
            rt_post, min_hp_pct=75, min_mana=260, min_mana_pct=48, target_mana_pct=88,
            bag_full_slots=80, action_bar=startup_bar, timeout=20.0,
        )
        self.assertIn(VK_9, tapped_rest)
        self.assertEqual(tapped_rest.count(VK_F7), 1)
        self.assertTrue(after_rest['has_mana_gem'])
        self.assertGreater(tapped_rest.index(VK_F7), tapped_rest.index(VK_9))

    def test_melee_pushback_nova_sidestep_only_when_unshielded_and_high_target_hp(self):
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import ActionBarConfig, VK_3, VK_7, VK_A

        clk = _Clock(300.0)
        guid = '0xF13000112A000001'
        sent = []
        bar = ActionBarConfig(
            prefer_frostbolt=True, frostbolt_key=VK_3, frost_nova_key=VK_7,
            icy_veins_key=None, fire_blast_key=None, ice_barrier_key=None, mana_gem_key=None,
        )
        # Unshielded (ice_barrier=False), melee hit arrived, target at 80% HP (>35%), already frozen by Shattered Barrier
        start = _state(health=2000, attacker_serial=0, ice_barrier=False)
        calls = [0]

        def fake_read():
            calls[0] += 1
            if calls[0] <= 4:
                return _state(
                    sequence=calls[0] + 1, health=1800, attacker_serial=1, attacker_guid=guid,
                    target_health=1440, target_max_health=1800, ice_barrier=False,
                    target_frozen=True, speed=7.0 if calls[0] > 1 else 0.0,
                    pos_x=0.50 + calls[0] * 0.0005, pos_y=0.50,
                )
            return _state(sequence=99, combat=False, target_dead=True, target_health=0)

        res = engage_single_target(
            start, guid, read=fake_read, send=lambda k, d: sent.append((k, d)),
            running=lambda: True, multiple=lambda _s, _g: False, action_bar=bar,
            combat_config=CombatKiteConfig(melee_pushback_nova_sidestep_enabled=True),
            clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res.skill_stats.get('pushback_sidestep_attempts'), 1)
        self.assertEqual(res.skill_stats.get('pushback_sidestep_succeeded'), 1)
        # Already frozen -> skipped redundant Frost Nova (VK_7), immediately strafed VK_A!
        self.assertNotIn((VK_7, True), sent)
        self.assertIn((VK_A, True), sent)

    def test_cast_timer_startup_anchor_and_jitter_do_not_false_trigger_pushback(self):
        from wowclient.cast_timer import CastTimer

        clk = _Clock(80.0)
        ct = CastTimer('mage_frost_lv40', clock=clk)
        # start_cast before server cast_remaining_ms arrives (casting=False on frame 0)
        ct.start_cast('frostbolt', {'casting': False, 'cast_remaining_ms': 0, 'frostbolt_cast_ms': 1800}, now=80.0)
        # 120ms later, first live_rem arrives as 1780ms (+100ms vs naive start_cast estimate): must anchor, NOT pushback!
        ct.update_from_frame({'casting': True, 'cast_remaining_ms': 1780}, now=80.12)
        self.assertEqual(ct.pushback_ms_this_cast, 0.0)
        self.assertEqual(ct.pushback_events, 0)
        # Minor 80ms frame/network jitter later must NOT trigger pushback either
        ct.update_from_frame({'casting': True, 'cast_remaining_ms': 1660}, now=80.32)
        self.assertEqual(ct.pushback_ms_this_cast, 0.0)
        self.assertEqual(ct.pushback_events, 0)
        # Real +500ms melee pushback MUST trigger
        ct.update_from_frame({'casting': True, 'cast_remaining_ms': 1960}, now=80.52)
        self.assertGreaterEqual(ct.pushback_ms_this_cast, 450.0)
        self.assertEqual(ct.pushback_events, 1)

    def test_melee_pushback_nova_never_fires_empty_at_range_or_without_hit(self):
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import ActionBarConfig, VK_3, VK_7

        clk = _Clock(400.0)
        guid = '0xF13000112A000001'
        sent = []
        bar = ActionBarConfig(
            prefer_frostbolt=True, frostbolt_key=VK_3, frost_nova_key=VK_7,
            icy_veins_key=None, fire_blast_key=None, ice_barrier_key=None, mana_gem_key=None,
        )
        # Ranged mob at 22yd (even if damage arrived from a ranged spell): MUST NOT cast empty Frost Nova!
        start = _state(health=2000, attacker_serial=0, ice_barrier=False, target_distance=22.0)
        calls = [0]

        def fake_read():
            calls[0] += 1
            if calls[0] <= 3:
                return _state(
                    sequence=calls[0] + 1, health=1850, attacker_serial=1, attacker_guid=guid,
                    target_health=1500, target_max_health=1800, ice_barrier=False,
                    target_distance=22.0, target_frozen=False,
                )
            return _state(sequence=99, combat=False, target_dead=True, target_health=0)

        res = engage_single_target(
            start, guid, read=fake_read, send=lambda k, d: sent.append((k, d)),
            running=lambda: True, multiple=lambda _s, _g: False, action_bar=bar,
            combat_config=CombatKiteConfig(melee_pushback_nova_sidestep_enabled=True),
            clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res.skill_stats.get('pushback_nova_attempts', 0), 0)
        self.assertNotIn((VK_7, True), sent)

    def test_owner_runtime_auto_dismisses_chat_open_and_alerts_if_stuck(self):
        import tempfile
        from wowclient.constants import VK_ESCAPE, VK_RETURN
        from wowclient.owner import ClientRuntime

        clk = _Clock(500.0)
        sent = []

        class _FakeBackend:
            def send_key(self, vk, down):
                sent.append((vk, down))
            def release_all_keys(self):
                pass
            def modifier_held(self):
                return False

        # Case 1: chat_open closes on VK_ESCAPE -> recovers without raising RuntimeError('focus')
        frames = iter([
            _state(sequence=1, chat_open=True),
            _state(sequence=2, chat_open=False),
        ])

        class _FakeTel:
            def read(self, **_kw):
                return next(frames)
            def display_check(self):
                return {'ready': True}
            def is_fresh(self):
                return True

        with tempfile.TemporaryDirectory() as td:
            rt = ClientRuntime(
                run_name='test_chat_dismiss', run_dir=td,
                telemetry=_FakeTel(), input_backend=_FakeBackend(),
                clock=clk, sleep=clk.sleep, auto_dismiss_ui=True,
            )
            st = rt.read()
            self.assertFalse(st['chat_open'])
            self.assertIn((VK_ESCAPE, True), sent)
            self.assertTrue(any(a.get('kind') == 'ui_auto_dismissed' for a in rt.report['alerts']))

        # Case 2: chat_open stays stuck even after ESC + Enter -> records ui_open_stuck alert & raises
        sent.clear()
        stuck_frames = iter([
            _state(sequence=1, chat_open=True),
            _state(sequence=2, chat_open=True),
            _state(sequence=3, chat_open=True),
        ])

        class _StuckTel:
            def read(self, **_kw):
                return next(stuck_frames)
            def display_check(self):
                return {'ready': True}
            def is_fresh(self):
                return True

        with tempfile.TemporaryDirectory() as td:
            rt2 = ClientRuntime(
                run_name='test_chat_stuck', run_dir=td,
                telemetry=_StuckTel(), input_backend=_FakeBackend(),
                clock=clk, sleep=clk.sleep, auto_dismiss_ui=True,
            )
            with self.assertRaises(RuntimeError):
                rt2.read()
            self.assertIn((VK_ESCAPE, True), sent)
            self.assertIn((VK_RETURN, True), sent)
            self.assertTrue(any(a.get('kind') == 'ui_open_stuck' for a in rt2.report['alerts']))

    def test_acquire_wilderness_attacker_finishes_1hit_execute_instead_of_fleeing(self):
        from wowclient.combat import acquire_wilderness_attacker

        clk = _Clock(600.0)
        guid = '0xF130000223002B85'
        # Player at 56/262 HP (<30% retreat line), mob at 25/386 HP (<15% & player_hp > target_hp):
        # MUST bind and finish instead of returning 'health_or_mana' and fleeing!
        st = _state(
            sequence=10, game_ms=50000, health=56, max_health=262, power=120,
            combat=True, target_guid=guid, target_health=25, target_max_health=386,
            target_level=16, level=15, spell_range=1, spell_learned=True,
            attacker_guid=guid, attacker_serial=5, attacker_at=49500,
        )
        _after, bound, reason = acquire_wilderness_attacker(
            st,
            read=lambda: st,
            send=lambda _k, _d: None,
            running=lambda: True,
            multiple=lambda _s, _g: False,
            clock=clk,
            sleep=clk.sleep,
        )
        self.assertEqual(bound, guid)
        self.assertNotEqual(reason, 'health_or_mana')

    def test_rotation_turns_immediately_on_error_5_facing_for_fleeing_mob(self):
        from wowclient.constants import REASON_FACING
        from wowclient.rotation import CombatContext, PrimaryCastSkill, SkillSpec

        clk = _Clock(700.0)
        guid = '0xF1300001C6009999'
        st = _state(
            sequence=20, game_ms=60000, health=320, max_health=362, power=400,
            combat=True, target_guid=guid, target_health=80, target_max_health=380,
            spell_range=1, spell_learned=True,
        )
        ctx = CombatContext(guid=guid, start_hp=362, deadline=730.0)
        turns = []
        cast_calls = [0]

        def fake_primary_cast(_s, _sp, _ctx):
            cast_calls[0] += 1
            return f'error_{REASON_FACING}', [{'result': f'error_{REASON_FACING}'}], [], st

        def fake_adjust_facing(cur_s, deg, _ctx):
            turns.append(deg)
            return cur_s, {'deg': deg}

        mod = PrimaryCastSkill(SkillSpec(name='frostbolt', kind='cast', key=0x37, spell_id=116, min_mana=25))
        act, _after = mod.execute(
            st, ctx,
            executors=dict(
                primary_cast=fake_primary_cast,
                adjust_facing=fake_adjust_facing,
                read=lambda: st,
                running=lambda: True,
                multiple=lambda _s, _g: False,
                below_retreat_health=lambda _s: False,
                clock=clk,
                sleep=clk.sleep,
            ),
        )
        self.assertEqual(act, 'continue')
        self.assertEqual(turns, [180])
        self.assertEqual(ctx.skill_counts.get('cast_facing_retries'), 1)

    def test_retreat_3d_prefers_cleared_trail_over_remote_anchor_when_not_explicit(self):
        from wowclient.combat import _retreat_with_nova_impl
        from wowclient.config import RetreatPolicyConfig
        from wowclient.constants import HASH_ZONE_WESTFALL, zone_norm_to_world
        from wowclient.navigation import ClearedTrail

        clk = _Clock(800.0)
        trail = ClearedTrail()
        # Cleared patrol trail sits SOUTH-EAST of player; remote anchor sits NORTH (into mob house).
        trail.record(_state(zone_hash=HASH_ZONE_WESTFALL, pos_x=0.560, pos_y=0.620, combat=False))
        trail.record(_state(zone_hash=HASH_ZONE_WESTFALL, pos_x=0.555, pos_y=0.600, combat=False))
        st = _state(
            sequence=1, game_ms=10000, zone_hash=HASH_ZONE_WESTFALL,
            pos_x=0.550, pos_y=0.580, facing=0.0, health=60, max_health=362,
            combat=True, dead=False,
        )
        planned_goals = []

        class _FakeNav3D:
            def plan_path_world(self, start_xyz, goal_xyz, **_kw):
                planned_goals.append(goal_xyz)
                return {'ok': True, 'waypoints_world': [start_xyz, goal_xyz], 'max_slope_deg': 5.0}
            def estimate_ground_z(self, _x, _y, **_kw):
                return 35.0

        remote_north = (-10670.0, 1035.0)
        # End right after _plan_retreat_3d_path refresh read so test runs in <1ms
        reads = [0]
        def fake_read():
            reads[0] += 1
            return _state(**{**st, 'sequence': reads[0] + 1, 'combat': False})

        rec = _retreat_with_nova_impl(
            st,
            read=fake_read,
            send=lambda _k, _d: None,
            running=lambda: reads[0] < 1,
            cleared_trail=trail,
            nav3d=_FakeNav3D(),
            retreat_goal_world=remote_north,
            retreat_config=RetreatPolicyConfig(prefer_explicit_escape_anchor=False, prefer_cleared_trail=True),
            clock=clk,
            sleep=clk.sleep,
            lease_type=_FakeLease,
        )
        self.assertEqual(rec.get('retreat_goal_source'), 'cleared_trail_3d')
        self.assertTrue(planned_goals)
        exp_wx, exp_wy = zone_norm_to_world(0.555, 0.600, HASH_ZONE_WESTFALL)
        self.assertAlmostEqual(planned_goals[0][0], exp_wx, delta=5.0)
        self.assertAlmostEqual(planned_goals[0][1], exp_wy, delta=5.0)
        self.assertGreater(abs(planned_goals[0][0] - remote_north[0]), 100.0)


class TestTalentBuildProfileAndRestDefaults(unittest.TestCase):
    def test_dps_optimal_frost_talent_profile_order_and_71pt_validation(self):
        from wowclient.talents import compute_next_talent_allocations, load_talent_build_profile

        plan = load_talent_build_profile('mage_frost_dps')
        self.assertEqual(plan.validate(), 71)
        # Exact Lv41-60 Deep Frost order (Lv41-49 unchanged; Lv50-53 Arctic Winds 5/5 -> Lv54 Water Elemental -> Lv55-57 Enduring Winter -> Lv58-60 Brain Freeze):
        allocs_40 = compute_next_talent_allocations(current_ranks={}, level=40, plan=plan)
        self.assertEqual(len(allocs_40), 31)
        self.assertEqual(allocs_40[-1]['talent_name'], 'Ice Barrier')

        allocs_60 = compute_next_talent_allocations(current_ranks={}, level=60, plan=plan)
        self.assertEqual(len(allocs_60), 51)
        names_41_60 = [a['talent_name'] for a in allocs_60[31:]]
        self.assertEqual(
            names_41_60,
            [
                'Cold as Ice', 'Cold as Ice',
                'Shattered Barrier', 'Shattered Barrier',
                'Fingers of Frost', 'Fingers of Frost',
                'Empowered Frostbolt', 'Empowered Frostbolt',
                'Arctic Winds',
                'Arctic Winds', 'Arctic Winds', 'Arctic Winds', 'Arctic Winds',
                'Summon Water Elemental',
                'Enduring Winter', 'Enduring Winter', 'Enduring Winter',
                'Brain Freeze', 'Brain Freeze', 'Brain Freeze',
            ],
        )
        all_80 = compute_next_talent_allocations(current_ranks={}, level=80, plan=plan)
        self.assertEqual(len(all_80), 71)
        self.assertIn('Summon Water Elemental', [a['talent_name'] for a in all_80])
        self.assertEqual(all_80[51]['talent_name'], 'Arcane Focus')

    def test_auto_spend_talents_guards_combat_and_v20_unspent_bit(self):
        from wowclient.talents import auto_spend_talents_if_safe

        class _DummyRT:
            running = True
            report = {}

        # Unsafe in combat -> rejected without touching input
        r_combat = auto_spend_talents_if_safe(_DummyRT(), _state(combat=True, has_unspent_talents=True))
        self.assertEqual(r_combat['result'], 'unsafe_state')
        # Safe out of combat, v20 reports has_unspent_talents=False -> no-op
        r_none = auto_spend_talents_if_safe(_DummyRT(), _state(combat=False, has_unspent_talents=False))
        self.assertEqual(r_none['result'], 'no_unspent_talents')

    def test_rest_policy_defaults_and_roi_decoder_fallback(self):
        from wowclient.config import RestPolicyConfig
        from wowclient.telemetry import TelemetryReader, decode_live_roi_frame
        from client_live_layout import V20_LAYOUT
        from test_client_live_state import build_payload, build_strip

        rc = RestPolicyConfig()
        self.assertEqual(rc.mp_trigger_pct, 48)
        self.assertEqual(rc.min_mana_pct, 48)
        self.assertGreaterEqual(rc.target_mana_pct, 90)
        self.assertEqual(rc.target_mana_pct, 92)
        self.assertEqual(rc.rest_sync_mode, 'sync_both')

        # Build a 1920x48 ROI strip with v20 payload and verify decode_live_roi_frame works directly
        data = build_payload(V20_LAYOUT, {
            'protocol': 20, 'length': 201, 'sequence': 77, 'game_ms': 99000,
            'health': 2100, 'max_health': 2100, 'power': 3000, 'spell_range': 1,
            'spell_learned': 1, 'extra_buff_bits': 129, 'cast_remaining_ms': 600,
            'gcd_remaining_ms': 0, 'fire_blast_in_range': 1, 'frostbolt_cast_time_20ms': 125,
        })
        full_img = build_strip(data, pitch=8.0, top=660, height=12, trailer=True)
        roi_img = full_img.crop((0, 646, 1920, 694))
        decoded = decode_live_roi_frame(roi_img)
        self.assertEqual(decoded['protocol'], 20)
        self.assertEqual(decoded['sequence'], 77)
        self.assertTrue(decoded['ice_barrier'])
        self.assertEqual(decoded['cast_remaining_ms'], 600)

        # Verify TelemetryReader falls back to full capture if ROI image has no strip
        blank_roi = Image.new('RGB', (1920, 48), (15, 25, 35))
        seq = [77]
        def fake_full():
            seq[0] += 1
            d2 = build_payload(V20_LAYOUT, {
                'protocol': 20, 'length': 201, 'sequence': seq[0], 'game_ms': 99000 + seq[0] * 33,
                'health': 2100, 'max_health': 2100, 'power': 3000, 'spell_range': 1, 'spell_learned': 1,
            })
            return build_strip(d2, pitch=8.0, top=660, height=12, trailer=True)

        tr = TelemetryReader(
            capture=fake_full,
            roi_capture=lambda: blank_roi,
            display_check=lambda: {'ready': True},
            expected_player_guid=None,
        )
        # Prime FrameGuard with 2 advancing frames via fallback
        try:
            tr.read(use_roi=True)
        except RuntimeError:
            pass
        st = tr.read(use_roi=True)
        self.assertEqual(st['protocol'], 20)
        self.assertGreaterEqual(tr.roi_fallbacks, 2)


class TestV20SecondaryTuningAndP0Fixes(unittest.TestCase):
    def test_block15_second_mob_full_hp_38pct_mana_continues_kill_not_retreat(self):
        from wowclient.combat import NovaTracker, decide_second_mob_action
        from wowclient.config import CombatKiteConfig
        from wowclient.rotation import BlinkTracker

        cfg = CombatKiteConfig()
        self.assertEqual(cfg.second_mob_engage_min_mana_pct, 25)
        # Exact Block 15 2865.08s incident: hp=1535/1535 (100.0%), power=1339/3513 (38.1%), remaining_attackers=0
        st_b15 = _state(
            health=1535, max_health=1535, power=1339, max_power=3513,
            combat=True, target_health=1600, target_max_health=1800,
        )
        dec = decide_second_mob_action(
            st_b15,
            remaining_attackers=0,
            combat_config=cfg,
            nova_tracker=NovaTracker(25.0),
            blink_tracker=BlinkTracker(15.5),
            now=2865.08,
        )
        self.assertEqual(dec['decision'], 'kite_kill_second')
        self.assertEqual(dec['reason'], 'hp_and_mana_ready')
        self.assertAlmostEqual(dec['mana_pct'], 38.1, places=1)

        # True low mana (< 25%) non-execute -> safe_retreat(low_mana_pct)
        st_oom = dict(st_b15, power=700)  # 19.9%
        dec_oom = decide_second_mob_action(
            st_oom, remaining_attackers=1, combat_config=cfg,
            nova_tracker=NovaTracker(25.0), blink_tracker=BlinkTracker(15.5), now=2865.08,
        )
        self.assertEqual(dec_oom['decision'], 'safe_retreat')
        self.assertEqual(dec_oom['reason'], 'low_mana_pct')

        # 3+ total mobs (remaining_attackers >= 2) -> always safe_retreat
        dec_3 = decide_second_mob_action(
            st_b15, remaining_attackers=2, combat_config=cfg,
            nova_tracker=NovaTracker(25.0), blink_tracker=BlinkTracker(15.5), now=2865.08,
        )
        self.assertEqual(dec_3['decision'], 'safe_retreat')
        self.assertEqual(dec_3['reason'], 'too_many_remaining_adds')

    def test_on_demand_ice_barrier_policy(self):
        from wowclient.combat import should_cast_ice_barrier
        from wowclient.constants import ActionBarConfig, VK_5, load_live_action_bar_config

        live = load_live_action_bar_config()
        self.assertEqual(live.ice_barrier_ooc_min_mana_pct, 80)
        self.assertEqual(live.ice_barrier_low_hp_pct, 80)
        bar = ActionBarConfig(ice_barrier_key=VK_5, ice_barrier_min_mana=305)

        # OOC mid-mana (60% MP) + full HP (100%) -> skip! (No more 30s spam draining mana)
        st_mid = _state(combat=False, ice_barrier=False, health=2000, max_health=2000, power=2100)
        self.assertFalse(should_cast_ice_barrier(st_mid, max_power=3500, in_combat=False, action_bar=bar))
        # OOC high-mana opener (85% MP) -> cast!
        st_full = _state(combat=False, ice_barrier=False, health=2000, max_health=2000, power=3000)
        self.assertTrue(should_cast_ice_barrier(st_full, max_power=3500, in_combat=False, action_bar=bar))
        # OOC low HP (75% HP) even at mid-mana -> cast!
        st_low_hp = _state(combat=False, ice_barrier=False, health=1500, max_health=2000, power=2100)
        self.assertTrue(should_cast_ice_barrier(st_low_hp, max_power=3500, in_combat=False, action_bar=bar))
        # In-combat safe ranged (full HP, single mob, no hit) -> skip!
        st_c_safe = _state(combat=True, ice_barrier=False, health=2000, max_health=2000, power=2100)
        self.assertFalse(should_cast_ice_barrier(st_c_safe, max_power=3500, in_combat=True, melee_hit=False, multi_add=False, action_bar=bar))
        # In-combat melee hit or 2-mob ADD -> cast!
        self.assertTrue(should_cast_ice_barrier(st_c_safe, max_power=3500, in_combat=True, melee_hit=True, multi_add=False, action_bar=bar))
        self.assertTrue(should_cast_ice_barrier(st_c_safe, max_power=3500, in_combat=True, melee_hit=False, multi_add=True, action_bar=bar))

    def test_early_lead_cast_feedback_ignores_old_kind2_and_requires_kind1(self):
        from client_facing_cast import cast_feedback

        guid = '0xF13000112A000001'
        before_casting = _state(casting=True, event_serial=10, ui_errors=0)
        # Only old cast completion (kind=2) arrived -> MUST NOT misclassify as new cast started!
        after_only_k2 = _state(
            casting=False, event_serial=11, ui_errors=0,
            events=[{'serial': 11, 'kind': 2, 'spell': 116, 'at': 10000, 'reason': 0}],
        )
        self.assertIsNone(cast_feedback(before_casting, after_only_k2, guid, 116))
        # New cast UNIT_SPELLCAST_START (kind=1) arrived -> 'started'!
        after_k1 = _state(
            casting=True, event_serial=12, ui_errors=0,
            events=[
                {'serial': 11, 'kind': 2, 'spell': 116, 'at': 10000, 'reason': 0},
                {'serial': 12, 'kind': 1, 'spell': 116, 'at': 10030, 'reason': 0},
            ],
        )
        self.assertEqual(cast_feedback(before_casting, after_k1, guid, 116), 'started')
        # Collision while still casting -> 'error_7' (REASON_IN_PROGRESS)!
        after_err7 = _state(
            casting=True, event_serial=11, ui_errors=1, last_error_reason=7,
            events=[{'serial': 11, 'kind': 5, 'spell': 0, 'at': 9950, 'reason': 7}],
        )
        self.assertEqual(cast_feedback(before_casting, after_err7, guid, 116), 'error_7')

    def test_fire_blast_instant_executes_mid_low_hp_within_20yd_without_overkill_wait(self):
        from wowclient.constants import ActionBarConfig, VK_8
        from wowclient.rotation import CombatContext, FireBlastCombatSkill, _default_combat_specs

        bar = ActionBarConfig(fire_blast_key=VK_8, fire_blast_weave_require_close=True)
        mod = FireBlastCombatSkill(_default_combat_specs(bar)['fire_blast'])
        ctx = CombatContext(guid='0x1', start_hp=2000, deadline=999.0)
        ctx.record_damage_sample(330)
        ctx.casts.append({'spell': 'frostbolt', 'result': 'started'})
        # 33% HP (600/1800) within 20yd (fire_blast_in_range=1) -> immediate execute!
        st_mid_low = _state(target_health=600, target_max_health=1800, fire_blast_in_range=1, casting=False)
        self.assertEqual(mod.trigger_mode(st_mid_low, ctx, 100.0), 'execute')
        # While early-lead casting frame is active -> suppressed so Fire Blast doesn't collide
        st_casting = _state(target_health=600, target_max_health=1800, fire_blast_in_range=1, casting=True)
        self.assertIsNone(mod.trigger_mode(st_casting, ctx, 100.0))

    def test_patrol_cvar_nameplate_self_heal_never_blind_toggles_off(self):
        from wowclient.patrol import PatrolConfig, run_patrol
        from wowclient.targeting import TargetPolicy

        # Case A: enemy_nameplates_on == False out of combat -> presses V (0x56) once and verifies True!
        clk = _Clock(50.0)
        keys = []
        np_on = [False]
        seq = [1]

        class _MockRT:
            running = True
            last_image = Image.new('RGB', (320, 180), (0, 0, 0))
            report = {}
            latest = None

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def wait_ready(self, **_kw):
                return self.read()

            def send_key(self, vk, down):
                keys.append((vk, down))
                if vk == 0x56 and down:
                    np_on[0] = not np_on[0]

            def read(self):
                seq[0] += 1
                clk.sleep(0.2)
                st = _state(
                    sequence=seq[0], game_ms=10000 + seq[0] * 100, combat=False,
                    pos_x=0.50, pos_y=0.50, map_id=0, zone_hash=42, subzone_hash=1,
                    target_exists=False, target_guid='0x0000000000000000',
                    enemy_nameplates_on=np_on[0], nameplate_cvar_telemetry=True,
                )
                self.latest = st
                return st

        rt = _MockRT()
        cfg = PatrolConfig(
            waypoints=((0.50, 0.50), (0.51, 0.50)),
            bounds_box=(0.45, 0.55, 0.45, 0.55),
            bounds_polygon=None,
            bounds_exclusions=(),
            zone_hash=42,
            allowed_subzones=None,
            time_budget_s=2.0,
            enable_nameplate_scan=True,
            use_consumables=False,
            target_policy=TargetPolicy(min_level=1, max_level=60),
        )
        summary = run_patrol(rt, cfg, lease_type=_FakeLease)
        v_presses = [k for k in keys if k == (0x56, True)]
        self.assertEqual(len(v_presses), 1)
        self.assertTrue(np_on[0])
        self.assertTrue(summary['enemy_nameplates_on'])
        self.assertEqual(summary['nameplate_v_heals'], 1)

        # Case B: enemy_nameplates_on == True with blank image (0 visual plates) -> NEVER presses V!
        keys.clear()
        np_on[0] = True
        clk2 = _Clock(100.0)
        rt.clock = clk2
        rt.sleep = clk2.sleep
        summary2 = run_patrol(rt, cfg, lease_type=_FakeLease)
        self.assertEqual([k for k in keys if k == (0x56, True)], [])
        self.assertTrue(np_on[0])
        self.assertTrue(summary2['enemy_nameplates_on'])
        self.assertEqual(summary2['nameplate_v_heals'], 0)

    def test_unbound_mana_gem_f7_fast_aborts_drinks_immediately_and_long_backoff(self):
        from wowclient.constants import ActionBarConfig, VK_6, VK_9, VK_F7
        from wowclient.targeting import ensure_mage_ready, rest_until_ready

        bar = ActionBarConfig(
            mana_gem_enabled=True,
            mana_gem_emergency_only=True,
            conjure_mana_gem_key=VK_F7,
            mana_gem_key=VK_6,
            water_key=VK_9,
            evocation_key=None,
        )

        # (A) Unbound F7 (casting stays False, has_mana_gem stays False):
        #     fast-aborts in < 1.0s, immediately drinks, sets long backoff (>= 300s),
        #     records one-time alert, and skips F7 completely 35s later.
        clk = _Clock(100.0)
        taps = []

        class _UnboundF7RT:
            running = True
            started = 100.0

            def __init__(self):
                self.alerts = []
                self.report = {'alerts': self.alerts}
                self.st = _state(
                    sequence=1, level=37, combat=False, health=1500, max_health=1500,
                    power=1200, max_power=2800, consumables_telemetry=True,
                    extra_buff_telemetry=True, has_water=True, has_food=True,
                    has_mana_gem=False, drinking=False, eating=False,
                    casting=False, bag_items=50, known_spells=(116, 759),
                )

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)
                if self.st.get('drinking'):
                    new_mp = min(2800, self.st['power'] + int(dt * 900))
                    self.st = dict(self.st, power=new_mp, drinking=(new_mp < 2600))

            def phase(self, _name):
                pass

            def read(self):
                self.st = dict(self.st, sequence=self.st['sequence'] + 1)
                return self.st

            def tap_key(self, vk):
                taps.append((vk, clk()))
                if vk == VK_9:
                    self.st = dict(self.st, drinking=True)
                # VK_F7 is unbound -> no casting, no mana gem!

        rt = _UnboundF7RT()
        cooldowns = {}
        t0 = clk()
        after1 = rest_until_ready(
            rt, min_hp_pct=75, min_mana=260, min_mana_pct=48, target_mana_pct=88,
            bag_full_slots=80, session_cooldowns=cooldowns, action_bar=bar, timeout=20.0,
        )
        self.assertGreaterEqual(after1['power'], int(2800 * 0.88))
        f7_taps = [t for vk, t in taps if vk == VK_F7]
        drink_taps = [t for vk, t in taps if vk == VK_9]
        self.assertEqual(len(f7_taps), 1)
        self.assertGreaterEqual(len(drink_taps), 1)
        # Must fast-abort well under 1.0s (no 4.15s stall!) and start drinking immediately.
        self.assertLess(drink_taps[0] - t0, 1.0)
        backoff_until = cooldowns.get('mana_gem_conjure_backoff_until', 0.0)
        self.assertGreaterEqual(backoff_until - t0, 300.0)
        self.assertEqual([a['kind'] for a in rt.report['alerts']], ['mana_gem_key_not_bound'])

        # 35s later: second rest_until_ready must NOT press F7 at all and must drink at 0.0s!
        clk.sleep(35.0)
        taps.clear()
        rt.st = dict(rt.st, power=1200, drinking=False, has_mana_gem=False)
        t1 = clk()
        after2 = rest_until_ready(
            rt, min_hp_pct=75, min_mana=260, min_mana_pct=48, target_mana_pct=88,
            bag_full_slots=80, session_cooldowns=cooldowns, action_bar=bar, timeout=20.0,
        )
        self.assertGreaterEqual(after2['power'], int(2800 * 0.88))
        self.assertEqual([vk for vk, _ in taps if vk == VK_F7], [])
        drink_taps2 = [t for vk, t in taps if vk == VK_9]
        self.assertGreaterEqual(len(drink_taps2), 1)
        self.assertLess(drink_taps2[0] - t1, 0.05)
        self.assertEqual(len(rt.report['alerts']), 1)

        # (B) Properly bound F7 (casting=True for 3.0s -> casting=False -> has_mana_gem=True):
        #     waits full cast + settle window and conjures the gem cleanly without backoff/alert.
        clk_ok = _Clock(500.0)
        taps_ok = []

        class _BoundF7RT:
            running = True
            started = 500.0

            def __init__(self, *, succeed=True):
                self.succeed = succeed
                self.alerts = []
                self.report = {'alerts': self.alerts}
                self.cast_tap_at = None
                self.st = _state(
                    sequence=1, level=37, combat=False, health=1500, max_health=1500,
                    power=2600, max_power=2800, consumables_telemetry=True,
                    extra_buff_telemetry=True, has_water=True, has_food=True,
                    has_mana_gem=False, drinking=False, eating=False,
                    casting=False, bag_items=50, known_spells=(116, 759),
                )

            def clock(self):
                return clk_ok()

            def sleep(self, dt):
                clk_ok.sleep(dt)

            def phase(self, _name):
                pass

            def read(self):
                now = clk_ok()
                casting = False
                has_gem = self.st['has_mana_gem']
                if self.cast_tap_at is not None:
                    dt = now - self.cast_tap_at
                    if 0.15 <= dt < 3.15:
                        casting = True
                    elif self.succeed and dt >= 3.25:
                        has_gem = True
                self.st = dict(
                    self.st,
                    sequence=self.st['sequence'] + 1,
                    casting=casting,
                    has_mana_gem=has_gem,
                )
                return self.st

            def tap_key(self, vk):
                taps_ok.append((vk, clk_ok()))
                if vk == VK_F7:
                    self.cast_tap_at = clk_ok()

        rt_bound = _BoundF7RT(succeed=True)
        cd_bound = {}
        t_b0 = clk_ok()
        after_b = rest_until_ready(
            rt_bound, min_hp_pct=75, min_mana=260, min_mana_pct=48, target_mana_pct=88,
            bag_full_slots=80, session_cooldowns=cd_bound, action_bar=bar, timeout=20.0,
        )
        self.assertTrue(after_b['has_mana_gem'])
        self.assertGreaterEqual(clk_ok() - t_b0, 3.15)
        self.assertNotIn('mana_gem_conjure_backoff_until', cd_bound)
        self.assertEqual(rt_bound.report['alerts'], [])

        # (C) Bound F7 starts casting (saw_cast=True) but fails to yield gem (e.g. interrupted/bag full):
        #     keeps short 30s backoff and does NOT emit unbound-key alert.
        rt_fail = _BoundF7RT(succeed=False)
        cd_fail = {}
        t_f0 = clk_ok()
        after_f = rest_until_ready(
            rt_fail, min_hp_pct=75, min_mana=260, min_mana_pct=48, target_mana_pct=88,
            bag_full_slots=80, session_cooldowns=cd_fail, action_bar=bar, timeout=20.0,
        )
        self.assertFalse(after_f['has_mana_gem'])
        short_rem = cd_fail['mana_gem_conjure_backoff_until'] - t_f0
        self.assertGreaterEqual(short_rem, 25.0)
        self.assertLess(short_rem, 60.0)
        self.assertEqual(rt_fail.report['alerts'], [])

        # (D) Protocol v22 slot 67 confirmed empty fast-path + ensure_mage_ready fast-abort.
        clk_v22 = _Clock(900.0)
        taps_v22 = []

        class _V22EmptyRT(_UnboundF7RT):
            started = 900.0

            def __init__(self, *, v22_slot67_empty):
                super().__init__()
                self.st = dict(
                    self.st,
                    power=1200,
                    frost_armor=True,
                    arcane_intellect=True,
                    consumable_sync_telemetry=bool(v22_slot67_empty),
                    action_slot_probe_slot=67 if v22_slot67_empty else 0,
                    action_slot_probe_kind=0,
                    action_slot_probe_id=0,
                )

            def clock(self):
                return clk_v22()

            def sleep(self, dt):
                clk_v22.sleep(dt)
                if self.st.get('drinking'):
                    new_mp = min(2800, self.st['power'] + int(dt * 900))
                    self.st = dict(self.st, power=new_mp, drinking=(new_mp < 2600))

            def send_key(self, _k, _d):
                pass

            def tap_key(self, vk):
                taps_v22.append((vk, clk_v22()))
                if vk == VK_9:
                    self.st = dict(self.st, drinking=True)

        rt_v22 = _V22EmptyRT(v22_slot67_empty=True)
        cd_v22 = {}
        t_v0 = clk_v22()
        rest_until_ready(
            rt_v22, min_hp_pct=75, min_mana=260, min_mana_pct=48, target_mana_pct=88,
            bag_full_slots=80, session_cooldowns=cd_v22, action_bar=bar, timeout=20.0,
        )
        # Zero F7 taps, instant drink (0.0s delay), long backoff + one-time alert!
        self.assertEqual([vk for vk, _ in taps_v22 if vk == VK_F7], [])
        self.assertLess(taps_v22[0][1] - t_v0, 0.05)
        self.assertGreaterEqual(cd_v22['mana_gem_conjure_backoff_until'] - t_v0, 300.0)
        self.assertEqual([a['kind'] for a in rt_v22.report['alerts']], ['mana_gem_key_not_bound'])

        # ensure_mage_ready with unbound F7 (no v22 frame): fast-aborts < 1.0s and records backoff.
        taps_v22.clear()
        rt_prep = _V22EmptyRT(v22_slot67_empty=False)
        rt_prep.st = dict(rt_prep.st, power=2700)
        cd_prep = {}
        t_p0 = clk_v22()
        prep = ensure_mage_ready(
            rt_prep, rt_prep.st, action_bar=bar, bag_full_slots=80,
            session_cooldowns=cd_prep, timeout=15.0, lease_type=_FakeLease,
        )
        self.assertTrue(prep['ready'])
        self.assertFalse(prep['conjured_mana_gem'])
        self.assertLess(clk_v22() - t_p0, 1.0)
        self.assertGreaterEqual(cd_prep['mana_gem_conjure_backoff_until'] - t_p0, 300.0)
        self.assertEqual([a['kind'] for a in rt_prep.report['alerts']], ['mana_gem_key_not_bound'])


if __name__ == '__main__':
    unittest.main()
