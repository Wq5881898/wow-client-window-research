"""Unit tests for Stage R4-F: declarative 1-60 Alliance Campaign orchestrator."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import (
    CampaignConfig,
    evaluate_zone_transition_alignment,
    plan_next_campaign_action,
    run_campaign_step,
)
from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_ELWYNN_FOREST,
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
        d = plan_next_campaign_action(
            {'level': 59, 'zone_hash': HASH_ZONE_WINTERSPRING, 'bag_items': 30, 'min_durability_pct': 92.0},
            CampaignConfig(target_level=60),
            last_trained_level=58,
        )
        self.assertEqual(d.action, 'grind')
        self.assertEqual(d.target_zone.key, 'winterspring')
        self.assertEqual(d.field_profile, 'winterspring-fs-1')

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
        self.assertEqual(called, ['winterspring-fs-1'])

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
        # Lv23 (77% XP) in Duskwood (viable 18-30) MUST finish Lv24 before moving to Wetlands!
        d_lv23 = plan_next_campaign_action(
            {'level': 23, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20, 'xp_pct': 77.0},
            CampaignConfig(target_level=60),
            last_trained_level=22,
            last_mail_level=20,
        )
        self.assertEqual(d_lv23.action, 'grind')
        self.assertEqual(d_lv23.target_zone.key, 'duskwood')
        self.assertIn('hr025_finish_even_level_before_transition', d_lv23.reason)
        self.assertIn('lv23->24', d_lv23.reason)

        # Direct helper check: Lv23 with zero viable mobs (±2 band) allows immediate transition.
        d_zero_mobs = plan_next_campaign_action(
            {'level': 23, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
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

        # Once Lv24 is reached in Duskwood (not yet trained at 24): piggyback train Lv24 spells first!
        d_lv24_untrained = plan_next_campaign_action(
            {'level': 24, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=22,
            last_mail_level=20,
        )
        self.assertEqual(d_lv24_untrained.action, 'town_service')
        self.assertIn('piggyback_train:24', d_lv24_untrained.reason)

        # After Lv24 spells are trained -> cleanly transitions to Wetlands!
        d_lv24_trained = plan_next_campaign_action(
            {'level': 24, 'zone_hash': HASH_ZONE_DUSKWOOD, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
        )
        self.assertEqual(d_lv24_trained.action, 'travel_to_zone')
        self.assertEqual(d_lv24_trained.target_zone.key, 'wetlands')

    def test_hr026_forces_local_flight_master_unlock_first_on_new_zone_before_grinding_or_moving(self):
        tracker = FlightUnlockTracker(['stormwind', 'ironforge'])

        # Entering Wetlands (Menethil Harbor not unlocked): MUST unlock Menethil FM #1 before grinding!
        d_wet = plan_next_campaign_action(
            {'level': 25, 'zone_hash': HASH_ZONE_WETLANDS, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_wet.action, 'town_service')
        self.assertEqual(d_wet.reason, 'hr026_unlock_flight_first:menethil')
        self.assertEqual(d_wet.target_hub_key, 'menethil')
        self.assertEqual(len(d_wet.town_plan['steps']), 1)
        fm_step = d_wet.town_plan['steps'][0]
        self.assertEqual(fm_step['step'], 'unlock_flight')
        self.assertEqual(fm_step['flight_master_key'], 'menethil')
        self.assertTrue(fm_step['mandatory'])
        self.assertTrue(fm_step['halt_on_failure'])

        # Even if training at Ironforge is due at Lv26, unlock local Menethil FM FIRST before leaving!
        d_wet_lv26 = plan_next_campaign_action(
            {'level': 26, 'zone_hash': HASH_ZONE_WETLANDS, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_wet_lv26.action, 'town_service')
        self.assertEqual(d_wet_lv26.target_hub_key, 'menethil')
        self.assertEqual(d_wet_lv26.town_plan['steps'][0]['step'], 'unlock_flight')

        # Once Menethil FM is marked unlocked -> proceeds directly to grinding Wetlands!
        tracker.mark_unlocked('menethil')
        d_wet_ready = plan_next_campaign_action(
            {'level': 25, 'zone_hash': HASH_ZONE_WETLANDS, 'bag_items': 20},
            CampaignConfig(target_level=60),
            last_trained_level=24,
            last_mail_level=20,
            unlocked_flights=tracker,
        )
        self.assertEqual(d_wet_ready.action, 'grind')
        self.assertEqual(d_wet_ready.target_zone.key, 'wetlands')

        # Elwynn Forest (Goldshire) has no local Flight Master -> NOT blocked!
        d_elwynn = plan_next_campaign_action(
            {'level': 5, 'zone_hash': HASH_ZONE_ELWYNN_FOREST, 'bag_items': 10},
            CampaignConfig(target_level=60),
            last_trained_level=4,
            unlocked_flights=FlightUnlockTracker(),
        )
        self.assertEqual(d_elwynn.action, 'grind')
        self.assertEqual(d_elwynn.target_zone.key, 'elwynn-forest')


if __name__ == '__main__':
    unittest.main()
