"""Unit tests for HR-039 Three-Layer Declarative Composable Combat Rotation Architecture.

Covers:
  1. All 6 level tiers (Lv3 / Lv12 / Lv25 / Lv38 / Lv42 / Lv55) auto-composition
     from `action_bar_profile.json` + live `known_spells` unlearned-spell gating.
  2. Layer 3 zone-profile `rotation_overrides` deep-merge across distinct zones
     (Wetlands vs WPL Sorrow Hill vs Tanaris), including `inherits` deep-merge
     and pure/non-mutating behavior.
  3. `FireBlastCombatSkill` Scheme B enforcement (`fire_blast_weave_enabled` &
     `fire_blast_shatter_combo_enabled`).
  4. Dynamic cross-tier level-up recomposition (Lv19->20, Lv35->36, Lv39->40, Lv49->50).
  5. `field_session.py` end-to-end startup + level-up dynamic reload, `PatrolConfig`
     wiring (`action_bar`, `policy_config.combat`, `wand_finisher_config`,
     `counterspell_config`), and JSON-serializable `report['resolved_rotation']` audit.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.config import CombatKiteConfig, resolve_combat_rotation_config as config_resolve_rotation
from wowclient.constants import (
    DEFAULT_ACTION_BAR_PROFILE_PATH,
    SPELL_BLINK,
    SPELL_CONE_OF_COLD,
    SPELL_COUNTERSPELL,
    SPELL_EVOCATION,
    SPELL_FIREBALL,
    SPELL_FIRE_BLAST,
    SPELL_FROSTBOLT,
    SPELL_FROST_ARMOR,
    SPELL_FROST_NOVA,
    SPELL_ICE_BARRIER,
    SPELL_ICY_VEINS,
    SPELL_SUMMON_WATER_ELEMENTAL,
    load_live_counterspell_config,
)
from wowclient.counterspell import CounterspellConfig
from wowclient.field_session import load_field_profile, run_field_session
from wowclient.rotation import CombatContext, build_combat_rotation
from wowclient.rotation_composer import (
    DEFAULT_LEVEL_TIER_PRESETS,
    deep_merge_dicts,
    load_base_rotation_profile,
    resolve_combat_rotation_config,
)
from wowclient.turning import TurnController, get_active_turn_controller, set_active_turn_controller
from wowclient.wand_finisher import WandFinisherConfig


class TestHR039LevelTiersAndKnownSpellsGate(unittest.TestCase):
    """Verify all 6 level tiers (Lv3/12/25/38/42/55) + real-time `known_spells` gating."""

    def setUp(self):
        self.base_profile = load_base_rotation_profile()

    def test_profile_json_declares_all_six_tiers_and_config_reexports_resolver(self):
        self.assertIs(config_resolve_rotation, resolve_combat_rotation_config)
        tiers = self.base_profile.get('level_tier_presets')
        self.assertIsInstance(tiers, dict)
        for expected in ('lv1_4', 'lv5_19', 'lv20_35', 'lv36_39', 'lv40_49', 'lv50_60'):
            self.assertIn(expected, tiers, f'missing tier {expected} in action_bar_profile.json')
            self.assertIn(expected, DEFAULT_LEVEL_TIER_PRESETS)

        cs_live = load_live_counterspell_config()
        self.assertIsInstance(cs_live, CounterspellConfig)
        self.assertTrue(cs_live.enabled)
        self.assertEqual(cs_live.cooldown_s, 24.0)

    def test_tier_lv1_4_disables_wand_icy_veins_ice_barrier_counterspell_shatter(self):
        res = resolve_combat_rotation_config(
            self.base_profile,
            level=3,
            known_spells=[SPELL_FIREBALL, SPELL_FROST_ARMOR],
        )
        self.assertEqual(res['resolved_tier'], 'lv1_4')
        self.assertEqual(
            res['applied_layers'],
            ['layer1_global_baseline', 'layer2_level_tier:lv1_4', 'known_spells_gate'],
        )
        self.assertFalse(res['effective_wand_cfg'].enabled)
        self.assertFalse(res['effective_counterspell_cfg'].enabled)
        self.assertFalse(res['effective_flags']['icy_veins_enabled'])
        self.assertFalse(res['effective_flags']['ice_barrier_enabled'])
        self.assertFalse(res['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res['effective_flags']['fire_blast_weave_enabled'])
        self.assertFalse(res['effective_flags']['prefer_frostbolt'])
        self.assertIn('frostbolt', res['gated_unlearned_spells'])
        self.assertIsNone(res['effective_bar'].icy_veins_key)
        self.assertIsNone(res['effective_bar'].ice_barrier_key)
        self.assertIsNone(res['effective_bar'].counterspell_key)
        self.assertFalse(res['effective_kite_kwargs']['fire_blast_shatter_combo_enabled'])

    def test_tier_lv5_19_enables_two_shot_extension_wand_and_keeps_high_skills_off(self):
        res = resolve_combat_rotation_config(
            self.base_profile,
            level=12,
            known_spells=[SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST, SPELL_FROST_ARMOR],
        )
        self.assertEqual(res['resolved_tier'], 'lv5_19')
        self.assertTrue(res['effective_wand_cfg'].enabled)
        self.assertEqual(res['effective_wand_cfg'].max_shots, 2)
        self.assertEqual(res['effective_wand_cfg'].finish_extension_shots, 2)
        self.assertTrue(res['effective_wand_cfg'].auto_two_shot_threshold)
        self.assertTrue(res['effective_flags']['prefer_frostbolt'])
        self.assertFalse(res['effective_flags']['icy_veins_enabled'])
        self.assertFalse(res['effective_flags']['ice_barrier_enabled'])
        self.assertFalse(res['effective_flags']['counterspell_enabled'])
        self.assertFalse(res['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res['effective_flags']['fire_blast_weave_enabled'])
        self.assertIsNone(res['effective_bar'].icy_veins_key)
        self.assertIsNone(res['effective_bar'].ice_barrier_key)

    def test_tier_lv20_35_unlocks_icy_veins_with_known_spells_gate(self):
        base_known = [SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST, SPELL_BLINK, SPELL_EVOCATION]
        # Before spending Lv20 talent point / learning Icy Veins -> gated off!
        res_unlearned = resolve_combat_rotation_config(
            self.base_profile,
            level=25,
            known_spells=base_known,
        )
        self.assertEqual(res_unlearned['resolved_tier'], 'lv20_35')
        self.assertFalse(res_unlearned['effective_flags']['icy_veins_enabled'])
        self.assertIsNone(res_unlearned['effective_bar'].icy_veins_key)
        self.assertIn('icy_veins', res_unlearned['gated_unlearned_spells'])
        self.assertFalse(res_unlearned['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res_unlearned['effective_flags']['ice_barrier_enabled'])

        # After learning Icy Veins (12472) -> active!
        res_learned = resolve_combat_rotation_config(
            self.base_profile,
            level=25,
            known_spells=base_known + [SPELL_ICY_VEINS],
        )
        self.assertEqual(res_learned['resolved_tier'], 'lv20_35')
        self.assertTrue(res_learned['effective_flags']['icy_veins_enabled'])
        self.assertIsNotNone(res_learned['effective_bar'].icy_veins_key)
        self.assertNotIn('icy_veins', res_learned['gated_unlearned_spells'])
        self.assertTrue(res_learned['effective_wand_cfg'].enabled)
        self.assertFalse(res_learned['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res_learned['effective_flags']['ice_barrier_enabled'])
        self.assertFalse(res_learned['effective_counterspell_cfg'].enabled)

    def test_tier_lv36_39_unlocks_shatter_combo_but_not_ice_barrier(self):
        known = [
            SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST,
            SPELL_BLINK, SPELL_EVOCATION, SPELL_ICY_VEINS, SPELL_CONE_OF_COLD,
        ]
        res = resolve_combat_rotation_config(self.base_profile, level=38, known_spells=known)
        self.assertEqual(res['resolved_tier'], 'lv36_39')
        self.assertTrue(res['effective_flags']['icy_veins_enabled'])
        self.assertTrue(res['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertTrue(res['effective_bar'].fire_blast_shatter_combo_enabled)
        self.assertTrue(res['effective_kite_kwargs']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res['effective_flags']['fire_blast_weave_enabled'])
        self.assertFalse(res['effective_flags']['ice_barrier_enabled'])
        self.assertFalse(res['effective_counterspell_cfg'].enabled)
        self.assertIsNone(res['effective_bar'].ice_barrier_key)

    def test_tier_lv40_49_unlocks_ice_barrier_and_counterspell_with_known_spells_gate(self):
        known_pre_trainer = [
            SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST,
            SPELL_BLINK, SPELL_EVOCATION, SPELL_ICY_VEINS, SPELL_CONE_OF_COLD,
        ]
        # Lv42 arrived but neither Ice Barrier (11426) nor Counterspell (2139) learned yet
        res_gated = resolve_combat_rotation_config(
            self.base_profile, level=42, known_spells=known_pre_trainer,
        )
        self.assertEqual(res_gated['resolved_tier'], 'lv40_49')
        self.assertFalse(res_gated['effective_flags']['ice_barrier_enabled'])
        self.assertFalse(res_gated['effective_counterspell_cfg'].enabled)
        self.assertIsNone(res_gated['effective_bar'].ice_barrier_key)
        self.assertIsNone(res_gated['effective_bar'].counterspell_key)
        self.assertIn('ice_barrier', res_gated['gated_unlearned_spells'])
        self.assertIn('counterspell', res_gated['gated_unlearned_spells'])

        # After learning Ice Barrier (11426) & Counterspell (2139)
        res_full = resolve_combat_rotation_config(
            self.base_profile,
            level=42,
            known_spells=known_pre_trainer + [SPELL_ICE_BARRIER, SPELL_COUNTERSPELL],
        )
        self.assertEqual(res_full['resolved_tier'], 'lv40_49')
        self.assertTrue(res_full['effective_flags']['ice_barrier_enabled'])
        self.assertTrue(res_full['effective_flags']['counterspell_enabled'])
        self.assertTrue(res_full['effective_counterspell_cfg'].enabled)
        self.assertIsNotNone(res_full['effective_bar'].ice_barrier_key)
        self.assertIsNotNone(res_full['effective_bar'].counterspell_key)
        self.assertTrue(res_full['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res_full['effective_flags']['water_elemental_enabled'])
        self.assertFalse(res_full['effective_flags']['deep_winter_enabled'])

    def test_tier_lv50_60_enables_all_high_switches_and_extension_slots(self):
        from wowclient.constants import SPELL_COLD_SNAP, SPELL_ICE_BLOCK
        known_base = [
            SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST,
            SPELL_BLINK, SPELL_EVOCATION, SPELL_ICY_VEINS, SPELL_CONE_OF_COLD,
            SPELL_ICE_BARRIER, SPELL_COUNTERSPELL, SPELL_COLD_SNAP, SPELL_ICE_BLOCK,
        ]
        # Lv50-53 before learning Water Elemental (31687): lv50_60 sets water_elemental_enabled=True,
        # but known_spells gate cleanly disables it and clears water_elemental_key!
        # Brain Freeze instant Fireball is enabled; Ice Block key Shift+4 stays bound while auto-trigger is off.
        res_pre_we = resolve_combat_rotation_config(
            self.base_profile, level=52, known_spells=known_base,
        )
        self.assertEqual(res_pre_we['resolved_tier'], 'lv50_60')
        self.assertTrue(res_pre_we['effective_flags']['icy_veins_enabled'])
        self.assertTrue(res_pre_we['effective_flags']['ice_barrier_enabled'])
        self.assertTrue(res_pre_we['effective_flags']['cold_snap_enabled'])
        self.assertIsNotNone(res_pre_we['effective_bar'].cold_snap_key)
        self.assertTrue(res_pre_we['effective_flags']['counterspell_enabled'])
        self.assertTrue(res_pre_we['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertTrue(res_pre_we['effective_flags']['brain_freeze_fireball_enabled'])
        self.assertTrue(res_pre_we['effective_bar'].brain_freeze_fireball_enabled)
        self.assertFalse(res_pre_we['effective_flags']['water_elemental_enabled'])
        self.assertIsNone(res_pre_we['effective_bar'].water_elemental_key)
        self.assertIn('water_elemental', res_pre_we['gated_unlearned_spells'])
        self.assertFalse(res_pre_we['effective_flags']['ice_block_enabled'])
        self.assertIsNotNone(res_pre_we['effective_bar'].ice_block_key)
        self.assertTrue(res_pre_we['effective_flags']['deep_winter_enabled'])

        # Cold Snap (11958) unlearned -> gated off cleanly
        res_no_cs = resolve_combat_rotation_config(
            self.base_profile, level=55, known_spells=[s for s in known_base if s != SPELL_COLD_SNAP],
        )
        self.assertFalse(res_no_cs['effective_flags']['cold_snap_enabled'])
        self.assertIsNone(res_no_cs['effective_bar'].cold_snap_key)
        self.assertIn('cold_snap', res_no_cs['gated_unlearned_spells'])

        # Lv54+ after learning Summon Water Elemental (31687) -> automatically enabled with Shift+3!
        res_we = resolve_combat_rotation_config(
            self.base_profile,
            level=55,
            known_spells=known_base + [SPELL_SUMMON_WATER_ELEMENTAL],
        )
        self.assertTrue(res_we['effective_flags']['water_elemental_enabled'])
        self.assertTrue(res_we['effective_bar'].water_elemental_enabled)
        self.assertIsNotNone(res_we['effective_bar'].water_elemental_key)
        self.assertNotIn('water_elemental', res_we['gated_unlearned_spells'])

    def test_water_elemental_summon_policy_strict_known_gate_mana_and_180s_cd(self):
        from dataclasses import replace as _dc_rep
        from wowclient.combat_shields import should_summon_water_elemental, try_summon_water_elemental
        from wowclient.constants import load_live_action_bar_config

        bar_off = load_live_action_bar_config()
        bar = _dc_rep(bar_off, water_elemental_enabled=True)
        self.assertIsNotNone(bar.water_elemental_key)

        base_st = dict(
            combat=True, dead=False, target_dead=False, target_attackable=True,
            casting=False, chat_open=False, game_menu=False,
            power=1800, max_power=3000, target_health=1800, target_max_health=2000,
            known_spells=[116, 122, 11426, 11958], error_count=0,
        )
        # Unlearned (31687 missing) -> NEVER presses Shift+3!
        ok, reason = should_summon_water_elemental(base_st, action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'not_learned')

        # Learned (31687 present) but low mana -> rejected
        st_we = dict(base_st, known_spells=base_st['known_spells'] + [31687])
        ok, reason = should_summon_water_elemental(dict(st_we, power=300), action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'low_mana_abs')
        ok, reason = should_summon_water_elemental(dict(st_we, power=900, max_power=3000), action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'low_mana_pct')

        # Single low-HP target (<50%) -> don't waste 180s CD; multi-ADD still summons
        ok, reason = should_summon_water_elemental(dict(st_we, target_health=600, target_max_health=2000), is_multi_add=False, action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'target_low_hp')
        ok, reason = should_summon_water_elemental(dict(st_we, target_health=600, target_max_health=2000), is_multi_add=True, action_bar=bar)
        self.assertTrue(ok)
        self.assertEqual(reason, 'multi_add_summon_water_elemental')

        # Opener summon succeeds and enforces 180s CD
        cds = {}
        sent = []
        now = [200.0]
        res1 = try_summon_water_elemental(
            st_we, action_bar=bar, cooldowns=cds,
            read=lambda: dict(st_we),
            send=lambda key, down: sent.append((key, down)),
            clock=lambda: now[0], sleep=lambda _s: None,
        )
        self.assertTrue(res1['submitted'])
        self.assertTrue(res1['succeeded'])
        self.assertAlmostEqual(cds['water_elemental_ready_at'], 380.0)
        self.assertTrue(len(sent) >= 2)

        # Within 180s CD -> blocked cleanly
        now[0] = 320.0
        res2 = try_summon_water_elemental(
            st_we, action_bar=bar, cooldowns=cds,
            read=lambda: dict(st_we),
            send=lambda key, down: sent.append((key, down)),
            clock=lambda: now[0], sleep=lambda _s: None,
        )
        self.assertFalse(res2['submitted'])
        self.assertEqual(res2['reason'], 'cooldown')

    def test_brain_freeze_fireball_skill_triggers_once_and_enforces_gates_and_anti_spam_cd(self):
        from dataclasses import replace as _dc_rep
        from wowclient.constants import load_live_action_bar_config

        bar = _dc_rep(load_live_action_bar_config(), brain_freeze_fireball_enabled=True)
        rot = build_combat_rotation(bar)
        self.assertIn('brain_freeze_fireball', rot.names())
        bf_mod = rot.get('brain_freeze_fireball')
        self.assertIsNotNone(bf_mod)
        self.assertEqual(bf_mod.spec.key, bar.fireball_key)

        ctx = CombatContext(guid='0xMOB1', start_hp=2000, deadline=999.0, last_target_hp=1500)
        st_proc = dict(
            combat=True, dead=False, casting=False, chat_open=False, game_menu=False,
            target_exists=True, target_dead=False, target_attackable=True,
            target_guid='0xMOB1', target_health=1500, target_max_health=2000,
            spell_range=1, health=1800, max_health=2000, power=0,  # 0 mana still fires!
            brain_freeze=True, gcd_remaining_ms=0,
        )
        # No proc -> does not trigger
        self.assertFalse(bf_mod.can_trigger(dict(st_proc, brain_freeze=False), ctx, 100.0))
        # Out of range -> does not trigger
        self.assertFalse(bf_mod.can_trigger(dict(st_proc, spell_range=0), ctx, 100.0))
        # Low-HP retreat -> does not trigger
        self.assertFalse(bf_mod.can_trigger(dict(st_proc, health=300, max_health=2000), ctx, 100.0))
        # Valid Brain Freeze proc at 0 mana -> triggers!
        self.assertTrue(bf_mod.can_trigger(st_proc, ctx, 100.0))

        now = [100.0]
        calls = []

        def _fake_bf_exec(s, sp):
            calls.append(sp.key)
            return 'succeeded', dict(s, brain_freeze=False, gcd_remaining_ms=0, target_health=1100)

        def _adv_bf_sleep(dt):
            now[0] += dt

        executors = dict(
            clock=lambda: now[0],
            sleep=_adv_bf_sleep,
            read=lambda: dict(st_proc, brain_freeze=False, gcd_remaining_ms=0, target_health=1100),
            running=lambda: True,
            multiple=lambda _s, _g: False,
            below_retreat_health=lambda s: s['health'] * 100 < 30 * s['max_health'],
            can_act=lambda _s: True,
            brain_freeze_fireball=_fake_bf_exec,
        )
        action, after = bf_mod.execute(st_proc, ctx, executors)
        self.assertEqual(action, 'continue')
        self.assertEqual(len(calls), 1)
        self.assertEqual(ctx.skill_counts['brain_freeze_fireball_succeeded'], 1)
        self.assertEqual(ctx.last_target_hp, 1100)

        # Anti-spam cooldown: even if stale telemetry still shows brain_freeze=True 0.3s after cast,
        # must NOT double-fire before brain_freeze_cooldown_s (2.0s)!
        now[0] = 100.3
        self.assertFalse(bf_mod.can_trigger(st_proc, ctx, now[0]))
        now[0] = 103.0
        self.assertTrue(bf_mod.can_trigger(st_proc, ctx, now[0]))

    def test_ice_block_emergency_policy_defaults_off_and_guards_against_statue_stall(self):
        from dataclasses import replace as _dc_rep
        from wowclient.combat_shields import should_use_ice_block, try_emergency_ice_block
        from wowclient.constants import load_live_action_bar_config

        bar_default = load_live_action_bar_config()
        self.assertFalse(bar_default.ice_block_enabled)
        self.assertIsNotNone(bar_default.ice_block_key)

        crit_st = dict(
            combat=True, dead=False, chat_open=False, game_menu=False,
            ice_barrier=False, mana_shield=False, ice_block=False,
            health=200, max_health=2000,  # 10% HP < 15%
            known_spells=[116, 122, 11426, 11958, 45438], error_count=0,
        )
        # Default disabled -> never fires
        ok, reason = should_use_ice_block(crit_st, action_bar=bar_default)
        self.assertFalse(ok)
        self.assertEqual(reason, 'ineligible')

        bar_on = _dc_rep(bar_default, ice_block_enabled=True)
        # HP >= 15% -> rejected
        ok, reason = should_use_ice_block(dict(crit_st, health=400), action_bar=bar_on)
        self.assertFalse(ok)
        self.assertEqual(reason, 'hp_above_critical_threshold')
        # Shield available or can disengage -> rejected
        ok, reason = should_use_ice_block(crit_st, ice_barrier_available=True, action_bar=bar_on)
        self.assertFalse(ok)
        self.assertEqual(reason, 'shield_available')
        ok, reason = should_use_ice_block(crit_st, can_immediate_disengage=True, action_bar=bar_on)
        self.assertFalse(ok)
        self.assertEqual(reason, 'can_disengage')

        # Extreme emergency with all escapes/shields spent -> pops Ice Block AND cancels early after hold window
        now = [500.0]
        sent = []
        cds = {}

        def _adv_sleep(dt):
            now[0] += dt

        res = try_emergency_ice_block(
            crit_st,
            ice_barrier_available=False,
            mana_shield_available=False,
            can_immediate_disengage=False,
            action_bar=bar_on,
            cooldowns=cds,
            read=lambda: dict(crit_st),
            send=lambda key, down: sent.append((key, down)),
            clock=lambda: now[0],
            sleep=_adv_sleep,
        )
        self.assertTrue(res['submitted'])
        self.assertTrue(res['succeeded'])
        self.assertTrue(res['canceled_early'])
        # Cast press (down+up) + early cancel re-tap (down+up) = 4 key events
        self.assertEqual(len(sent), 4)
        self.assertGreaterEqual(cds['ice_block_ready_at'], 800.0)

    def test_cold_snap_emergency_policy_never_wastes_cooldown_and_resets_frost_cds(self):
        from types import SimpleNamespace
        from wowclient.combat_shields import should_use_cold_snap, try_emergency_cold_snap
        from wowclient.constants import load_live_action_bar_config

        bar = load_live_action_bar_config()
        self.assertTrue(bar.cold_snap_enabled)
        self.assertIsNotNone(bar.cold_snap_key)

        base_st = dict(
            combat=True, dead=False, target_dead=False, casting=False,
            chat_open=False, game_menu=False, ice_barrier=False,
            health=1800, max_health=2000, known_spells=[11426, 11958, 122],
        )
        # Healthy single-mob combat: never waste 6.4-8m CD even if both CDs are spent
        ok, reason = should_use_cold_snap(base_st, ice_barrier_on_cd=True, frost_nova_on_cd=True, is_multi_add=False, action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'healthy_combat')

        # Only one CD spent in multi-ADD: still wait until both Ice Barrier & Nova are on CD
        ok, reason = should_use_cold_snap(base_st, ice_barrier_on_cd=True, frost_nova_on_cd=False, is_multi_add=True, action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'cds_not_both_spent')

        # Ice Barrier still active: never waste
        ok, reason = should_use_cold_snap(dict(base_st, ice_barrier=True), ice_barrier_on_cd=True, frost_nova_on_cd=True, is_multi_add=True, action_bar=bar)
        self.assertFalse(ok)
        self.assertEqual(reason, 'barrier_active')

        # Both CDs spent + multi-ADD -> approved!
        ok, reason = should_use_cold_snap(base_st, ice_barrier_on_cd=True, frost_nova_on_cd=True, is_multi_add=True, action_bar=bar)
        self.assertTrue(ok)
        self.assertEqual(reason, 'emergency_multi_add_reset_frost_cds')

        # Both CDs spent + low HP (<55%) -> approved and resets Frost CD trackers!
        low_st = dict(base_st, health=900, max_health=2000, error_count=0)
        t_ib = SimpleNamespace(ready_at=999.0)
        t_fn = SimpleNamespace(ready_at=999.0)
        cds = {'ice_barrier': t_ib, 'frost_nova': t_fn}
        sent = []
        res = try_emergency_cold_snap(
            low_st,
            ice_barrier_on_cd=True,
            frost_nova_on_cd=True,
            is_multi_add=False,
            action_bar=bar,
            cooldowns=cds,
            read=lambda: dict(low_st),
            send=lambda key, down: sent.append((key, down)),
            clock=lambda: 100.0,
            sleep=lambda _s: None,
        )
        self.assertTrue(res['submitted'])
        self.assertTrue(res['succeeded'])
        self.assertEqual(t_ib.ready_at, 0.0)
        self.assertEqual(t_fn.ready_at, 0.0)
        self.assertAlmostEqual(cds['cold_snap_ready_at'], 484.0)
        self.assertTrue(len(sent) >= 2)


class TestHR039ZoneRotationOverridesAndSchemeB(unittest.TestCase):
    """Verify Layer 3 `rotation_overrides` deep-merge and Scheme B combat behavior."""

    def setUp(self):
        self.base_profile = load_base_rotation_profile()
        self.full_known_lv55 = [
            SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST,
            SPELL_BLINK, SPELL_EVOCATION, SPELL_ICY_VEINS, SPELL_CONE_OF_COLD,
            SPELL_ICE_BARRIER, SPELL_COUNTERSPELL, SPELL_SUMMON_WATER_ELEMENTAL,
        ]

    def test_zone_rotation_overrides_deep_merge_across_three_zones_without_code_changes(self):
        # 1. Wetlands: conservative melee-heavy zone, disable counterspell & shatter, custom wand threshold
        wetlands_zone = {
            'name': 'wetlands-custom',
            'zone': 'wetlands',
            'rotation_overrides': {
                'fire_blast_weave_enabled': False,
                'fire_blast_shatter_combo_enabled': False,
                'counterspell_enabled': False,
                'wand_finisher': {
                    'enabled': True,
                    'target_hp_pct_max': 15.0,
                    'max_shots': 2,
                },
            },
        }
        # 2. WPL Sorrow Hill: undead caster/melee dense zone, enable single-target CoC + counterspell + shatter
        wpl_zone = {
            'name': 'wpl-sorrowhill-custom',
            'zone': 'western-plaguelands',
            'rotation_overrides': {
                'fire_blast_weave_enabled': False,
                'fire_blast_shatter_combo_enabled': True,
                'cone_of_cold_single_target_enabled': True,
                'counterspell': {
                    'enabled': True,
                    'max_close_range_yd': 34.0,
                },
                'wand_finisher': {
                    'enabled': True,
                    'finish_extension_shots': 3,
                },
            },
        }
        # 3. Tanaris: high-HP desert zone, opt-in fire_blast_weave + disable wand finish extension
        tanaris_zone = {
            'name': 'tanaris-custom',
            'zone': 'tanaris',
            'rotation_overrides': {
                'fire_blast_weave_enabled': True,
                'fire_blast_shatter_combo_enabled': True,
                'cone_of_cold_single_target_enabled': False,
                'counterspell_enabled': True,
                'wand_finisher': {
                    'enabled': True,
                    'finish_extension_shots': 0,
                },
            },
        }

        base_snapshot = copy.deepcopy(self.base_profile)
        wpl_snapshot = copy.deepcopy(wpl_zone)

        res_wet = resolve_combat_rotation_config(
            self.base_profile, level=42, known_spells=self.full_known_lv55, zone_profile=wetlands_zone,
        )
        res_wpl = resolve_combat_rotation_config(
            self.base_profile, level=55, known_spells=self.full_known_lv55, zone_profile=wpl_zone,
        )
        res_tan = resolve_combat_rotation_config(
            self.base_profile, level=44, known_spells=self.full_known_lv55, zone_profile=tanaris_zone,
        )

        # Purity check: inputs must never be mutated
        self.assertEqual(self.base_profile, base_snapshot)
        self.assertEqual(wpl_zone, wpl_snapshot)

        # Wetlands assertions
        self.assertFalse(res_wet['effective_flags']['fire_blast_weave_enabled'])
        self.assertFalse(res_wet['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertFalse(res_wet['effective_counterspell_cfg'].enabled)
        self.assertIsNone(res_wet['effective_bar'].counterspell_key)
        self.assertEqual(res_wet['effective_wand_cfg'].target_hp_pct_max, 15.0)
        # Unspecified wand_finisher subfields preserved from Layer 1/2 (deep merge!)
        self.assertEqual(res_wet['effective_wand_cfg'].wand_key, 'Shift+1')
        self.assertEqual(res_wet['effective_wand_cfg'].finish_extension_shots, 0)

        # WPL assertions
        self.assertTrue(res_wpl['effective_flags']['cone_of_cold_single_target_enabled'])
        self.assertTrue(res_wpl['effective_bar'].cone_of_cold_single_target_enabled)
        self.assertTrue(res_wpl['effective_counterspell_cfg'].enabled)
        self.assertEqual(res_wpl['effective_counterspell_cfg'].max_close_range_yd, 34.0)
        self.assertEqual(res_wpl['effective_counterspell_cfg'].cooldown_s, 24.0)
        self.assertEqual(res_wpl['effective_wand_cfg'].finish_extension_shots, 3)
        self.assertEqual(res_wpl['effective_wand_cfg'].max_shots, 3)
        self.assertIn('layer3_zone_profile:wpl-sorrowhill-custom', res_wpl['applied_layers'])

        # Tanaris assertions
        self.assertTrue(res_tan['effective_flags']['fire_blast_weave_enabled'])
        self.assertTrue(res_tan['effective_bar'].fire_blast_weave_enabled)
        self.assertTrue(res_tan['effective_kite_kwargs']['fire_blast_weave_enabled'])
        self.assertEqual(res_tan['effective_wand_cfg'].finish_extension_shots, 0)
        self.assertTrue(res_tan['effective_wand_cfg'].enabled)

        # CombatKiteConfig accepts effective_kite_kwargs cleanly
        kite_tan = CombatKiteConfig(**res_tan['effective_kite_kwargs'])
        self.assertTrue(kite_tan.fire_blast_weave_enabled)
        self.assertTrue(kite_tan.fire_blast_shatter_combo_enabled)

    def test_real_field_sessions_v1_profiles_load_rotation_overrides_and_inherit_cleanly(self):
        for name in ('wetlands-greenbelt', 'tanaris-40-43', 'wpl-sorrowhill2', 'wpl-sorrowhill-road'):
            prof = load_field_profile(name)
            self.assertIsInstance(prof.get('rotation_overrides'), dict, f'{name} missing rotation_overrides')
            res = resolve_combat_rotation_config(
                self.base_profile,
                level=52 if 'wpl' in name else (42 if 'tanaris' in name else 25),
                known_spells=self.full_known_lv55,
                zone_profile=prof,
            )
            self.assertFalse(res['effective_bar'].fire_blast_weave_enabled, name)
            self.assertTrue(res['effective_wand_cfg'].enabled, name)
            self.assertEqual(res['effective_wand_cfg'].max_shots, 2, name)
            self.assertEqual(res['effective_wand_cfg'].finish_extension_shots, 2, name)

    def test_fire_blast_shatter_combo_flag_gates_rotation_skill_module(self):
        # Lv25 (shatter_combo disabled) vs Lv38 (shatter_combo enabled)
        res_lv25 = resolve_combat_rotation_config(
            self.base_profile, level=25, known_spells=self.full_known_lv55,
        )
        res_lv38 = resolve_combat_rotation_config(
            self.base_profile, level=38, known_spells=self.full_known_lv55,
        )
        rot_lv25 = build_combat_rotation(res_lv25['effective_bar'])
        rot_lv38 = build_combat_rotation(res_lv38['effective_bar'])
        fb_lv25 = rot_lv25.get('fire_blast')
        fb_lv38 = rot_lv38.get('fire_blast')

        frozen_mid_hp_state = {
            'combat': True,
            'dead': False,
            'casting': False,
            'chat_open': False,
            'game_menu': False,
            'power': 800,
            'level': 38,
            'target_guid': '0xF130001234000001',
            'target_dead': False,
            'target_health': 700,
            'target_max_health': 1200,
            'target_frozen': True,
            'fingers_of_frost': False,
            'fire_blast_in_range': True,
            'fire_blast_range_telemetry': True,
            'known_spells': self.full_known_lv55,
        }
        ctx = CombatContext(guid='0xF130001234000001', start_hp=1000, deadline=100.0)
        ctx.casts.append({'spell': 'frostbolt', 'result': 'started'})

        self.assertIsNone(fb_lv25.trigger_mode(frozen_mid_hp_state, ctx, 10.0))
        self.assertEqual(fb_lv38.trigger_mode(frozen_mid_hp_state, ctx, 10.0), 'shatter_combo')


class TestHR039DynamicLevelUpAndFieldSessionIntegration(unittest.TestCase):
    """Verify dynamic cross-tier level-up recomposition and `field_session.py` wiring/audit."""

    def test_cross_tier_level_up_recomputation_lv19_to_20_and_lv39_to_40(self):
        base = load_base_rotation_profile()
        known_19 = [SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST]
        known_20 = known_19 + [SPELL_BLINK, SPELL_EVOCATION, SPELL_ICY_VEINS]
        r19 = resolve_combat_rotation_config(base, level=19, known_spells=known_19)
        r20 = resolve_combat_rotation_config(base, level=20, known_spells=known_20)
        self.assertEqual(r19['resolved_tier'], 'lv5_19')
        self.assertFalse(r19['effective_flags']['icy_veins_enabled'])
        self.assertEqual(r20['resolved_tier'], 'lv20_35')
        self.assertTrue(r20['effective_flags']['icy_veins_enabled'])
        self.assertIsNotNone(r20['effective_bar'].icy_veins_key)

        known_39 = known_20 + [SPELL_CONE_OF_COLD, SPELL_COUNTERSPELL]
        known_40 = known_39 + [SPELL_ICE_BARRIER]
        r39 = resolve_combat_rotation_config(base, level=39, known_spells=known_39)
        r40 = resolve_combat_rotation_config(base, level=40, known_spells=known_40)
        self.assertEqual(r39['resolved_tier'], 'lv36_39')
        self.assertFalse(r39['effective_flags']['ice_barrier_enabled'])
        self.assertFalse(r39['effective_counterspell_cfg'].enabled)
        self.assertTrue(r39['effective_flags']['fire_blast_shatter_combo_enabled'])
        self.assertEqual(r40['resolved_tier'], 'lv40_49')
        self.assertTrue(r40['effective_flags']['ice_barrier_enabled'])
        self.assertTrue(r40['effective_counterspell_cfg'].enabled)
        self.assertIsNotNone(r40['effective_bar'].ice_barrier_key)
        self.assertIsNotNone(r40['effective_bar'].counterspell_key)

    def test_run_field_session_composes_on_startup_and_reloads_on_level_up_cross_tier(self):
        prof = copy.deepcopy(load_field_profile('tanaris-40-43'))
        prof['rotation_overrides'] = {
            'fire_blast_weave_enabled': False,
            'fire_blast_shatter_combo_enabled': True,
            'wand_finisher': {'enabled': True, 'max_shots': 2, 'finish_extension_shots': 2},
        }
        wp0 = prof['points'][0]

        known_lv39 = [
            SPELL_FIREBALL, SPELL_FROSTBOLT, SPELL_FROST_NOVA, SPELL_FIRE_BLAST,
            SPELL_FROST_ARMOR, 1459, 1463,
            SPELL_BLINK, SPELL_EVOCATION, SPELL_ICY_VEINS, SPELL_CONE_OF_COLD,
            SPELL_COUNTERSPELL,
        ]
        known_lv40 = known_lv39 + [SPELL_ICE_BARRIER]

        init_state = {
            'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': prof['zone_hash'], 'map_id': 1, 'dead': False, 'combat': False,
            'health': 1400, 'max_health': 1400, 'mana': 2200, 'max_mana': 2200,
            'power': 2200, 'max_power': 2200, 'level': 39, 'known_spells': known_lv39,
            'enemy_nameplates_on': True, 'nameplate_cvar_telemetry': True,
            'extra_buff_telemetry': True, 'has_unspent_talents': False,
            'spell_bits': 0x00FF,
            'chat_open': False, 'game_menu': False,
        }
        after_level_up_state = dict(
            init_state,
            level=40,
            max_health=1500,
            health=1500,
            known_spells=known_lv40,
        )
        cur_frame = [init_state]

        tick = [100.0]

        def _clock():
            return tick[0]

        rt = SimpleNamespace(
            running=True,
            clock=_clock,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(cur_frame[0]),
            read=lambda **_kw: dict(cur_frame[0]),
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='hr039_levelup_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.estimate_ground_z.return_value = 10.0

        captured_cfgs = []

        def spy_patrol(_rt, cfg, **_kw):
            captured_cfgs.append(cfg)
            if len(captured_cfgs) == 1:
                # Slice 1 ends with player leveling up Lv39 -> Lv40 and triggers a retry slice
                cur_frame[0] = after_level_up_state
                return {'result': 'retreat_reattach_required', 'final': dict(after_level_up_state)}
            return {'result': 'max_laps_complete', 'final': dict(after_level_up_state)}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.run_patrol', side_effect=spy_patrol), \
                 mock.patch(
                     'wowclient.field_session.ensure_safe_finish',
                     return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}},
                 ):
                rep = run_field_session(
                    rt, prof, budget_s=120.0, max_laps=2, after='guard',
                    navigator=nav, expected_max_health=1400, baseline_store_path=None,
                )

            self.assertEqual(rep['task_result'], 'max_laps_complete')
            self.assertEqual(len(captured_cfgs), 2)

            # Slice 1 (Lv39 -> lv36_39): Ice Barrier & Counterspell OFF, Shatter ON, Wand ON
            cfg1 = captured_cfgs[0]
            self.assertIsNone(cfg1.action_bar.ice_barrier_key)
            self.assertIsNone(cfg1.action_bar.counterspell_key)
            self.assertFalse(cfg1.counterspell_config.enabled)
            self.assertTrue(cfg1.action_bar.fire_blast_shatter_combo_enabled)
            self.assertTrue(cfg1.policy_config.combat.fire_blast_shatter_combo_enabled)
            self.assertFalse(cfg1.policy_config.combat.fire_blast_weave_enabled)
            self.assertTrue(cfg1.wand_finisher_config.enabled)

            # Slice 2 (Lv40 -> lv40_49 after level_up): Ice Barrier & Counterspell dynamically ON!
            cfg2 = captured_cfgs[1]
            self.assertIsNotNone(cfg2.action_bar.ice_barrier_key)
            self.assertIsNotNone(cfg2.action_bar.counterspell_key)
            self.assertTrue(cfg2.counterspell_config.enabled)
            self.assertTrue(cfg2.action_bar.fire_blast_shatter_combo_enabled)
            self.assertTrue(cfg2.wand_finisher_config.enabled)

            # Audit trail in report['resolved_rotation'] & report['resolved_rotation_events']
            resolved_summary = rep.get('resolved_rotation')
            self.assertIsInstance(resolved_summary, dict)
            self.assertEqual(resolved_summary['resolved_tier'], 'lv40_49')
            self.assertEqual(resolved_summary['level'], 40)
            self.assertTrue(resolved_summary['flags']['ice_barrier_enabled'])
            self.assertTrue(resolved_summary['flags']['counterspell_enabled'])
            # Must be cleanly JSON-serializable for report receipts
            json.dumps(resolved_summary)

            events = rep.get('resolved_rotation_events') or []
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['reason'], 'level_up')
            self.assertEqual(events[0]['level'], 40)
            self.assertEqual(events[0]['resolved_tier'], 'lv40_49')
        finally:
            set_active_turn_controller(prev_ctrl)


if __name__ == '__main__':
    unittest.main()
