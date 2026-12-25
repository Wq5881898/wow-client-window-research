"""Tests for Stage R4-A unified Town Hub, Vendor & Trainer registries (`town_registry.py`)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.town import FLIGHT_MASTER_PROFILES, MAILBOX_PROFILES
from wowclient.town_registry import (
    TOWN_HUBS,
    TRAINER_PROFILES,
    VENDOR_PROFILES,
    find_town_hub_for_zone,
    get_town_hub,
    get_trainer_profile,
    get_vendor_profile,
    list_town_hubs,
    list_trainer_profiles,
    list_vendor_profiles,
)
from wowclient.zone_registry import load_zone_registry


class TestTownRegistry(unittest.TestCase):
    def test_all_hub_references_resolve_without_drift(self):
        self.assertGreaterEqual(len(list_town_hubs()), 10)
        self.assertGreaterEqual(len(list_vendor_profiles()), 9)
        self.assertGreaterEqual(len(list_trainer_profiles()), 4)
        for hub_key, hub in TOWN_HUBS.items():
            self.assertEqual(get_town_hub(hub_key).key, hub_key)
            if hub.flight_master_key is not None:
                self.assertIn(hub.flight_master_key, FLIGHT_MASTER_PROFILES, hub_key)
            for vk in hub.vendor_keys:
                self.assertIn(vk, VENDOR_PROFILES, hub_key)
            for tk in hub.trainer_keys:
                self.assertIn(tk, TRAINER_PROFILES, hub_key)
            if hub.mailbox_key is not None:
                self.assertIn(hub.mailbox_key, MAILBOX_PROFILES, hub_key)

    def test_all_registered_zones_have_primary_town_hub(self):
        for zone_key, zspec in load_zone_registry(force_reload=True).items():
            hub = find_town_hub_for_zone(zspec.zone_hash)
            self.assertIsNotNone(hub, f'no town hub for zone {zone_key}')
            self.assertEqual(hub.map_id, zspec.map_id, zone_key)

    def test_trainer_quirks_preserved(self):
        juli = get_trainer_profile('juli')
        self.assertEqual(juli.gossip_buttons[0], 'GossipTitleButton3')
        horace = get_trainer_profile('horace')
        self.assertTrue(horace.patrolling)
        self.assertEqual(horace.indoor_route_key, 'theramore_mage_tower')
        elsharin = get_trainer_profile('elsharin')
        self.assertEqual(elsharin.indoor_route_key, 'stormwind_mage_tower')

    def test_vendor_repair_and_chillwind_anchor_preserved(self):
        leonard = get_vendor_profile('leonard')
        self.assertTrue(leonard.can_repair)
        self.assertEqual(leonard.entry, 12942)
        self.assertFalse(get_vendor_profile('tharynn').can_repair)


if __name__ == '__main__':
    unittest.main()
