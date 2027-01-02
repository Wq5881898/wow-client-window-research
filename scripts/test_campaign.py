"""Unit tests for Stage R4-F: declarative 1-60 Alliance Campaign orchestrator."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import (
    CampaignConfig,
    HUMAN_MAGE_DUSKWOOD_BANDS,
    build_lv30_darkshire_to_nesingwary_plan,
    evaluate_optional_riding_milestone,
    evaluate_zone_transition_alignment,
    load_campaign_stages,
    plan_next_campaign_action,
    plan_next_step,
    resolve_duskwood_field_profile,
    resolve_stage_for_level,
    run_campaign_step,
)
from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
)
from wowclient.town_service import FlightUnlockTracker
from wowclient.zone_registry import get_zone_spec


class TestCampaignOrchestrator(unittest.TestCase):
    def test_completes_at_target_level_60(self):
        d = plan_next_campaign_action(
            {'level': 60, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 20},
            CampaignConfig(target_level=60),
        )
        self.assertEqual(d.action, 'complete')

    def test_triggers_town_service_and_picks_continent_trainer_for_even_level(self):
        d = plan_next_campaign_action(
            {'level': 58, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'bag_items': 76},
            CampaignConfig(target_level=60),
            last_trained_level=56,
        )
        self.assertEqual(d.action, 'town_service')
        self.assertEqual(d.target_hub_key, 'ironforge')
        step_names = [s['step'] for s in d.town_plan['steps']]
        self.assertIn('vendor_sell_repair', step_names)
        self.assertIn('train_mage', step_names)

        # On Kalimdor (Lv58 Winterspring), even-level trainer hub switches to Theramore.
        d_kal = plan_next_campaign_action(
            {'level': 58, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=56,
        )
        self.assertEqual(d_kal.action, 'town_service')
        self.assertEqual(d_kal.target_hub_key, 'theramore')

    def test_plans_travel_with_flight_graph_when_zone_mismatches(self):
        d = plan_next_campaign_action(
            {'level': 59, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=58,
            current_flight_hub_key='chillwind_camp',
        )
        self.assertEqual(d.action, 'travel_to_zone')
        self.assertEqual(d.target_zone.key, 'winterspring')
        self.assertIsNotNone(d.flight_plan)
        self.assertTrue(d.flight_plan['requires_boat'])

    def test_grinds_modern_field_profile_when_ready_in_target_zone(self):
        d58 = plan_next_campaign_action(
            {'level': 58, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 30, 'min_durability_pct': 92.0},
            CampaignConfig(target_level=60),
            last_trained_level=58,
        )
        self.assertEqual(d58.action, 'grind')
        self.assertEqual(d58.target_zone.key, 'winterspring')
        self.assertEqual(d58.field_profile, 'winterspring-fs-1')

        d = plan_next_campaign_action(
            {'level': 59, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 30, 'min_durability_pct': 92.0},
            CampaignConfig(target_level=60),
            last_trained_level=58,
        )
        self.assertEqual(d.action, 'grind')
        self.assertEqual(d.target_zone.key, 'winterspring')
        self.assertEqual(d.field_profile, 'winterspring-fs-58')

    def test_run_campaign_step_dispatches_handler(self):
        called = []

        def grind_handler(dec):
            called.append(dec.field_profile)
            return {'ok': True}

        out = run_campaign_step(
            {'level': 59, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 30},
            {'grind': grind_handler},
            last_trained_level=58,
        )
        self.assertTrue(out['ok'])
        self.assertEqual(called, ['winterspring-fs-58'])

    def test_milestone_mail_gear_routes_to_stormwind_or_gadgetzan(self):
        # Eastern Kingdoms Lv20 milestone (needs train + mail) -> Stormwind (has both!).
        d_ek = plan_next_campaign_action(
            {'level': 20, 'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=18,
            last_mail_level=10,
        )
        self.assertEqual(d_ek.action, 'town_service')
        self.assertEqual(d_ek.target_hub_key, 'stormwind')
        steps = [s['step'] for s in d_ek.town_plan['steps']]
        self.assertIn('train_mage', steps)
        self.assertIn('mailbox_loot_equip', steps)
        mail_step = next(s for s in d_ek.town_plan['steps'] if s['step'] == 'mailbox_loot_equip')
        self.assertEqual(mail_step['mail_subject_filter'], '20')
        self.assertTrue(mail_step['loot_all_matching'])

        # Kalimdor Lv40 milestone (already trained at 40) -> Gadgetzan (has mailbox).
        d_kal = plan_next_campaign_action(
            {'level': 40, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=40,
            last_mail_level=30,
        )
        self.assertEqual(d_kal.action, 'town_service')
        self.assertEqual(d_kal.target_hub_key, 'gadgetzan')
        k_steps = [s['step'] for s in d_kal.town_plan['steps']]
        self.assertIn('mailbox_loot_equip', k_steps)

    def test_hr025_defers_zone_transition_before_even_training_level_when_current_zone_viable(self):
        # Human Alliance mainline: Lv19 in Westfall (viable 10-20) MUST finish Lv20 before moving to Duskwood!
        d_lv19 = plan_next_campaign_action(
            {'level': 19, 'zone_hash': HASH_ZONE_WESTFALL, 'bag_items': 20, 'xp_pct': 77.0},
            CampaignConfig(target_level=60),
            last_trained_level=18,
            last_mail_level=10,
        )
        self.assertEqual(d_lv19.action, 'grind')
        self.assertEqual(d_lv19.target_zone.key, 'westfall')
        self.assertIn('hr025_finish_even_level_before_transition', d_lv19.reason)
        self.assertIn('lv19->20', d_lv19.reason)

        # Zero viable mobs (±2 band) allows immediate transition to Duskwood.
        d_zero_mobs_wf = plan_next_campaign_action(
            {'level': 19, 'zone_hash': HASH_ZONE_WESTFALL, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=18,
            last_mail_level=10,
            current_zone_viable_mobs=0,
        )
        self.assertEqual(d_zero_mobs_wf.action, 'travel_to_zone')
        self.assertEqual(d_zero_mobs_wf.target_zone.key, 'duskwood')

        # Generic Wetlands mode (prefer_duskwood_20_30=False): Lv23 in Duskwood defers until Lv24!
        legacy_cfg = CampaignConfig(target_level=60, prefer_duskwood_20_30=False)
        d_lv23 = plan_next_campaign_action(
            {'level': 23, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20, 'xp_pct': 77.0},
            legacy_cfg,
            last_trained_level=22,
            last_mail_level=20,
        )
        self.assertEqual(d_lv23.action, 'grind')
        self.assertEqual(d_lv23.target_zone.key, 'duskwood')
        self.assertEqual(d_lv23.field_profile, 'duskwood-21-25')
        self.assertIn('hr025_finish_even_level_before_transition', d_lv23.reason)
        self.assertIn('lv23->24', d_lv23.reason)

        # Direct helper check: Lv23 with zero viable mobs (±2 band) allows immediate transition.
        d_zero_mobs = plan_next_campaign_action(
            {'level': 23, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            legacy_cfg,
            last_trained_level=22,
            last_mail_level=20,
            current_zone_viable_mobs=0,
        )
        self.assertEqual(d_zero_mobs.action, 'travel_to_zone')
        self.assertEqual(d_zero_mobs.target_zone.key, 'wetlands')

        # Exhausted ±2 mob band (e.g. only Lv18-20 mobs left at Lv23 -> max 20 < 23-2) allows transition.
        align_exhausted = evaluate_zone_transition_alignment(
            level=23,
            current_zone=get_zone_spec('duskwood'),
            target_zone=get_zone_spec('wetlands'),
            current_zone_mob_levels=(18, 20),
        )
        self.assertTrue(align_exhausted['allow_transition'])
        self.assertEqual(align_exhausted['reason'], 'current_zone_mob_band_exhausted')

        # Once Lv24 is reached in Duskwood (legacy mode, untrained at 24): piggyback train Lv24 spells first!
        d_lv24_untrained = plan_next_campaign_action(
            {'level': 24, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            legacy_cfg,
            last_trained_level=22,
            last_mail_level=20,
        )
        self.assertEqual(d_lv24_untrained.action, 'town_service')
        self.assertIn('piggyback_train:24', d_lv24_untrained.reason)

        # After Lv24 spells are trained -> cleanly transitions to Wetlands in legacy mode!
        d_lv24_trained = plan_next_campaign_action(
            {'level': 24, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            legacy_cfg,
            last_trained_level=24,
            last_mail_level=20,
        )
        self.assertEqual(d_lv24_trained.action, 'travel_to_zone')
        self.assertEqual(d_lv24_trained.target_zone.key, 'wetlands')

    def test_hr026_forces_local_flight_master_unlock_first_on_new_zone_before_grinding_or_moving(self):
        tracker = FlightUnlockTracker(['stormwind', 'ironforge'])

        # Entering Duskwood (Darkshire FM not unlocked): MUST unlock Darkshire FM #1 before grinding!
        d_dw = plan_next_campaign_action(
            {'level': 25, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_dw.action, 'town_service')
        self.assertEqual(d_dw.reason, 'hr026_unlock_flight_first:darkshire')
        self.assertEqual(d_dw.target_hub_key, 'darkshire')
        self.assertEqual(len(d_dw.town_plan['steps']), 1)
        fm_step = d_dw.town_plan['steps'][0]
        self.assertEqual(fm_step['step'], 'unlock_flight')
        self.assertEqual(fm_step['flight_master_key'], 'darkshire')
        self.assertTrue(fm_step['mandatory'])
        self.assertTrue(fm_step['halt_on_failure'])

        # Even if training at Ironforge is due at Lv26, unlock local Darkshire FM FIRST before leaving!
        d_dw_lv26 = plan_next_campaign_action(
            {'level': 26, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_dw_lv26.action, 'town_service')
        self.assertEqual(d_dw_lv26.target_hub_key, 'darkshire')
        self.assertEqual(d_dw_lv26.town_plan['steps'][0]['step'], 'unlock_flight')

        # Once Darkshire FM is unlocked -> proceeds directly to grinding duskwood-28-30!
        tracker.mark_unlocked('darkshire')
        d_dw_ready = plan_next_campaign_action(
            {'level': 25, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_dw_ready.action, 'grind')
        self.assertEqual(d_dw_ready.target_zone.key, 'duskwood')
        self.assertEqual(d_dw_ready.field_profile, 'duskwood-28-30')

        # Entering Stranglethorn Vale at Lv30 (Rebel Camp Nizzle not unlocked): MUST unlock rebel_camp #1!
        d_stv = plan_next_campaign_action(
            {'level': 30, 'zone_hash': HASH_ZONE_STRANGLETHORN, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=30,
            last_mail_level=30,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_stv.action, 'town_service')
        self.assertEqual(d_stv.reason, 'hr026_unlock_flight_first:rebel_camp')
        self.assertEqual(d_stv.target_hub_key, 'rebel_camp')
        self.assertEqual(d_stv.town_plan['steps'][0]['flight_master_key'], 'rebel_camp')

        # Legacy Wetlands opt-in (prefer_duskwood_20_30=False) still enforces Menethil FM unlock first.
        d_wet = plan_next_campaign_action(
            {'level': 25, 'zone_hash': HASH_ZONE_WETLANDS, 'bag_items': 20},
            CampaignConfig(target_level=60, prefer_duskwood_20_30=False),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_wet.action, 'town_service')
        self.assertEqual(d_wet.reason, 'hr026_unlock_flight_first:menethil')
        self.assertEqual(d_wet.target_hub_key, 'menethil')

        # Elwynn Forest (Goldshire) has no local Flight Master -> NOT blocked!
        d_elwynn = plan_next_campaign_action(
            {'level': 5, 'zone_hash': HASH_ZONE_ELWYNN_FOREST, 'bag_items': 10},
            CampaignConfig(target_level=60),
            last_trained_level=4,
            unlocked_flights=FlightUnlockTracker(),
        )
        self.assertEqual(d_elwynn.action, 'grind')
        self.assertEqual(d_elwynn.target_zone.key, 'elwynn-forest')

    def test_human_mage_lv20_30_duskwood_mainline_and_lv30_stv_handoff(self):
        self.assertGreaterEqual(len(HUMAN_MAGE_DUSKWOOD_BANDS), 4)
        expected_profiles = {
            19: 'duskwood-18-21',
            20: 'duskwood-18-21',
            21: 'duskwood-21-25',
            22: 'duskwood-21-25',
            23: 'duskwood-21-25',
            24: 'duskwood-28-30',
            25: 'duskwood-28-30',
            26: 'duskwood-28-30',
            27: 'duskwood-28-30-p28',
            28: 'duskwood-28-29',
            29: 'duskwood-28-29',
        }
        tracker = FlightUnlockTracker(['stormwind', 'darkshire'])
        for lv, expected_prof in expected_profiles.items():
            self.assertEqual(resolve_duskwood_field_profile(lv), expected_prof, f'lv{lv}')
            dec = plan_next_campaign_action(
                {'level': lv, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20, 'min_durability_pct': 95.0},
                CampaignConfig(target_level=60),
                last_trained_level=lv,
                last_mail_level=20,
                unlocked_flights=tracker,
            )
            self.assertEqual(dec.action, 'grind', f'lv{lv}: {dec}')
            self.assertEqual(dec.target_zone.key, 'duskwood', f'lv{lv}')
            self.assertEqual(dec.field_profile, expected_prof, f'lv{lv}')

        # At Lv30 in Duskwood (untrained & mail not looted): Stormwind train + Lv30 mail milestone!
        d_lv30_town = plan_next_campaign_action(
            {'level': 30, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=28,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_lv30_town.action, 'town_service')
        self.assertEqual(d_lv30_town.target_hub_key, 'stormwind')
        steps = [s['step'] for s in d_lv30_town.town_plan['steps']]
        self.assertIn('train_mage', steps)
        self.assertIn('mailbox_loot_equip', steps)

        # Once Lv30 spells trained & mail looted -> transition cleanly to Stranglethorn (Rebel Camp)!
        d_lv30_go = plan_next_campaign_action(
            {'level': 30, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=30,
            last_mail_level=30,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_lv30_go.action, 'travel_to_zone')
        self.assertEqual(d_lv30_go.target_zone.key, 'stranglethorn')
        self.assertEqual(d_lv30_go.target_hub_key, 'rebel_camp')

        # Canonical Lv30 overland/swim handoff plan check
        handoff = build_lv30_darkshire_to_nesingwary_plan()
        self.assertEqual(handoff['milestone_level'], 30)
        self.assertEqual(
            [s['step'] for s in handoff['steps']],
            ['train_and_mail_stormwind', 'fly', 'walk_route', 'unlock_flight', 'walk_route'],
        )
        self.assertEqual(handoff['steps'][2]['route'], 'darkshire-rebel-camp')
        self.assertEqual(handoff['steps'][3]['flight_master_key'], 'rebel_camp')
        self.assertEqual(handoff['steps'][4]['route'], 'rebel-camp-nesingwary')
        self.assertTrue(handoff['steps'][4]['includes_swim'])

    def test_campaign_stages_ssot_covers_every_level_1_to_60_and_resolves_profiles(self):
        from wowclient.field_session import FIELD_PROFILES
        from wowclient.zone_registry import load_zone_registry

        idx = load_campaign_stages(force_reload=True)
        self.assertEqual(idx.schema_version, 1)
        self.assertEqual(idx.campaign_id, 'alliance_human_mage_1_60')

        # zones_v2.json cleaned of stale legacy_backport_pending / field_profile=null
        zones = load_zone_registry(force_reload=True)
        self.assertEqual(zones['elwynn-forest'].tier, 'modern_field_session')
        self.assertEqual(zones['elwynn-forest'].field_profile, 'elwynn-fs')
        self.assertEqual(zones['stranglethorn'].tier, 'modern_field_session')
        self.assertEqual(zones['stranglethorn'].field_profile, 'stv-nesingwary-30-32')

        # Lv1..3 cleanly resolves to the offline-verified Northshire starter loop (zero-null Lv1->60 coverage)
        for lv in (1, 2, 3):
            stage = resolve_stage_for_level(lv)
            self.assertIsNotNone(stage, f'lv{lv}')
            self.assertEqual(stage.stage_id, 'elwynn_northshire_01_04')
            self.assertEqual(stage.zone_key, 'elwynn-forest')
            self.assertEqual(stage.field_profile, 'elwynn-northshire-1-4')
            self.assertIn(stage.field_profile, FIELD_PROFILES)
            self.assertEqual(stage.status, 'verified_offline')

            dec = plan_next_step(
                {'level': lv, 'zone_hash': HASH_ZONE_ELWYNN_FOREST, 'bag_items': 10, 'min_durability_pct': 100.0},
                CampaignConfig(target_level=60),
                last_trained_level=lv,
                last_mail_level=0,
            )
            self.assertEqual(dec.action, 'grind', f'lv{lv}: {dec}')
            self.assertEqual(dec.target_zone.key, 'elwynn-forest', f'lv{lv}')
            self.assertEqual(dec.stage_status, 'verified_offline', f'lv{lv}')
            self.assertEqual(dec.stage_id, 'elwynn_northshire_01_04', f'lv{lv}')
            self.assertEqual(dec.field_profile, 'elwynn-northshire-1-4', f'lv{lv}')

        # Every integer level 1..60 resolves to a real non-null field_profile (100% zero-null coverage, zero Wetlands detour)
        all_unlocked = FlightUnlockTracker([
            'stormwind', 'sentinel_hill', 'darkshire', 'rebel_camp',
            'theramore', 'gadgetzan', 'chillwind_camp', 'everlook',
        ])
        for lv in range(1, 61):
            stage = resolve_stage_for_level(lv)
            self.assertIsNotNone(stage, f'missing stage for lv{lv}')
            expected_status = 'verified_offline' if lv <= 3 else 'verified'
            self.assertEqual(stage.status, expected_status, f'lv{lv}: {stage}')
            self.assertIsNotNone(stage.field_profile, f'lv{lv} field_profile must not be None')
            self.assertIn(stage.field_profile, FIELD_PROFILES, f'lv{lv}: {stage.field_profile}')
            self.assertNotEqual(stage.zone_key, 'wetlands', f'lv{lv} must not detour through wetlands')

            zspec = get_zone_spec(stage.zone_key)
            dec = plan_next_campaign_action(
                {'level': lv, 'zone_hash': zspec.zone_hash, 'bag_items': 20, 'min_durability_pct': 95.0},
                CampaignConfig(target_level=61),
                last_trained_level=lv,
                last_mail_level=lv,
                unlocked_flights=all_unlocked,
            )
            self.assertEqual(dec.action, 'grind', f'lv{lv}: {dec}')
            self.assertEqual(dec.target_zone.key, stage.zone_key, f'lv{lv}')
            self.assertEqual(dec.field_profile, stage.field_profile, f'lv{lv}')
            self.assertEqual(dec.stage_id, stage.stage_id, f'lv{lv}')
            self.assertEqual(dec.stage_status, expected_status, f'lv{lv}')

        # Spot-check key multi-band transitions across all zones
        key_checks = {
            1: ('elwynn-forest', 'elwynn-northshire-1-4'),
            3: ('elwynn-forest', 'elwynn-northshire-1-4'),
            4: ('elwynn-forest', 'elwynn-fs'),
            9: ('elwynn-forest', 'elwynn-fs'),
            10: ('westfall', 'westfall-10-15'),
            15: ('westfall', 'westfall-15-19'),
            19: ('duskwood', 'duskwood-18-21'),
            27: ('duskwood', 'duskwood-28-30-p28'),
            30: ('stranglethorn', 'stv-nesingwary-30-32'),
            32: ('stranglethorn', 'stv-nesingwary-32-34-new'),
            34: ('stranglethorn', 'stv-nesingwary-34-36'),
            36: ('dustwallow', 'dustwallow-36-38'),
            39: ('dustwallow', 'dustwallow-39-41-ooze'),
            41: ('dustwallow', 'dustwallow-39-41-ooze'),
            42: ('tanaris', 'tanaris-40-43-loop2'),
            44: ('tanaris', 'tanaris-43-46'),
            47: ('tanaris', 'tanaris-47-49'),
            50: ('tanaris', 'tanaris-47-49'),
            51: ('western-plaguelands', 'wpl-sorrowhill3'),
            53: ('western-plaguelands', 'wpl-sorrowhill3'),
            54: ('western-plaguelands', 'wpl-54-56-new2'),
            56: ('winterspring', 'winterspring-fs-1'),
            58: ('winterspring', 'winterspring-fs-1'),
            59: ('winterspring', 'winterspring-fs-58'),
            60: ('winterspring', 'winterspring-fs-58'),
        }
        for lv, (exp_zone, exp_prof) in key_checks.items():
            st = resolve_stage_for_level(lv)
            self.assertEqual((st.zone_key, st.field_profile), (exp_zone, exp_prof), f'lv{lv}')

    def test_optional_riding_milestones_are_non_blocking_when_gold_insufficient(self):
        idx = load_campaign_stages()
        self.assertEqual(len(idx.optional_riding_milestones), 2)
        self.assertFalse(idx.optional_riding_milestones[0].required)
        self.assertFalse(idx.optional_riding_milestones[1].required)

        # Below Lv20 -> no riding milestone due
        self.assertIsNone(evaluate_optional_riding_milestone(19, copper=100000))

        # Lv20 with insufficient gold -> explicitly skipped, non-blocking, grinding continues!
        adv20_low = evaluate_optional_riding_milestone(20, copper=12000)
        self.assertEqual(adv20_low['status'], 'skipped_insufficient_gold')
        self.assertEqual(adv20_low['skill'], 'apprentice_riding')
        self.assertFalse(adv20_low['required'])
        self.assertFalse(adv20_low['blocking'])

        dec20 = plan_next_campaign_action(
            {
                'level': 20,
                'zone_hash': HASH_ZONE_DUSKWOOD,
                'bag_items': 20,
                'min_durability_pct': 95.0,
                'copper': 12000,
            },
            CampaignConfig(target_level=60),
            last_trained_level=20,
            last_mail_level=20,
            unlocked_flights=FlightUnlockTracker(['stormwind', 'darkshire']),
        )
        self.assertEqual(dec20.action, 'grind')
        self.assertEqual(dec20.field_profile, 'duskwood-18-21')
        self.assertEqual(dec20.optional_riding['status'], 'skipped_insufficient_gold')
        self.assertFalse(dec20.optional_riding['blocking'])

        # Lv20 with enough gold -> eligible, still non-blocking; learned -> None
        adv20_ok = evaluate_optional_riding_milestone(20, copper=50000)
        self.assertEqual(adv20_ok['status'], 'eligible')
        self.assertFalse(adv20_ok['blocking'])
        self.assertIsNone(
            evaluate_optional_riding_milestone(20, copper=50000, learned_riding_skills=['apprentice_riding'])
        )

        # Lv40 with insufficient gold (< 600000 copper) -> skipped cleanly, never blocks grinding!
        dec40 = plan_next_campaign_action(
            {
                'level': 40,
                'zone_hash': get_zone_spec('dustwallow').zone_hash,
                'bag_items': 20,
                'min_durability_pct': 95.0,
                'copper': 250000,
            },
            CampaignConfig(target_level=60),
            last_trained_level=40,
            last_mail_level=40,
            unlocked_flights=FlightUnlockTracker(['theramore']),
        )
        self.assertEqual(dec40.action, 'grind')
        self.assertEqual(dec40.field_profile, 'dustwallow-39-41-ooze')
        self.assertEqual(dec40.optional_riding['status'], 'skipped_insufficient_gold')
        self.assertEqual(dec40.optional_riding['skill'], 'journeyman_riding')
        self.assertFalse(dec40.optional_riding['blocking'])

        adv40_ok = evaluate_optional_riding_milestone(40, copper=600000)
        self.assertEqual(adv40_ok['status'], 'eligible')
        self.assertEqual(adv40_ok['skill'], 'journeyman_riding')

    def test_campaign_plan_cli_resolves_lv2_pending_and_lv4_to_60_profiles(self):
        import contextlib
        import io
        import json
        from types import SimpleNamespace
        from wowclient.cli import cmd_campaign_plan

        def _run_cli(level, *, target_level=60, last_trained_level=None, zone=None):
            buf = io.StringIO()
            args = SimpleNamespace(
                level=level,
                zone=zone,
                bag_items=20,
                durability=95.0,
                target_level=target_level,
                last_trained_level=last_trained_level,
                from_hub=None,
            )
            with contextlib.redirect_stdout(buf):
                rc = cmd_campaign_plan(args)
            self.assertEqual(rc, 0)
            return json.loads(buf.getvalue())

        out_lv2 = _run_cli(2, last_trained_level=2)
        self.assertEqual(out_lv2['action'], 'grind')
        self.assertEqual(out_lv2['stage_id'], 'elwynn_northshire_01_04')
        self.assertEqual(out_lv2['stage_status'], 'verified_offline')
        self.assertEqual(out_lv2['field_profile'], 'elwynn-northshire-1-4')

        out_lv42 = _run_cli(42, last_trained_level=42, zone='tanaris')
        self.assertEqual(out_lv42['action'], 'grind')
        self.assertEqual(out_lv42['field_profile'], 'tanaris-40-43-loop2')
        self.assertEqual(out_lv42['stage_id'], 'tanaris_40_43')

        out_lv50 = _run_cli(50, last_trained_level=50, zone='tanaris')
        self.assertEqual(out_lv50['action'], 'town_service')
        self.assertEqual(out_lv50['stage_id'], 'tanaris_50_51')

        out_lv51 = _run_cli(51, last_trained_level=50, zone='western-plaguelands')
        self.assertEqual(out_lv51['action'], 'grind')
        self.assertEqual(out_lv51['field_profile'], 'wpl-sorrowhill3')
        self.assertEqual(out_lv51['stage_id'], 'wpl_51_53')

        st50 = resolve_stage_for_level(50)
        self.assertEqual(st50.stage_id, 'tanaris_50_51')
        self.assertEqual(st50.hearth_hub, 'theramore')
        st51 = resolve_stage_for_level(51)
        self.assertEqual(st51.stage_id, 'wpl_51_53')
        self.assertEqual(st51.field_profile, 'wpl-sorrowhill3')
        self.assertEqual(st51.hearth_hub, 'menethil')

        out_lv60_grind = _run_cli(60, target_level=61, last_trained_level=60, zone='winterspring')
        self.assertEqual(out_lv60_grind['action'], 'grind')
        self.assertEqual(out_lv60_grind['field_profile'], 'winterspring-fs-58')


if __name__ == '__main__':
    unittest.main()
