"""Unit tests for Stage R4-F: declarative 1-60 Alliance Campaign orchestrator."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import (
    CampaignConfig,
    plan_next_campaign_action,
    run_campaign_step,
)
from wowclient.constants import (
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WINTERSPRING,
)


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


if __name__ == '__main__':
    unittest.main()
