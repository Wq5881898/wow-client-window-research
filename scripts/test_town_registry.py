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

    def test_theramore_full_town_services_innkeeper_fm_vendor_trainer_cli(self):
        from wowclient.cli import build_parser
        from wowclient.town import INNKEEPER_PROFILES, get_innkeeper_profile

        # 1. Flight Master Baldruc (HR-026: dynamic face_heading=None, taxi_node_id=32)
        fm = FLIGHT_MASTER_PROFILES['theramore']
        self.assertEqual(fm.npc_name, 'Baldruc')
        self.assertEqual(fm.taxi_node_id, 32)
        self.assertEqual(fm.map_id, 1)
        self.assertIsNone(fm.face_heading)

        # 2. Innkeeper Janene registered in INNKEEPER_PROFILES
        self.assertIn('theramore', INNKEEPER_PROFILES)
        inn = get_innkeeper_profile('theramore')
        self.assertEqual(inn.npc_name, 'Innkeeper Janene')
        self.assertEqual(inn.zone, 'dustwallow')
        self.assertIsNone(inn.face_heading)
        self.assertGreaterEqual(len(inn.outdoor_approach), 8)
        self.assertGreaterEqual(len(inn.indoor_approach), 4)
        self.assertGreaterEqual(len(inn.walk_out), 4)

        # 3. Repair & Junk Vendor Piter Verance verified coords
        piter = get_vendor_profile('piter')
        self.assertTrue(piter.can_repair)
        self.assertEqual(piter.entry, 4890)
        self.assertEqual(piter.map_id, 1)
        self.assertEqual(len(piter.world_xyz), 3)
        self.assertEqual(len(piter.stand_world_xyz), 3)
        self.assertIsNone(piter.face_heading)

        # 4. Mage Trainer Horace Alder verified coords + theramore_mage_tower
        horace = get_trainer_profile('horace')
        self.assertEqual(horace.npc_name, 'Horace Alder')
        self.assertTrue(horace.patrolling)
        self.assertEqual(horace.indoor_route_key, 'theramore_mage_tower')
        self.assertEqual(len(horace.world_xyz), 3)

        # 5. Unified CLI argparse accepts all Theramore & boat & Dustwallow commands
        parser = build_parser()
        a_boat = parser.parse_args(['boat', '--route', 'menethil-theramore', '--validate-only'])
        self.assertTrue(a_boat.validate_only)
        a_fm = parser.parse_args(['unlock-flight-master', '--node', 'theramore'])
        self.assertEqual(a_fm.node, 'theramore')
        a_inn = parser.parse_args(['bind-hearthstone', '--inn', 'theramore'])
        self.assertEqual(a_inn.inn, 'theramore')
        a_trn = parser.parse_args(['town', '--action', 'train-mage', '--theramore'])
        self.assertTrue(a_trn.theramore)
        a_sell = parser.parse_args(['sell-junk', '--merchant', 'piter', '--walk-to-vendor'])
        self.assertEqual(a_sell.merchant, 'piter')
        a_hearth = parser.parse_args(['hearth', '--dest-zone', 'theramore', '--escape-zone', 'dustwallow'])
        self.assertEqual(a_hearth.dest_zone, 'theramore')
        a_walk = parser.parse_args(['walk', '--route', 'theramore-dustwallow-36-38'])
        self.assertEqual(a_walk.route, 'theramore-dustwallow-36-38')

    def test_theramore_inn_door_center_and_horace_gossip_pin(self):
        import math
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, zone_norm_to_world
        from wowclient.town import (
            HORACE_TRAINER_GOSSIP,
            INNKEEPER_PROFILES,
            THERAMORE_INN_DOOR_TO_JANENE,
            THERAMORE_INN_JANENE_TO_PLAZA,
        )

        # Horace Alder gossip pins GossipTitleButton1 (never Button3 Dual Talent Spec)
        self.assertTrue(all(btn == 'GossipTitleButton1' for _, btn in HORACE_TRAINER_GOSSIP))

        # Theramore Inn path enters through north doorway (x in [-3617, -3614]) and stands within 5.7 yd of Janene
        pts_w = [zone_norm_to_world(x, y, HASH_ZONE_DUSTWALLOW) for x, y in THERAMORE_INN_DOOR_TO_JANENE]
        door_pts = [p for p in pts_w if -3617.0 <= p[0] <= -3614.0 and -4448.0 <= p[1] <= -4439.0]
        self.assertGreaterEqual(len(door_pts), 2, pts_w)
        # Ensure outdoor leg clears Stormwindwindowplanterb.m2 (x=[-3621.5..-3619.4], y=[-4445.7..-4440.1])
        self.assertGreater(pts_w[1][1], -4439.5)
        # Final stand matches INNKEEPER_PROFILES['theramore'].stand_xy and sits within interact range of Janene
        self.assertEqual(INNKEEPER_PROFILES['theramore'].stand_xy, THERAMORE_INN_DOOR_TO_JANENE[-1])
        janene_w = (-3616.13, -4470.82)
        d_jan = math.hypot(pts_w[-1][0] - janene_w[0], pts_w[-1][1] - janene_w[1])
        self.assertLessEqual(d_jan, 5.7)
        # Walk-out reverses cleanly through the same doorway
        out_w = [zone_norm_to_world(x, y, HASH_ZONE_DUSTWALLOW) for x, y in THERAMORE_INN_JANENE_TO_PLAZA]
        out_door = [p for p in out_w if -3617.0 <= p[0] <= -3614.0 and -4448.0 <= p[1] <= -4439.0]
        self.assertGreaterEqual(len(out_door), 2, out_w)


if __name__ == '__main__':
    unittest.main()
