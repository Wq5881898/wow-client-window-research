"""Offline unit tests for Stage 1 Lv58 preparation:
1. Universal reverse-entry return-to-camp helper (`plan_reverse_entry_return_route`) &
   WPL `wpl-54-56-new2` -> `入场路线 1` reversed -> Chillwind Camp (`Leonard Porter`).
2. Chillwind Camp (node 66) -> Ironforge (node 6) taxi unlock & CLI flags (`fly --walk-to-origin`,
   `sell-junk --return-via-entry`).
3. Winterspring `冬泉谷fs` independent audited draft route files (`patrol1` & `patrol58`).
"""

import json
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient import (
    CHILLWIND_CAMP_VENDOR_SPEC,
    FLIGHT_MASTER_PROFILES,
    plan_reverse_entry_return_route,
    plan_wpl_54_56_new2_return_to_chillwind,
    taxi_node_is_unlocked,
)
from wowclient.constants import HASH_ZONE_WESTERN_PLAGUELANDS
from wowclient.cli import build_parser
from wowclient.nav3d import (
    DEFAULT_MMAPS_DIR,
    Detour3DNavigator,
    compute_max_uphill_slope,
    path_exclusion_hits,
)

ROUTES_DIR = Path(__file__).resolve().parent / 'wowclient' / 'routes'


class TestStageE2ReverseEntryReturn(unittest.TestCase):
    def test_generic_reverse_entry_return_pattern_and_resume(self):
        entry = [
            {'name': 'entry_test', 'waypoints_world': [
                [100.0, 0.0, 10.0],
                [200.0, 0.0, 10.0],
                [300.0, 0.0, 10.0],
            ]}
        ]
        patrol = [
            [400.0, 0.0, 10.0],
            [450.0, 50.0, 10.0],
            [450.0, -50.0, 10.0],
        ]
        camp = (50.0, 0.0, 10.0)

        # Full 3-stage return from patrol loop -> entry end -> reversed entry -> camp
        plan = plan_reverse_entry_return_route(
            (450.0, 50.0, 10.0),
            entry,
            camp,
            zone=HASH_ZONE_WESTERN_PLAGUELANDS,
            patrol_world=patrol,
            map_id=0,
            max_slope_deg=24.0,
            allow_water_transit=True,
        )
        self.assertTrue(plan['ok'], plan)
        self.assertTrue(plan['allow_water_transit'])
        self.assertEqual(plan['exclusion_hits'], 0)
        self.assertLessEqual(plan['max_slope_deg'], 24.0)
        xs = [p[0] for p in plan['full_waypoints_world']]
        # Passes entry end (300) -> mid (200) -> start (100) -> camp (50) in monotonic reverse order
        self.assertIn(300.0, xs)
        self.assertIn(200.0, xs)
        self.assertIn(100.0, xs)
        self.assertEqual(xs[-1], 50.0)
        self.assertLess(xs.index(300.0), xs.index(200.0))
        self.assertLess(xs.index(200.0), xs.index(100.0))

        # Resume midway along reversed entry rail (near [200, 0, 10]) skips going back to [300, 0, 10]
        resumed = plan_reverse_entry_return_route(
            (205.0, 2.0, 10.0),
            entry,
            camp,
            zone=HASH_ZONE_WESTERN_PLAGUELANDS,
            patrol_world=patrol,
            map_id=0,
            max_slope_deg=24.0,
            allow_water_transit=True,
        )
        self.assertTrue(resumed['ok'], resumed)
        self.assertEqual(resumed['stages']['reverse_entry_path']['resume_index'], 1)
        self.assertNotIn(300.0, [p[0] for p in resumed['full_waypoints_world']])

        # Already at camp short-circuits cleanly
        at_camp = plan_reverse_entry_return_route(
            (51.0, 0.5, 10.0),
            entry,
            camp,
            zone=HASH_ZONE_WESTERN_PLAGUELANDS,
            map_id=0,
        )
        self.assertTrue(at_camp['ok'])
        self.assertEqual(at_camp['reason'], 'already_at_camp')

    def test_wpl_54_56_new2_return_to_chillwind_baked_and_live_detour(self):
        baked_path = ROUTES_DIR / 'wpl_54_56_new2_return_chillwind_v1.json'
        self.assertTrue(baked_path.is_file(), 'baked WPL return route JSON missing')
        baked = json.loads(baked_path.read_text(encoding='utf-8'))
        self.assertEqual(baked['schema'], 'wowclient-return-route/v1')
        self.assertTrue(baked['allow_water_transit'])
        self.assertTrue(baked['verified_all_23_patrol_starts'])
        self.assertEqual(baked['vmap_exclusion_hits'], 0)
        self.assertLessEqual(baked['max_slope_deg'], 24.0)
        wps = baked['waypoints_world']
        self.assertGreaterEqual(len(wps), 50)
        sl, bad = compute_max_uphill_slope(wps, max_slope_deg=24.0, bidirectional=True)
        self.assertEqual(bad, [])
        self.assertLessEqual(sl, 24.0)
        stand = CHILLWIND_CAMP_VENDOR_SPEC['stand_world_xyz']
        self.assertLessEqual(math.hypot(wps[-1][0] - stand[0], wps[-1][1] - stand[1]), 2.0)

        # Verify Leonard -> Bibilfaz handoff leg inside baked file
        fm = baked['flight_master_handoff']
        self.assertEqual(fm['npc_name'], 'Bibilfaz Featherwhistle')
        self.assertEqual(fm['taxi_node_id'], 66)
        self.assertEqual(fm['vmap_exclusion_hits'], 0)
        self.assertLessEqual(fm['max_slope_deg'], 24.0)

        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not (DEFAULT_MMAPS_DIR.is_dir() and vmaps_dir.is_dir()):
            self.skipTest('local MMAP/VMAP directories unavailable on this host')

        from audit_wpl_vmap import nearby_obstacles
        obs = list(nearby_obstacles(vmaps_dir, (900, 2040, -2180, -1380), z_range=(45, 95)))
        self.assertEqual(path_exclusion_hits(wps, 0, obs), [])

        # Verify live Detour3D planning from representative patrol points across new2 loop
        new2 = json.loads((ROUTES_DIR / 'wpl_54_56_new2_v1.json').read_text(encoding='utf-8'))
        nav = Detour3DNavigator(exclusions=obs, bypass_cache_path=None)
        for idx in (0, 6, 12, 18, 22):
            plan = plan_wpl_54_56_new2_return_to_chillwind(
                new2['waypoints_world'][idx], nav3d=nav, exclusions=obs, max_slope_deg=24.0,
            )
            self.assertTrue(plan['ok'], (idx, plan.get('reason')))
            self.assertTrue(plan['allow_water_transit'])
            self.assertEqual(plan['exclusion_hits'], 0)
            self.assertLessEqual(plan['max_slope_deg'], 24.0)
            end_pt = plan['waypoints_world'][-1]
            self.assertLessEqual(math.hypot(end_pt[0] - stand[0], end_pt[1] - stand[1]), 3.5)

    def test_cli_flags_and_chillwind_ironforge_taxi_profiles(self):
        parser = build_parser()
        fly_args = parser.parse_args([
            'fly', '--from-node', 'chillwind_camp',
            '--dest-name', 'Ironforge, Dun Morogh',
            '--walk-to-origin', '--wait-for-arrival',
        ])
        self.assertEqual(fly_args.from_node, 'chillwind_camp')
        self.assertTrue(fly_args.walk_to_origin)
        self.assertTrue(fly_args.wait_for_arrival)

        sell_args = parser.parse_args([
            'sell-junk', '--merchant', 'chillwind', '--walk-to-vendor', '--return-via-entry',
        ])
        self.assertTrue(sell_args.walk_to_vendor)
        self.assertTrue(sell_args.return_via_entry)

        cw_fm = FLIGHT_MASTER_PROFILES['chillwind_camp']
        if_fm = FLIGHT_MASTER_PROFILES['ironforge']
        self.assertEqual(cw_fm.taxi_node_id, 66)
        self.assertEqual(if_fm.taxi_node_id, 6)
        # Observed Probehuman taximask has both Chillwind Camp (66) and Ironforge (6) unlocked
        sample_taximask = '2147483754 64 2 8 0 262144 4 0 0 0 0 0 0 0'
        self.assertTrue(taxi_node_is_unlocked(sample_taximask, 66))
        self.assertTrue(taxi_node_is_unlocked(sample_taximask, 6))


