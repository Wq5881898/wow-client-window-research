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
        # Record cast finish at game_ms=10000, next cast starts at 10120 (120ms gap > 35ms target)
        ct.record_cast_finish({'game_ms': 10000, 'events': [{'kind': 2, 'spell': 116, 'at': 10000}]}, 116)
        ct.start_cast('frostbolt', {'events': [{'kind': 1, 'spell': 116, 'at': 10120}]}, now=clk())
        self.assertEqual(ct.lead_ms, 27.0)
        self.assertEqual(ct.stats()['avg_cast_gap_ms'], 120.0)

        # Collision with REASON_IN_PROGRESS -> multiplicative decrease (*0.7) + 25ms RETRY_FAST
        retry_s = ct.on_in_progress_collision()
        self.assertAlmostEqual(retry_s, 0.025, places=4)
        self.assertAlmostEqual(ct.lead_ms, 27.0 * 0.7, places=2)
        # Clamp floor at 5ms
        for _ in range(20):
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
        # First hit is a normal Lv44 Frostbolt (330 dmg)
        ctx.record_damage_sample(330)
        self.assertEqual(ctx.dynamic_overkill_limit(), int(round(330 * 1.05)))
        self.assertGreater(ctx.dynamic_overkill_limit(), 300)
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

    def test_mana_gem_triggers_at_65pct_with_observed_max_power_and_deficit(self):
        from wowclient.combat import engage_single_target
        from wowclient.constants import ActionBarConfig, VK_3, VK_6

        clk = _Clock(200.0)
        guid = '0xF13000112A000001'
        sent = []
        bar = ActionBarConfig(
            prefer_frostbolt=True, frostbolt_key=VK_3, mana_gem_key=VK_6,
            mana_gem_mp_pct=65, mana_gem_min_deficit=450,
            icy_veins_key=None, fire_blast_key=None, ice_barrier_key=None,
        )
        # Note: live telemetry omits `max_power`! `observed_max_power` in session_cooldowns supplies 4000.
        start = _state(power=2200, combat=True, ice_barrier=True)  # 55% < 65%, deficit 1800 >= 450
        step = [0]

        def fake_read():
            step[0] += 1
            if step[0] == 1:
                return _state(sequence=2, power=2200, combat=True, ice_barrier=True, has_mana_gem=True)
            if step[0] == 2:
                return _state(sequence=3, power=2800, combat=True, ice_barrier=True, has_mana_gem=False)
            return _state(sequence=4, power=2800, combat=False, target_dead=True, target_health=0)

        sc = {'observed_max_power': 4000}
        res = engage_single_target(
            start, guid, read=fake_read, send=lambda k, d: sent.append((k, d)),
            running=lambda: True, multiple=lambda _s, _g: False, action_bar=bar,
            session_cooldowns=sc, clock=clk, sleep=clk.sleep, lease_type=_FakeLease,
        )
        self.assertEqual(res.skill_stats.get('mana_gem_attempts'), 1)
        self.assertEqual(res.skill_stats.get('mana_gem_succeeded'), 1)
        self.assertIn((VK_6, True), sent)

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


class TestTalentBuildProfileAndRestDefaults(unittest.TestCase):
    def test_dps_optimal_frost_talent_profile_order_and_71pt_validation(self):
        from wowclient.talents import compute_next_talent_allocations, load_talent_build_profile

        plan = load_talent_build_profile('mage_frost_dps')
        self.assertEqual(plan.validate(), 71)
        # Exact user-specified Lv41-56 DPS order:
        allocs_40 = compute_next_talent_allocations(current_ranks={}, level=40, plan=plan)
        self.assertEqual(len(allocs_40), 31)
        self.assertEqual(allocs_40[-1]['talent_name'], 'Ice Barrier')

        allocs_56 = compute_next_talent_allocations(current_ranks={}, level=56, plan=plan)
        names_41_56 = [a['talent_name'] for a in allocs_56[31:]]
        self.assertEqual(
            names_41_56,
            [
                'Cold as Ice', 'Cold as Ice',
                'Shattered Barrier', 'Shattered Barrier',
                'Fingers of Frost', 'Fingers of Frost',
                'Empowered Frostbolt', 'Empowered Frostbolt',
                'Arctic Winds',
                'Summon Water Elemental',
                'Enduring Winter', 'Enduring Winter', 'Enduring Winter',
                'Brain Freeze', 'Brain Freeze', 'Brain Freeze',
            ],
        )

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
        self.assertEqual(rc.target_mana_pct, 88)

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


if __name__ == '__main__':
    unittest.main()