class TestStageE2WinterspringDrafts(unittest.TestCase):
    def test_winterspring_fs_patrol1_and_patrol58_drafts_valid(self):
        p1_path = ROUTES_DIR / 'winterspring_fs_patrol1_draft_v1.json'
        p58_path = ROUTES_DIR / 'winterspring_fs_patrol58_draft_v1.json'
        self.assertTrue(p1_path.is_file())
        self.assertTrue(p58_path.is_file())

        p1 = json.loads(p1_path.read_text(encoding='utf-8'))
        p58 = json.loads(p58_path.read_text(encoding='utf-8'))

        # Verify patrol1 invariants (updated from :8817 to 25 pts + 17-pt escape)
        self.assertEqual(p1['map_id'], 1)
        self.assertEqual(p1['zone'], 'Winterspring')
        self.assertEqual(p1['baked_waypoint_count'], 25)
        self.assertTrue(p1['loop'])
        self.assertEqual(p1['offline_audit']['self_intersections'], [])
        sl1, bad1 = compute_max_uphill_slope(
            p1['waypoints_world'] + p1['waypoints_world'][:1], max_slope_deg=32.0, bidirectional=True,
        )
        self.assertEqual(bad1, [])
        self.assertLessEqual(sl1, 32.0)

        # Verify patrol58 invariants (out-of-order [21, 22] resolved via edges traversal)
        self.assertEqual(p58['map_id'], 1)
        self.assertEqual(p58['baked_waypoint_count'], 23)
        self.assertTrue(p58['loop'])
        self.assertFalse(p58['offline_audit']['raw_array_was_sequential'])
        self.assertEqual(p58['route_library']['raw_vertex_order_applied'][:6], [0, 1, 21, 22, 2, 3])
        self.assertEqual(p58['offline_audit']['self_intersections'], [])
        self.assertLess(
            p58['offline_audit']['ordered_perimeter_yd'],
            p58['offline_audit']['raw_array_perimeter_yd'] - 100.0,
        )
        sl58, bad58 = compute_max_uphill_slope(
            p58['waypoints_world'] + p58['waypoints_world'][:1], max_slope_deg=24.0, bidirectional=True,
        )
        self.assertEqual(bad58, [])
        self.assertLessEqual(sl58, 24.0)


if __name__ == '__main__':
    unittest.main()
