"""Consistency tests for the Stage R3 data-driven zone registry (`zones_v2.json`)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.atlas_hazards import ZONE_HASH_TO_ATLAS_SOURCE
from wowclient.constants import ZONE_MAP_ID, ZONE_WORLD_MAP_BOUNDS, zone_xy_ratio
from wowclient.town import FLIGHT_MASTER_PROFILES
from wowclient.zone_registry import (
    get_zone_spec,
    list_zones,
    load_zone_registry,
    next_zone_for_level,
)


class TestZoneRegistry(unittest.TestCase):
    def test_matches_constants_atlas_and_flight_masters_without_drift(self):
        reg = load_zone_registry(force_reload=True)
        self.assertGreaterEqual(len(reg), 9)
        for key, spec in reg.items():
            # map_id matches constants.ZONE_MAP_ID
            self.assertEqual(spec.map_id, ZONE_MAP_ID[spec.zone_hash], key)
            # xy_ratio matches constants.zone_xy_ratio
            self.assertAlmostEqual(spec.xy_ratio, zone_xy_ratio(spec.zone_hash), places=4, msg=key)
            # bounds match constants.ZONE_WORLD_MAP_BOUNDS when defined
            if spec.bounds is not None:
                self.assertEqual(spec.bounds, ZONE_WORLD_MAP_BOUNDS[spec.zone_hash], key)
            # atlas_source matches atlas_hazards.ZONE_HASH_TO_ATLAS_SOURCE when defined
            if spec.atlas_source is not None:
                self.assertEqual(spec.atlas_source, ZONE_HASH_TO_ATLAS_SOURCE[spec.zone_hash], key)
            # flight_master_key exists in town_registry
            if spec.flight_master_key is not None:
                self.assertIn(spec.flight_master_key, FLIGHT_MASTER_PROFILES, key)
            # hash lookup resolves back to the same entry
            self.assertEqual(get_zone_spec(spec.zone_hash).key, key)

    def test_continuous_1_to_60_alliance_progression(self):
        self.assertGreaterEqual(len(list_zones()), 9)
        for lv in range(1, 61):
            spec = next_zone_for_level(lv)
            self.assertIsNotNone(spec, f'no zone for level {lv}')
            self.assertLessEqual(spec.level_min, lv)
            self.assertGreaterEqual(spec.level_max, lv)
        self.assertEqual(next_zone_for_level(59).key, 'winterspring')
        self.assertEqual(next_zone_for_level(55).key, 'western-plaguelands')
        self.assertEqual(next_zone_for_level(45).key, 'tanaris')
        self.assertEqual(next_zone_for_level(39).key, 'dustwallow')

    def test_westfall_world_map_bounds_and_norm_conversions(self):
        from wowclient.constants import (
            HASH_ZONE_WESTFALL,
            WESTFALL_MAP_HEIGHT_YD,
            WESTFALL_XY_RATIO,
            world_to_zone_norm,
            zone_map_id,
            zone_norm_to_world,
            zone_yd_scale,
        )
        from wowclient.town import FLIGHT_MASTER_PROFILES

        self.assertIn(HASH_ZONE_WESTFALL, ZONE_WORLD_MAP_BOUNDS)
        self.assertEqual(ZONE_WORLD_MAP_BOUNDS[HASH_ZONE_WESTFALL], (3016.6665, -483.3333, -9400.0000, -11733.3330))
        self.assertEqual(zone_map_id(HASH_ZONE_WESTFALL), 0)
        self.assertAlmostEqual(zone_xy_ratio(HASH_ZONE_WESTFALL), WESTFALL_XY_RATIO, places=6)
        self.assertAlmostEqual(zone_yd_scale(HASH_ZONE_WESTFALL), WESTFALL_MAP_HEIGHT_YD, places=4)

        # Cross-verify against acore_world verified Sentinel Hill & Westfall NPCs (< 0.002 tolerance)
        thor_x, thor_y, _ = FLIGHT_MASTER_PROFILES['sentinel_hill'].world_xyz
        thor_nx, thor_ny = world_to_zone_norm(thor_x, thor_y, HASH_ZONE_WESTFALL)
        self.assertAlmostEqual(thor_nx, 0.5655, delta=0.0015)
        self.assertAlmostEqual(thor_ny, 0.5264, delta=0.0015)

        # William MacGregor (acore_world: -10658.5, 996.851) vs town.py stand (0.5770, 0.5365)
        mac_nx, mac_ny = world_to_zone_norm(-10658.5, 996.851, HASH_ZONE_WESTFALL)
        self.assertAlmostEqual(mac_nx, 0.5771, delta=0.0015)
        self.assertAlmostEqual(mac_ny, 0.5394, delta=0.0015)

        # Innkeeper Heather (-10653.4, 1166.52) sits inside Sentinel Hill Inn box (0.520..0.582, 0.512..0.546)
        inn_nx, inn_ny = world_to_zone_norm(-10653.4, 1166.52, HASH_ZONE_WESTFALL)
        self.assertAlmostEqual(inn_nx, 0.5286, delta=0.0015)
        self.assertAlmostEqual(inn_ny, 0.5372, delta=0.0015)

        # Exact round-trip fidelity
        for wx, wy in ((thor_x, thor_y), (-10658.5, 996.851), (-10435.0, 995.0), (-10128.7, 1055.21)):
            nx, ny = world_to_zone_norm(wx, wy, HASH_ZONE_WESTFALL)
            rwx, rwy = zone_norm_to_world(nx, ny, HASH_ZONE_WESTFALL)
            self.assertAlmostEqual(rwx, wx, places=4)
            self.assertAlmostEqual(rwy, wy, places=4)

    def test_westfall_10_15_field_profile_validation(self):
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.field_session import FIELD_PROFILES, load_field_profile

        self.assertIn('westfall-10-15', FIELD_PROFILES)
        prof = load_field_profile('westfall-10-15')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_WESTFALL)
        self.assertEqual(prof['route'], 'westfall_10_15_v1.json')
        self.assertEqual(prof['exclusions'], [])
        self.assertEqual(prof['target_levels'], [9, 16])
        self.assertEqual(prof['target_hp'], 650)
        self.assertEqual(prof['pull_delta'], 2)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['rest_hp_pct'], 70)
        self.assertEqual(prof['rest_mana_pct'], 35)
        self.assertEqual(prof['rest_min_mana'], 60)
        self.assertEqual(prof['max_slope_deg'], 50.0)
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['bad_edge_count'], 0)
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 44.0)
        self.assertGreaterEqual(len(prof['world']), 12)
        self.assertLessEqual(len(prof['world']), 18)
        self.assertIsNotNone(prof['escape'])
        self.assertAlmostEqual(prof['escape'][0], 0.5648, delta=0.002)
        self.assertAlmostEqual(prof['escape'][1], 0.5057, delta=0.002)

    def test_westfall_15_19_field_profile_validation(self):
        import json
        from wowclient.constants import HASH_ZONE_WESTFALL
        from wowclient.field_session import FIELD_PROFILES, ROUTES, load_field_profile

        self.assertIn('westfall-15-19', FIELD_PROFILES)
        prof = load_field_profile('westfall-15-19')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_WESTFALL)
        self.assertEqual(prof['route'], 'westfall_15_19_v2.json')
        self.assertEqual(prof['exclusions'], [])
        self.assertEqual(prof['target_levels'], [13, 19])
        self.assertEqual(prof['target_hp'], 950)
        self.assertEqual(prof['pull_delta'], 1)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['rest_hp_pct'], 70)
        self.assertEqual(prof['rest_mana_pct'], 35)
        self.assertEqual(prof['rest_min_mana'], 80)
        self.assertEqual(prof['max_slope_deg'], 50.0)
        self.assertEqual(prof['max_recoveries'], 5)
        self.assertEqual(prof['action_bar_overrides'], load_field_profile('westfall-10-15')['action_bar_overrides'])
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['bad_edge_count'], 0)
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 44.0)
        self.assertGreaterEqual(len(prof['world']), 12)
        self.assertLessEqual(len(prof['world']), 28)
        # Zero fleeing Riverpaw Gnolls in v2 pure-melee beast loop (20 beasts total).
        route_doc = json.loads((ROUTES / 'westfall_15_19_v2.json').read_text(encoding='utf-8'))
        mobs = route_doc['nearby_mobs_acore_world']
        self.assertFalse(any('riverpaw' in m['name'].lower() or 'gnoll' in m['name'].lower() for m in mobs))
        self.assertEqual(sum(int(m['count_45yd']) for m in mobs), 20)
        self.assertIsNotNone(prof['escape'])
        self.assertAlmostEqual(prof['escape'][0], 0.5662, delta=0.002)
        self.assertAlmostEqual(prof['escape'][1], 0.5443, delta=0.002)

    def test_duskwood_18_21_field_profile_validation(self):
        import json
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.field_session import FIELD_PROFILES, ROUTES, load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator

        self.assertIn('duskwood-18-21', FIELD_PROFILES)
        spec = get_zone_spec('duskwood')
        self.assertEqual(spec.tier, 'modern_field_session')
        self.assertEqual(spec.field_profile, 'duskwood-18-21')

        prof = load_field_profile('duskwood-18-21')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_DUSKWOOD)
        self.assertEqual(prof['route'], 'duskwood_18_21_v1.json')
        self.assertEqual(prof['exclusions'], [])
        self.assertEqual(prof['target_levels'], [17, 22])
        self.assertEqual(prof['pull_delta'], 2)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['max_recoveries'], 5)
        self.assertEqual(prof['max_slope_deg'], 44.0)
        # HR-029 unified action bar baseline: pre-20 profiles disable Lv20 spells with 'none'
        # and carry zero key-remapping overrides.
        wf15 = load_field_profile('westfall-15-19')['action_bar_overrides']
        self.assertEqual(wf15['blink_key'], 'none')
        self.assertEqual(wf15['evocation_key'], 'none')
        self.assertEqual(wf15['icy_veins_key'], 'none')
        self.assertEqual(prof['action_bar_overrides'], wf15)
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['bad_edge_count'], 0)
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 30.0)
        self.assertEqual(len(prof['world']), 15)
        self.assertIsNotNone(prof['escape'])
        self.assertAlmostEqual(prof['escape'][0], 0.0790, delta=0.002)
        self.assertAlmostEqual(prof['escape'][1], 0.3435, delta=0.002)

        route_doc = json.loads((ROUTES / 'duskwood_18_21_v1.json').read_text(encoding='utf-8'))
        mobs = route_doc['nearby_mobs_acore_world']
        self.assertEqual(sum(int(m['count_45yd']) for m in mobs), 53)
        hazards = route_doc['hazard_clearances_yd']
        self.assertGreaterEqual(hazards['Skeletal Healer'], 70.0)
        self.assertGreaterEqual(hazards['Plague Spreader'], 70.0)
        self.assertGreaterEqual(hazards['Stitches'], 75.0)
        self.assertGreaterEqual(hazards["Mor'Ladim"], 75.0)
        self.assertGreaterEqual(hazards['Morbent Fel'], 75.0)

        # Validate transit_from_goldshire metadata & every 3D Detour segment (max_slope <= 44 deg, bad=0)
        transit = route_doc['transit_from_goldshire']
        anchors = transit['anchors_world']
        self.assertGreaterEqual(len(anchors), 10)
        self.assertEqual(anchors[0][:2], [-9460.0, 60.0])
        self.assertEqual(anchors[-1][:2], route_doc['waypoints_world'][0][:2])
        self.assertAlmostEqual(transit['past_river_x'], 0.100, places=4)
        self.assertEqual(transit['bad_edge_count'], 0)
        self.assertEqual(transit['vmap_collision_count'], 0)
        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=[], max_slope_deg=44.0)
        if nav.available():
            for idx in range(len(anchors) - 1):
                seg = nav.plan_path_world(
                    anchors[idx], anchors[idx + 1],
                    map_id=0, max_slope_deg=44.0, allow_lateral_bypass=False,
                )
                self.assertTrue(seg['ok'], f'transit seg {idx} failed: {seg}')
                self.assertTrue(seg['slope_ok'], f'transit seg {idx} slope fail: {seg}')
                self.assertEqual(seg['bad_edge_count'], 0, f'transit seg {idx} bad edges: {seg}')

    def test_duskwood_21_25_field_profile_validation(self):
        import json
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.field_session import FIELD_PROFILES, ROUTES, load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator

        self.assertIn('duskwood-21-25', FIELD_PROFILES)
        prof = load_field_profile('duskwood-21-25')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_DUSKWOOD)
        self.assertEqual(prof['route'], 'duskwood_21_25_v1.json')
        self.assertEqual(prof['exclusions'], [])
        self.assertEqual(prof['target_levels'], [19, 25])
        self.assertEqual(prof['pull_delta'], 2)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['max_recoveries'], 5)
        self.assertEqual(prof['max_slope_deg'], 44.0)
        # HR-029: Lv20+ profiles inherit icy_veins_key/blink_key/evocation_key from action_bar_profile.json
        self.assertNotIn('icy_veins_key', prof['action_bar_overrides'])
        self.assertNotIn('blink_key', prof['action_bar_overrides'])
        self.assertNotIn('evocation_key', prof['action_bar_overrides'])
        self.assertEqual(prof['action_bar_overrides']['ice_barrier_key'], 'none')
        self.assertTrue(prof['wand_finisher_enabled'])
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['bad_edge_count'], 0)
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 30.0)
        self.assertGreaterEqual(prof['validation']['length_yd'], 900.0)
        self.assertLessEqual(prof['validation']['length_yd'], 1600.0)
        self.assertEqual(len(prof['world']), 16)
        self.assertIsNotNone(prof['escape'])
        self.assertAlmostEqual(prof['escape'][0], 0.1586, delta=0.002)
        self.assertAlmostEqual(prof['escape'][1], 0.5407, delta=0.002)

        route_doc = json.loads((ROUTES / 'duskwood_21_25_v1.json').read_text(encoding='utf-8'))
        mobs = route_doc['nearby_mobs_acore_world']
        self.assertGreaterEqual(sum(int(m['count_45yd']) for m in mobs), 25)
        for bad_kw in ('healer', 'mage', 'weaver', 'plague', 'defias', 'robber', 'stitches', "mor'ladim"):
            self.assertFalse(any(bad_kw in m['name'].lower() for m in mobs), bad_kw)
        hazards = route_doc['hazard_clearances_yd']
        self.assertGreaterEqual(hazards['Stitches'], 75.0)
        self.assertGreaterEqual(hazards["Mor'Ladim"], 75.0)
        self.assertGreaterEqual(hazards['Grave Robber'], 65.0)
        self.assertGreaterEqual(hazards['Defias Night Runner'], 65.0)
        self.assertGreaterEqual(hazards['Skeletal Healer'], 65.0)
        self.assertGreaterEqual(hazards['Plague Spreader'], 65.0)

        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=[], max_slope_deg=30.0)
        if nav.available():
            wps = route_doc['waypoints_world']
            for idx in range(len(wps)):
                seg = nav.plan_path_world(
                    wps[idx], wps[(idx + 1) % len(wps)],
                    map_id=0, max_slope_deg=30.0, allow_lateral_bypass=False,
                )
                self.assertTrue(seg['ok'], f'dw21 edge {idx} failed: {seg}')
                self.assertTrue(seg['slope_ok'], f'dw21 edge {idx} slope fail: {seg}')
                self.assertEqual(seg['bad_edge_count'], 0, f'dw21 edge {idx} bad edges: {seg}')

    def test_wetlands_25_28_field_profile_and_transit_validation(self):
        import json
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.field_session import FIELD_PROFILES, ROUTES, load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator

        reg = load_zone_registry(force_reload=True)
        self.assertEqual(reg['wetlands'].tier, 'modern_field_session')
        self.assertEqual(reg['wetlands'].field_profile, 'wetlands-25-28')
        self.assertEqual(next_zone_for_level(27).key, 'wetlands')

        self.assertIn('wetlands-25-28', FIELD_PROFILES)
        prof = load_field_profile('wetlands-25-28')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_WETLANDS)
        self.assertEqual(prof['route'], 'wetlands_25_28_v1.json')
        self.assertEqual(prof['exclusions'], [])
        self.assertEqual(prof['target_levels'], [23, 28])
        self.assertEqual(prof['pull_delta'], 2)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['max_recoveries'], 5)
        self.assertEqual(prof['max_slope_deg'], 44.0)
        self.assertTrue(prof['disable_chase'])
        self.assertFalse(prof['slow_push_approach'])
        self.assertGreaterEqual(prof['slow_push_approach_step_s'], 5.0)
        self.assertFalse(prof['prefer_explicit_escape_anchor'])
        self.assertNotIn('icy_veins_key', prof['action_bar_overrides'])
        self.assertNotIn('blink_key', prof['action_bar_overrides'])
        self.assertNotIn('evocation_key', prof['action_bar_overrides'])
        self.assertEqual(prof['action_bar_overrides']['armor_mode'], 'frost_armor')
        self.assertTrue(prof['wand_finisher_enabled'])
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['bad_edge_count'], 0)
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 15.0)
        self.assertGreaterEqual(prof['validation']['length_yd'], 800.0)
        self.assertLessEqual(prof['validation']['length_yd'], 1200.0)
        self.assertEqual(len(prof['world']), 15)
        self.assertIsNotNone(prof['escape'])
        self.assertAlmostEqual(prof['escape'][0], 0.2879, delta=0.002)
        self.assertAlmostEqual(prof['escape'][1], 0.1822, delta=0.002)

        route_doc = json.loads((ROUTES / 'wetlands_25_28_v1.json').read_text(encoding='utf-8'))
        mobs = route_doc['nearby_mobs_acore_world']
        total_mobs = sum(int(m['count_45yd']) for m in mobs)
        self.assertGreaterEqual(total_mobs, 25)
        self.assertGreaterEqual(total_mobs / (prof['validation']['length_yd'] / 100.0), 2.5)
        for bad_kw in ('mosshide', 'bluegill', 'dragonmaw', 'dark iron', 'whelp', 'fen lord', 'gnawbone', 'mirelow'):
            self.assertFalse(any(bad_kw in m['name'].lower() for m in mobs), bad_kw)
        hazards = route_doc['hazard_clearances_yd']
        self.assertGreaterEqual(hazards['Elder Razormaw'], 55.0)
        self.assertGreaterEqual(hazards['Fen Lord'], 65.0)
        self.assertGreaterEqual(hazards['Mosshide Brute'], 70.0)
        self.assertGreaterEqual(hazards['Mosshide Alpha'], 90.0)
        self.assertGreaterEqual(hazards['Mosshide Mystic'], 90.0)
        self.assertGreaterEqual(hazards['Bluegill Raider'], 100.0)
        self.assertGreaterEqual(hazards['Gnawbone'], 130.0)

        transit = route_doc['transit_from_ironforge']
        anchors = transit['anchors_world']
        self.assertGreaterEqual(len(anchors), 100)
        self.assertEqual(anchors[0][:2], [-5032.0, -812.0])
        self.assertEqual(anchors[-1][:2], route_doc['waypoints_world'][0][:2])
        self.assertEqual(transit['menethil_flight_master_npc'], 'Shellei Brondir')
        self.assertEqual(transit['bad_edge_count'], 0)
        self.assertEqual(transit['vmap_collision_count'], 0)
        self.assertLessEqual(transit['max_slope_deg'], 50.0)

        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=[], max_slope_deg=44.0)
        if nav.available():
            wps = route_doc['waypoints_world']
            for idx in range(len(wps)):
                seg = nav.plan_path_world(
                    wps[idx], wps[(idx + 1) % len(wps)],
                    map_id=0, max_slope_deg=44.0, allow_lateral_bypass=False,
                )
                self.assertTrue(seg['ok'], f'wl25 edge {idx} failed: {seg}')
                self.assertTrue(seg['slope_ok'], f'wl25 edge {idx} slope fail: {seg}')
                self.assertEqual(seg['bad_edge_count'], 0, f'wl25 edge {idx} bad edges: {seg}')
            for idx in range(len(anchors) - 1):
                seg = nav.plan_path_world(
                    anchors[idx], anchors[idx + 1],
                    map_id=0, max_slope_deg=50.0, allow_lateral_bypass=False,
                )
                self.assertTrue(seg['ok'], f'if->wl25 transit seg {idx} failed: {seg}')
                self.assertTrue(seg['slope_ok'], f'if->wl25 transit seg {idx} slope fail: {seg}')
                self.assertEqual(seg['bad_edge_count'], 0, f'if->wl25 transit seg {idx} bad edges: {seg}')

    def test_wetlands_28_31_field_profile_validation(self):
        import json
        from wowclient.constants import HASH_ZONE_WETLANDS
        from wowclient.field_session import FIELD_PROFILES, ROUTES, load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator

        self.assertIn('wetlands-28-31', FIELD_PROFILES)
        prof = load_field_profile('wetlands-28-31')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_WETLANDS)
        self.assertEqual(prof['route'], 'wetlands_28_31_v1.json')
        self.assertEqual(prof['exclusions'], [])
        self.assertEqual(prof['target_levels'], [26, 31])
        self.assertEqual(prof['pull_delta'], 2)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['max_recoveries'], 5)
        self.assertEqual(prof['max_slope_deg'], 44.0)
        self.assertTrue(prof['disable_chase'])
        self.assertFalse(prof['slow_push_approach'])
        self.assertGreaterEqual(prof['slow_push_approach_step_s'], 5.0)
        self.assertFalse(prof['prefer_explicit_escape_anchor'])
        self.assertNotIn('icy_veins_key', prof['action_bar_overrides'])
        self.assertNotIn('blink_key', prof['action_bar_overrides'])
        self.assertNotIn('evocation_key', prof['action_bar_overrides'])
        self.assertNotIn('cone_of_cold_key', prof['action_bar_overrides'])
        self.assertNotIn('mana_gem_key', prof['action_bar_overrides'])
        self.assertEqual(prof['action_bar_overrides']['ice_barrier_key'], 'none')
        self.assertTrue(prof['wand_finisher_enabled'])
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['bad_edge_count'], 0)
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 20.0)
        self.assertGreaterEqual(prof['validation']['length_yd'], 850.0)
        self.assertLessEqual(prof['validation']['length_yd'], 1300.0)
        self.assertEqual(len(prof['world']), 24)
        self.assertIsNotNone(prof['escape'])
        self.assertAlmostEqual(prof['escape'][0], 0.6787, delta=0.002)
        self.assertAlmostEqual(prof['escape'][1], 0.3834, delta=0.002)

        route_doc = json.loads((ROUTES / 'wetlands_28_31_v1.json').read_text(encoding='utf-8'))
        mobs = route_doc['nearby_mobs_acore_world']
        total_mobs = sum(int(m['count_45yd']) for m in mobs)
        self.assertGreaterEqual(total_mobs, 25)
        self.assertGreaterEqual(total_mobs / (prof['validation']['length_yd'] / 100.0), 2.5)
        for bad_kw in ('matriarch', 'whelp', 'dark iron', 'dragonmaw', 'mosshide', 'bluegill', 'wyrmkin'):
            self.assertFalse(any(bad_kw in m['name'].lower() for m in mobs), bad_kw)
        hazards = route_doc['hazard_clearances_yd']
        self.assertGreaterEqual(hazards['Razormaw Matriarch'], 65.0)
        self.assertGreaterEqual(hazards['Flamesnorting Whelp'], 95.0)

        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=[], max_slope_deg=44.0)
        if nav.available():
            wps = route_doc['waypoints_world']
            for idx in range(len(wps)):
                seg = nav.plan_path_world(
                    wps[idx], wps[(idx + 1) % len(wps)],
                    map_id=0, max_slope_deg=44.0, allow_lateral_bypass=False,
                )
                self.assertTrue(seg['ok'], f'wl28 edge {idx} failed: {seg}')
                self.assertTrue(seg['slope_ok'], f'wl28 edge {idx} slope fail: {seg}')
                self.assertEqual(seg['bad_edge_count'], 0, f'wl28 edge {idx} bad edges: {seg}')
            app = route_doc['approach_anchors_world']
            for idx in range(len(app) - 1):
                seg = nav.plan_path_world(
                    app[idx], app[idx + 1],
                    map_id=0, max_slope_deg=44.0, allow_lateral_bypass=False,
                )
                self.assertTrue(seg['ok'], f'wl28 approach seg {idx} failed: {seg}')
                self.assertTrue(seg['slope_ok'], f'wl28 approach seg {idx} slope fail: {seg}')
                self.assertEqual(seg['bad_edge_count'], 0, f'wl28 approach seg {idx} bad edges: {seg}')

    def test_stv_nesingwary_32_34_new_and_34_36_field_profile_validation(self):
        import math
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, world_to_zone_norm
        from wowclient.field_session import FIELD_PROFILES, load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator
        from wowclient.parity_gate import validate_field_session_parity
        from wowclient.patrol import _segment_hits_exclusion_boxes

        specs = (
            ('stv-nesingwary-32-34-new', '53aaf0f86cb24c93a95fc2aee114a2ba', 18, [32, 35], 2600, 680.0, 780.0),
            ('stv-nesingwary-34-36', 'ee4156d522052ffd9e31e0c4e14e367a', 31, [33, 36], 2800, 1000.0, 1120.0),
            ('stv-nesingwary-34-36-new', 'c8a32d6951d1d5b95f293f7f06006e61', 25, [33, 36], 2800, 650.0, 730.0),
        )
        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=[], max_slope_deg=44.0, bypass_cache_path=None)

        for pname, pid, n_wps, levels, hp, min_len, max_len in specs:
            self.assertIn(pname, FIELD_PROFILES)
            prof = load_field_profile(pname)
            self.assertEqual(prof['zone_hash'], HASH_ZONE_STRANGLETHORN)
            self.assertEqual(prof['route'], 'stv_nesingwary_30_36_v1.json')
            self.assertEqual(prof['patrol_id'], pid)
            self.assertEqual(len(prof['world']), n_wps)
            self.assertEqual(prof['target_levels'], levels)
            self.assertEqual(prof['target_hp'], hp)
            self.assertEqual(prof['max_slope_deg'], 44.0)
            self.assertTrue(prof['wand_finisher_enabled'])
            self.assertEqual(prof['safe_anchor_world_xy'], [-11609.3, -52.95])
            self.assertEqual(len(prof['escape_paths']), 2)
            self.assertGreaterEqual(len(prof['boxes']), 3)
            self.assertTrue(prof['validation']['ok'], prof['validation'])
            self.assertEqual(prof['validation']['bad_edge_count'], 0)
            self.assertEqual(prof['validation']['exclusion_hits'], 0)
            self.assertGreaterEqual(prof['validation']['length_yd'], min_len)
            self.assertLessEqual(prof['validation']['length_yd'], max_len)

            gate = validate_field_session_parity(prof, turn_mode='mouse_rmb')
            self.assertTrue(gate['ok'], f'{pname} parity gate failed: {gate}')

            # Verify every patrol waypoint is within escape_path_max_entry_dist_yd of an escape entry
            max_entry_d = float(prof.get('escape_path_max_entry_dist_yd', 240.0))
            ep_starts = [ep['waypoints_world'][0] for ep in prof['escape_paths']]
            for wp in prof['world']:
                nearest_d = min(math.hypot(wp[0] - s[0], wp[1] - s[1]) for s in ep_starts)
                self.assertLessEqual(nearest_d, max_entry_d, f'{pname} wp {wp} too far from escape entry ({nearest_d:.1f}yd)')

            # Verify escape paths stay outside danger exclusion boxes and terminate at Nesingwary safe anchor
            sa = prof['safe_anchor_world_xy']
            for ep in prof['escape_paths']:
                pts = ep['waypoints_world']
                self.assertGreaterEqual(len(pts), 2)
                self.assertLess(math.hypot(pts[-1][0] - sa[0], pts[-1][1] - sa[1]), 1.0)
                enorm = [world_to_zone_norm(p[0], p[1], HASH_ZONE_STRANGLETHORN) for p in pts]
                for a, b in zip(enorm, enorm[1:]):
                    self.assertFalse(_segment_hits_exclusion_boxes(a, b, prof['boxes']), f'{pname} escape {ep["name"]} hit exclusion box')

            if nav.available():
                wps = prof['world']
                for idx in range(len(wps)):
                    seg = nav.plan_path_world(
                        wps[idx], wps[(idx + 1) % len(wps)],
                        map_id=0, max_slope_deg=44.0, allow_lateral_bypass=False,
                    )
                    self.assertTrue(seg['ok'], f'{pname} edge {idx} failed: {seg}')
                    self.assertTrue(seg['slope_ok'], f'{pname} edge {idx} slope fail: {seg}')
                    self.assertEqual(seg['bad_edge_count'], 0, f'{pname} edge {idx} bad edges: {seg}')
                for ep in prof['escape_paths']:
                    pts = ep['waypoints_world']
                    for idx in range(len(pts) - 1):
                        seg = nav.plan_path_world(
                            pts[idx], pts[idx + 1],
                            map_id=0, max_slope_deg=44.0, allow_lateral_bypass=False,
                        )
                        self.assertTrue(seg['ok'], f'{pname} escape {ep["name"]} seg {idx} failed: {seg}')
                        self.assertTrue(seg['slope_ok'], f'{pname} escape {ep["name"]} seg {idx} slope fail: {seg}')
                        self.assertEqual(seg['bad_edge_count'], 0, f'{pname} escape {ep["name"]} seg {idx} bad edges: {seg}')

            if pname == 'stv-nesingwary-34-36-new':
                from wowclient.combat import _plan_escape_paths_3d

                self.assertTrue(prof['disable_chase'])
                world_pts = [list(p) for p in prof['world']]
                self.assertEqual(prof['escape_paths'][0]['waypoints_world'][:16], list(reversed(world_pts[:16])))
                self.assertEqual(prof['escape_paths'][1]['waypoints_world'][:25], list(reversed(world_pts)))
                # Verify runtime escape planner snaps on-rail and retreats strictly in reverse order
                for wp_idx, exp_next_idx in ((9, 8), (19, 18), (0, None)):
                    wx, wy, wz = prof['world'][wp_idx]
                    nx, ny = world_to_zone_norm(wx, wy, HASH_ZONE_STRANGLETHORN)
                    _fn, info, _tr = _plan_escape_paths_3d(
                        {'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': nx, 'pos_y': ny, 'pos_z': wz},
                        nav3d=nav,
                        escape_paths=prof['escape_paths'],
                        max_entry_dist_yd=240.0,
                    )
                    self.assertTrue(info and info.get('used'), f'WP#{wp_idx} escape plan failed: {info}')
                    self.assertEqual(info.get('entry_mode'), 'on_rail', info)
                    first_target = info['waypoints_world'][0]
                    if exp_next_idx is not None:
                        exp_pt = prof['world'][exp_next_idx]
                        self.assertLess(math.hypot(first_target[0] - exp_pt[0], first_target[1] - exp_pt[1]), 0.5)
                    else:
                        # From WP#00, exits straight NE toward Nesingwary rather than looping back
                        self.assertGreater(first_target[0], wx)

    def test_dustwallow_36_38_and_39_41_ooze_routes_escape_and_boat_transit(self):
        import math
        from wowclient.boat_transit import (
            MENETHIL_THERAMORE_TAXI_PATH_ID,
            MENETHIL_THERAMORE_TRANSPORT_ENTRY,
            build_boat_transit_plan,
            run_boat_transit,
            validate_boat_route_data,
        )
        from wowclient.cli import _load_canonical_walk_route
        from wowclient.combat import _plan_escape_paths_3d
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_WETLANDS, world_to_zone_norm
        from wowclient.field_session import FIELD_PROFILES, load_field_profile
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path
        from wowclient.patrol import _segment_hits_exclusion_boxes

        nav = Detour3DNavigator()
        for pname, exp_wps in (('dustwallow-36-38', 32), ('dustwallow-39-41-ooze', 42)):
            self.assertIn(pname, FIELD_PROFILES)
            prof = load_field_profile(pname)
            self.assertEqual(prof['zone_hash'], HASH_ZONE_DUSTWALLOW)
            self.assertEqual(len(prof['world']), exp_wps)
            self.assertTrue(prof['validation']['ok'], prof['validation'])
            self.assertEqual(prof['validation']['bad_edge_count'], 0)
            self.assertEqual(prof['validation']['exclusion_hits'], 0)
            self.assertLessEqual(prof['validation']['max_slope_deg'], 44.0)

            # Verify reverse loop slope & exclusion safety too
            rev_val = validate_execution_path(
                list(reversed(prof['world'])) + [prof['world'][-1]],
                1,
                prof['exclusions'],
                44.0,
            )
            self.assertTrue(rev_val['ok'], f'{pname} reverse validation failed: {rev_val}')
            self.assertEqual(rev_val['bad_edge_count'], 0)
            self.assertEqual(rev_val['exclusion_hits'], 0)

            # Verify every escape path passes 3D validation and clears danger boxes
            self.assertEqual(len(prof['escape_paths']), 2)
            for ep in prof['escape_paths']:
                pts = ep['waypoints_world']
                ep_val = validate_execution_path(pts, 1, prof['exclusions'], 44.0)
                self.assertTrue(ep_val['ok'], f'{pname} escape {ep["name"]} invalid: {ep_val}')
                self.assertEqual(ep_val['bad_edge_count'], 0)
                self.assertEqual(ep_val['exclusion_hits'], 0)
                enorm = [world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in pts]
                for a, b in zip(enorm, enorm[1:]):
                    self.assertFalse(
                        _segment_hits_exclusion_boxes(a, b, prof['boxes']),
                        f'{pname} escape {ep["name"]} hit exclusion box',
                    )

            # Verify 100% on-rail snap across representative patrol waypoints
            for wp_idx in (0, len(prof['world']) // 3, (2 * len(prof['world'])) // 3, len(prof['world']) - 1):
                wx, wy, wz = prof['world'][wp_idx]
                nx, ny = world_to_zone_norm(wx, wy, HASH_ZONE_DUSTWALLOW)
                _fn, info, _tr = _plan_escape_paths_3d(
                    {'zone_hash': HASH_ZONE_DUSTWALLOW, 'pos_x': nx, 'pos_y': ny, 'pos_z': wz},
                    nav3d=nav,
                    escape_paths=prof['escape_paths'],
                    max_entry_dist_yd=240.0,
                )
                self.assertTrue(info and info.get('used'), f'{pname} WP#{wp_idx} escape plan failed: {info}')
                self.assertEqual(info.get('entry_mode'), 'on_rail', info)

        # Verify Theramore -> Dustwallow 3D walk routes load cleanly
        for rname, min_len in (
            ('theramore-dustwallow-36-38', 100),
            ('dustwallow-36-38-to-39-41-ooze', 25),
            ('theramore-dustwallow-39-41-ooze', 140),
        ):
            rpts = _load_canonical_walk_route(rname)
            self.assertGreaterEqual(len(rpts), min_len, rname)

        # Verify Menethil <-> Theramore boat transit module & 3D pier routes
        plan = build_boat_transit_plan('menethil_to_theramore')
        self.assertEqual(plan.transport_entry, MENETHIL_THERAMORE_TRANSPORT_ENTRY)
        self.assertEqual(plan.origin_dock.zone_hash, HASH_ZONE_WETLANDS)
        self.assertEqual(plan.dest_dock.zone_hash, HASH_ZONE_DUSTWALLOW)
        self.assertGreaterEqual(len(plan.origin_fm_to_pier_world), 10)
        self.assertGreaterEqual(len(plan.dest_pier_to_fm_world), 12)
        bval = validate_boat_route_data()
        self.assertTrue(bval['ok'], bval)
        self.assertEqual(bval['taxi_path_id'], MENETHIL_THERAMORE_TAXI_PATH_ID)
        dry = run_boat_transit(None, direction='menethil_to_theramore', dry_run=True)
        self.assertEqual(dry['result'], 'dry_run_ok')

    def test_boat_transit_gangplank_geometry_full_cycle_boarding_anti_drown_and_disembark(self):
        from unittest import mock
        from wowclient import boat_transit
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_WETLANDS, world_to_zone_norm
        from wowclient.navigation import WalkResult

        # 1. Verify dual-end gangplank alignment, deck classification, and mast-bypass disembark paths
        m2t = boat_transit.build_boat_transit_plan('menethil_to_theramore')
        t2m = boat_transit.build_boat_transit_plan('theramore_to_menethil')
        for plan in (m2t, t2m):
            self.assertEqual(len(plan.dest_disembark_path_world), 4)
            self.assertEqual(plan.dest_disembark_path_world[-1], plan.dest_dock.pier_wait_world)
            self.assertEqual(plan.origin_fm_to_pier_world[-1], plan.origin_dock.pier_wait_world)
            self.assertEqual(plan.dest_pier_to_fm_world[0], plan.dest_dock.pier_wait_world)

            # Pier wait spot is NOT on boat deck; dry board spot IS on boat deck; wet board spot is NOT
            pw_nx, pw_ny = world_to_zone_norm(
                plan.origin_dock.pier_wait_world[0],
                plan.origin_dock.pier_wait_world[1],
                plan.origin_dock.zone_hash,
            )
            bs_nx, bs_ny = world_to_zone_norm(
                plan.origin_dock.board_step_world[0],
                plan.origin_dock.board_step_world[1],
                plan.origin_dock.zone_hash,
            )
            self.assertFalse(boat_transit.is_on_boat_deck(
                {'zone_hash': plan.origin_dock.zone_hash, 'pos_x': pw_nx, 'pos_y': pw_ny, 'dead': False},
                plan.origin_dock,
            ))
            self.assertTrue(boat_transit.is_on_boat_deck(
                {'zone_hash': plan.origin_dock.zone_hash, 'pos_x': bs_nx, 'pos_y': bs_ny, 'dead': False},
                plan.origin_dock,
            ))
            self.assertFalse(boat_transit.is_on_boat_deck(
                {
                    'zone_hash': plan.origin_dock.zone_hash,
                    'pos_x': bs_nx,
                    'pos_y': bs_ny,
                    'dead': False,
                    'water_breath_active': True,
                },
                plan.origin_dock,
            ))

        # Verify Menethil pier_wait shifted to gangplank (not old hull-wall coord [-3904.06, -605.16])
        self.assertGreater(m2t.origin_dock.pier_wait_world[0], -3898.0)
        self.assertGreater(m2t.origin_dock.pier_wait_world[1], -603.0)

        def _make_state(zh, wx, wy, *, speed=0.0, water=False):
            nx, ny = world_to_zone_norm(wx, wy, zh)
            return {
                'zone_hash': zh,
                'pos_x': nx,
                'pos_y': ny,
                'facing': 1.5,
                'speed': speed,
                'dead': False,
                'combat': False,
                'water_breath_active': water,
                'water_breath_telemetry': True,
                'health': 1200,
                'max_health': 1200,
            }

        # 2. Full-cycle boarding (>6 probes), live read()+persist() refresh, loading gap,
        #    post-arrival ocean sail-in settle, and mast-bypass gangplank disembark.
        class _FakeBoatRuntime:
            def __init__(self, initial_state):
                self.t = 0.0
                self.running = True
                self.state = dict(initial_state)
                self.phases = []
                self.persist_calls = 0
                self.read_calls = 0
                self.scripted_reads = []

            def clock(self):
                return self.t

            def sleep(self, dt):
                self.t += float(dt)

            def phase(self, name):
                self.phases.append(name)

            def persist(self, force=False):
                self.persist_calls += 1

            def send_key(self, vk, down):
                return None

            def wait_ready(self):
                return dict(self.state)

            def read(self, *, allow_ui_open=False, retry_decode_s=0.0):
                self.read_calls += 1
                if self.scripted_reads:
                    nxt = self.scripted_reads.pop(0)
                    if isinstance(nxt, Exception):
                        raise nxt
                    self.state = dict(nxt)
                return dict(self.state)

        men_wait = m2t.origin_dock.pier_wait_world
        men_board = m2t.origin_dock.board_step_world
        th_wait = m2t.dest_dock.pier_wait_world
        # Player boarded on +Y side at Menethil -> arrives at Theramore near (-4021.14, -4746.79)
        th_arrived_on_deck = (-4021.14, -4746.79, 6.10)
        th_ocean_entry = (-4350.0, -5050.0, 6.10)

        rt = _FakeBoatRuntime(_make_state(HASH_ZONE_WETLANDS, men_wait[0], men_wait[1]))
        board_probe_calls = []
        disembark_goals = []

        def _fake_walk_route(runtime, waypoints, **kwargs):
            return {'result': 'completed', 'final': dict(runtime.state)}

        def _fake_walk_to_wp(goal, state, **kwargs):
            # Origin boarding probes: first 8 attempts blocked (boat not docked yet -> >6 cap!);
            # attempt 9 boards cleanly onto Menethil boat deck!
            if state['zone_hash'] == HASH_ZONE_WETLANDS:
                board_probe_calls.append(rt.t)
                if len(board_probe_calls) < 9:
                    return WalkResult(reached=False, reason='stalled', state=dict(state))
                boarded = _make_state(HASH_ZONE_WETLANDS, men_board[0], men_board[1])
                rt.state = dict(boarded)
                # After boarding, simulate 2 loading-screen gaps, then ocean sail-in at Theramore,
                # then stationary dock settle at Theramore!
                rt.scripted_reads = [
                    ValueError('loading_screen_frame_1'),
                    RuntimeError('waiting for advancing game frames'),
                    _make_state(HASH_ZONE_DUSTWALLOW, th_ocean_entry[0], th_ocean_entry[1]),
                    _make_state(HASH_ZONE_DUSTWALLOW, -4150.0, -4850.0),
                    _make_state(HASH_ZONE_DUSTWALLOW, th_arrived_on_deck[0], th_arrived_on_deck[1]),
                    _make_state(HASH_ZONE_DUSTWALLOW, th_arrived_on_deck[0], th_arrived_on_deck[1]),
                    _make_state(HASH_ZONE_DUSTWALLOW, th_arrived_on_deck[0], th_arrived_on_deck[1]),
                    _make_state(HASH_ZONE_DUSTWALLOW, th_arrived_on_deck[0], th_arrived_on_deck[1]),
                    _make_state(HASH_ZONE_DUSTWALLOW, th_arrived_on_deck[0], th_arrived_on_deck[1]),
                ]
                return WalkResult(reached=True, reason='stop_condition', state=dict(boarded))
            # Destination disembark legs
            disembark_goals.append(goal)
            dest_st = dict(state, pos_x=goal[0], pos_y=goal[1])
            rt.state = dict(dest_st)
            return WalkResult(reached=True, reason='arrived', state=dict(dest_st))

        with mock.patch.object(boat_transit, 'walk_route_guarded', side_effect=_fake_walk_route), \
             mock.patch.object(boat_transit, 'walk_to_waypoint', side_effect=_fake_walk_to_wp):
            res = boat_transit.run_boat_transit(
                rt,
                direction='menethil_to_theramore',
                board_timeout_s=360.0,
                sail_timeout_s=240.0,
                poll_interval_s=1.0,
                board_probe_interval_s=12.0,
                settle_stationary_s=3.0,
            )

        self.assertEqual(res['result'], 'completed', res)
        self.assertEqual(len(board_probe_calls), 9)  # Must exceed legacy 6-attempt cap!
        self.assertEqual(res['sailing']['board_attempts'], 9)
        self.assertTrue(res['sailing']['on_board'])
        self.assertGreaterEqual(res['sailing']['loading_gap_reads'], 2)
        self.assertGreater(res['sailing']['telemetry_reads'], 10)
        self.assertGreater(rt.persist_calls, 10)
        self.assertTrue(res['disembark_settle']['settled'])
        self.assertEqual(res['disembark']['status'], 'completed')
        self.assertEqual(res['disembark']['start_idx'], 0)  # Started at foredeck mast-bypass waypoint
        self.assertEqual(len(disembark_goals), 4)
        self.assertEqual(
            rt.phases,
            [
                'boat_walk_to_pier',
                'boat_wait_and_board',
                'boat_sailing',
                'boat_disembark_wait',
                'boat_disembark',
                'boat_walk_to_fm',
            ],
        )

        # 3. Anti-drown guard: water_breath_active=True during boarding probe immediately aborts
        rt_wet = _FakeBoatRuntime(_make_state(HASH_ZONE_WETLANDS, men_wait[0], men_wait[1]))
        wet_state = _make_state(HASH_ZONE_WETLANDS, men_board[0], men_board[1], water=True)

        with mock.patch.object(boat_transit, 'walk_to_waypoint',
                               return_value=WalkResult(reached=True, reason='stop_condition', state=wet_state)), \
             mock.patch.object(boat_transit, 'surface_and_escape_water',
                               return_value={'triggered': True, 'surfaced': True, 'state': wet_state}) as m_surf:
            res_wet = boat_transit.run_boat_transit(
                rt_wet,
                direction='menethil_to_theramore',
                walk_to_pier=False,
                board_timeout_s=60.0,
                poll_interval_s=1.0,
            )

        self.assertEqual(res_wet['result'], 'fell_into_water_during_boarding')
        self.assertEqual(res_wet['sailing']['board_attempts'], 1)
        m_surf.assert_called_once()

        # 4. Passive departure drift detection: moving >= 2.5 yd with speed=0 marks on_board without extra probes
        rt_drift = _FakeBoatRuntime(_make_state(HASH_ZONE_WETLANDS, men_wait[0], men_wait[1]))
        rt_drift.scripted_reads = [
            _make_state(HASH_ZONE_WETLANDS, men_wait[0], men_wait[1]),
            _make_state(HASH_ZONE_WETLANDS, men_wait[0] + 4.0, men_wait[1] + 2.0, speed=0.0),
            _make_state(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
            _make_state(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
            _make_state(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
            _make_state(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
            _make_state(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
        ]
        with mock.patch.object(boat_transit, 'walk_to_waypoint') as m_walk_drift, \
             mock.patch.object(boat_transit, 'walk_route_guarded', side_effect=_fake_walk_route):
            res_drift = boat_transit.run_boat_transit(
                rt_drift,
                direction='menethil_to_theramore',
                walk_to_pier=False,
                attempt_board_step=True,
                board_probe_interval_s=30.0,
                poll_interval_s=1.0,
                settle_stationary_s=3.0,
            )
            # Initial probe at t=0 didn't run because we set scripted_reads[0]=wait_ready,
            # wait: probe runs at t=0 before drift if next_probe_at==0; verify drift still transitions!
        self.assertEqual(res_drift['result'], 'completed', res_drift)
        self.assertTrue(res_drift['sailing']['on_board'])
        self.assertIn('boat_sailing', rt_drift.phases)

    def test_boat_visual_dock_detection_moving_guard_and_harbor_water_escape(self):
        from pathlib import Path
        from unittest import mock
        import numpy as np
        from PIL import Image
        from wowclient import boat_transit
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_WETLANDS, world_to_zone_norm
        from wowclient.navigation import WalkResult
        from wowclient.nav3d import Detour3DNavigator

        repo_root = Path(__file__).resolve().parents[1]
        docked_snap = repo_root / '.cache' / 'desktop-check' / 'menethil_pier_snap.png'
        sea_snap = repo_root / '.cache' / 'desktop-check' / 'boat_v2_snap.png'

        def _make_synthetic_hull(shift_px: int = 0) -> np.ndarray:
            arr = np.zeros((360, 640, 3), dtype=np.uint8)
            arr[:, :, 0] = 65
            arr[:, :, 1] = 105
            arr[:, :, 2] = 148
            # Textured warm wooden ship hull + mast across the central ROI
            xs = (np.arange(640) - int(shift_px)) % 640
            planks = ((xs % 48) < 24).astype(np.uint8)
            arr[40:230, :, 0] = 128 + planks * 45
            arr[40:230, :, 1] = 88 + planks * 30
            arr[40:230, :, 2] = 48 + planks * 15
            return arr

        def _make_synthetic_sea() -> np.ndarray:
            arr = np.zeros((360, 640, 3), dtype=np.uint8)
            arr[:, :, 0] = 55
            arr[:, :, 1] = 95
            arr[:, :, 2] = 145
            return arr

        if docked_snap.is_file() and sea_snap.is_file():
            docked_arr = np.asarray(Image.open(docked_snap).convert('RGB'), dtype=np.uint8)
            sea_arr = np.asarray(Image.open(sea_snap).convert('RGB'), dtype=np.uint8)
        else:
            docked_arr = _make_synthetic_hull(0)
            sea_arr = _make_synthetic_sea()

        # 1. Single-frame visual separation: docked ship vs open sea
        d_on = boat_transit.detect_boat_docked(docked_arr)
        d_off = boat_transit.detect_boat_docked(sea_arr)
        self.assertTrue(d_on['boat_present'], d_on)
        self.assertGreaterEqual(d_on['warm_wood_ratio'], 0.40)
        self.assertLessEqual(d_on['blue_ratio'], 0.35)
        self.assertGreaterEqual(d_on['mean_rb'], 15.0)

        self.assertFalse(d_off['boat_present'], d_off)
        self.assertLessEqual(d_off['warm_wood_ratio'], 0.25)
        self.assertGreaterEqual(d_off['blue_ratio'], 0.65)
        self.assertLessEqual(d_off['mean_rb'], -20.0)

        # 2. Temporal steady detector: open sea -> moving/departing hull -> steady docked -> departing
        det = boat_transit.BoatDockVisualDetector(steady_duration_s=2.0, min_steady_frames=2, max_steady_mad=7.5)
        r0 = det.observe(sea_arr, now_s=0.0)
        self.assertFalse(r0['docked_and_steady'])
        self.assertEqual(r0['reason'], 'open_sea_no_boat')

        # Moving ship (shifted textured hull across consecutive frames -> high MAD, must NOT board!)
        hull_move_1 = np.roll(docked_arr, 90, axis=1)
        hull_move_2 = np.roll(docked_arr, 180, axis=1)
        r1 = det.observe(hull_move_1, now_s=1.0)
        self.assertTrue(r1['boat_present'])
        self.assertFalse(r1['docked_and_steady'])
        r2 = det.observe(hull_move_2, now_s=2.0)
        self.assertTrue(r2['boat_present'])
        self.assertFalse(r2['docked_and_steady'])
        self.assertEqual(r2['reason'], 'boat_moving')
        self.assertGreater(r2['frame_mad'], 7.5)

        # Ship settles and stays stationary for >= 2.0s across 3 frames (2 steady intervals)
        r3 = det.observe(docked_arr, now_s=3.0)
        self.assertFalse(r3['docked_and_steady'])  # jump from hull_move_2 -> docked_arr is still moving
        r4 = det.observe(docked_arr, now_s=4.0)
        self.assertFalse(r4['docked_and_steady'])  # only 1.0s steady so far
        self.assertEqual(r4['reason'], 'boat_settling')
        r5 = det.observe(docked_arr, now_s=5.0)
        self.assertTrue(r5['docked_and_steady'], r5)
        self.assertEqual(r5['reason'], 'boat_docked_steady')
        self.assertGreaterEqual(r5['steady_s'], 2.0)

        # Sudden departure immediately revokes docked_and_steady
        r6 = det.observe(hull_move_1, now_s=6.0)
        self.assertFalse(r6['docked_and_steady'])
        self.assertEqual(r6['reason'], 'boat_moving')

        # 3. Visual-guarded run_boat_transit: turn_to aligns facing, refuses to board while open sea / moving,
        #    boards decisively (max_step_s in [0.45, 0.50]) once steady, handles WalkResult.steps list,
        #    and attaches rt.report['boat'] on both normal and early-exit paths.
        m2t = boat_transit.build_boat_transit_plan('menethil_to_theramore')
        t2m = boat_transit.build_boat_transit_plan('theramore_to_menethil')
        men_wait = m2t.origin_dock.pier_wait_world
        men_board = m2t.origin_dock.board_step_world
        th_wait = m2t.dest_dock.pier_wait_world

        def _mk(zh, wx, wy, *, facing=0.2, water=False, speed=0.0):
            nx, ny = world_to_zone_norm(wx, wy, zh)
            return {
                'zone_hash': zh,
                'pos_x': nx,
                'pos_y': ny,
                'facing': facing,
                'speed': speed,
                'dead': False,
                'combat': False,
                'water_breath_active': water,
                'water_breath_telemetry': True,
                'health': 1107,
                'max_health': 1107,
            }

        class _VisualBoatRuntime:
            def __init__(self, initial_state, frames):
                self.t = 0.0
                self.running = True
                self.state = dict(initial_state)
                self.frames = list(frames)
                self.last_image = self.frames[0] if self.frames else None
                self.phases = []
                self.report = {}
                self.scripted_reads = []

            def clock(self):
                return self.t

            def sleep(self, dt):
                self.t += float(dt)

            def phase(self, name):
                self.phases.append(name)

            def persist(self, force=False):
                return None

            def send_key(self, vk, down):
                return None

            def wait_ready(self):
                return dict(self.state)

            def capture(self):
                return self.last_image

            def read(self, *, allow_ui_open=False, retry_decode_s=0.0):
                if self.frames:
                    self.last_image = self.frames.pop(0)
                if self.scripted_reads:
                    self.state = dict(self.scripted_reads.pop(0))
                return dict(self.state)

        frame_seq = [
            sea_arr,      # initial wait_ready / read
            sea_arr,      # t=0 open sea
            hull_move_1,  # t=1 arriving
            hull_move_2,  # t=2 still moving
            docked_arr,   # t=3 arrives at stop
            docked_arr,   # t=4 settling (1.0s)
            docked_arr,   # t=5 docked & steady (2.0s) -> BOARD NOW!
            docked_arr,
        ]
        rt_vis = _VisualBoatRuntime(_mk(HASH_ZONE_WETLANDS, men_wait[0], men_wait[1]), frame_seq)
        turn_calls = []
        board_calls = []

        def _fake_turn_to(goal_facing, state, **kwargs):
            turn_calls.append(goal_facing)
            st = dict(state, facing=goal_facing)
            rt_vis.state = dict(st)
            return st

        def _fake_walk_vis(goal, state, **kwargs):
            board_calls.append((rt_vis.t, kwargs.get('max_step_s')))
            boarded = _mk(HASH_ZONE_WETLANDS, men_board[0], men_board[1])
            rt_vis.state = dict(boarded)
            rt_vis.scripted_reads = [
                _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
            ]
            # Non-empty list of steps (regression guard for WalkResult.steps list TypeError!)
            return WalkResult(reached=True, reason='stop_condition', state=dict(boarded), steps=[{'i': 1}, {'i': 2}])

        with mock.patch.object(boat_transit, 'turn_to', side_effect=_fake_turn_to), \
             mock.patch.object(boat_transit, 'walk_to_waypoint', side_effect=_fake_walk_vis), \
             mock.patch.object(boat_transit, 'walk_route_guarded',
                               return_value={'result': 'completed', 'final': _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1])}):
            res_vis = boat_transit.run_boat_transit(
                rt_vis,
                direction='menethil_to_theramore',
                walk_to_pier=False,
                board_timeout_s=60.0,
                sail_timeout_s=60.0,
                poll_interval_s=1.0,
                settle_stationary_s=2.0,
            )

        self.assertEqual(res_vis['result'], 'completed', res_vis)
        self.assertEqual(len(turn_calls), 1)
        self.assertEqual(len(board_calls), 1)
        self.assertGreaterEqual(board_calls[0][0], 5.0)  # Must NOT board during open sea or moving frames!
        self.assertGreaterEqual(board_calls[0][1], 0.45)
        self.assertLessEqual(board_calls[0][1], 0.50)
        self.assertEqual(res_vis['board_step']['walk']['steps'], 2)
        self.assertIs(rt_vis.report.get('boat'), res_vis)
        self.assertTrue(res_vis['boat_visual']['docked_and_steady'])

        # Early exit still populates rt.report['boat']
        rt_early = _VisualBoatRuntime({'zone_hash': 99999, 'pos_x': 0.5, 'pos_y': 0.5, 'dead': False}, [])
        res_early = boat_transit.run_boat_transit(rt_early, direction='menethil_to_theramore')
        self.assertEqual(res_early['result'], 'wrong_origin_zone')
        self.assertIs(rt_early.report.get('boat'), res_early)

        # 4. Harbor water detection & automatic shore swim-out rescue (Menethil & Theramore)
        nav = Detour3DNavigator()
        nav_opt = nav if nav.available() else None
        asf_water_st = {
            'zone_hash': HASH_ZONE_WETLANDS,
            'pos_x': 0.048722056916151675,
            'pos_y': 0.6357671473258564,
            'facing': 1.94,
            'speed': 0.0,
            'dead': False,
            'combat': False,
            'water_breath_active': False,
            'water_breath_telemetry': True,
            'health': 1107,
            'max_health': 1107,
        }
        self.assertTrue(boat_transit.is_in_harbor_water(asf_water_st, m2t.origin_dock, nav3d=nav_opt))
        self.assertFalse(boat_transit.is_in_harbor_water(
            _mk(HASH_ZONE_WETLANDS, men_wait[0], men_wait[1]), m2t.origin_dock, nav3d=nav_opt,
        ))
        self.assertTrue(boat_transit.is_in_harbor_water(
            _mk(HASH_ZONE_DUSTWALLOW, t2m.origin_dock.board_step_world[0], t2m.origin_dock.board_step_world[1]),
            t2m.origin_dock,
            nav3d=nav_opt,
        ))
        self.assertFalse(boat_transit.is_in_harbor_water(
            _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]), t2m.origin_dock, nav3d=nav_opt,
        ))

        # Starting right at Asf's Menethil water position automatically swims ashore -> walks to pier -> boards!
        rt_rescue = _VisualBoatRuntime(asf_water_st, [docked_arr] * 12)
        rescue_wps = []

        def _fake_walk_rescue(goal, state, **kwargs):
            rescue_wps.append(goal)
            nxt = dict(state, pos_x=goal[0], pos_y=goal[1])
            rt_rescue.state = dict(nxt)
            if goal == m2t.origin_board_step_norm:
                rt_rescue.scripted_reads = [
                    _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                    _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                    _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                    _mk(HASH_ZONE_DUSTWALLOW, th_wait[0], th_wait[1]),
                ]
            return WalkResult(reached=True, reason='arrived', state=dict(nxt), steps=[{'s': 1}])

        def _fake_route_rescue(runtime, waypoints, **kwargs):
            end = waypoints[-1]
            nxt = dict(runtime.state, pos_x=end[0], pos_y=end[1])
            runtime.state = dict(nxt)
            return {'result': 'completed', 'final': dict(nxt)}

        with mock.patch.object(boat_transit, 'turn_to', side_effect=lambda gf, s, **kw: dict(s, facing=gf)), \
             mock.patch.object(boat_transit, 'walk_to_waypoint', side_effect=_fake_walk_rescue), \
             mock.patch.object(boat_transit, 'walk_route_guarded', side_effect=_fake_route_rescue):
            res_rescue = boat_transit.run_boat_transit(
                rt_rescue,
                direction='menethil_to_theramore',
                walk_to_pier=True,
                walk_to_dest_fm=True,
                board_timeout_s=60.0,
                sail_timeout_s=60.0,
                poll_interval_s=1.0,
                settle_stationary_s=2.0,
            )

        self.assertEqual(res_rescue['result'], 'completed', res_rescue)
        self.assertEqual(res_rescue['water_escape']['status'], 'completed')
        self.assertEqual(res_rescue['water_escape']['waypoints_walked'], len(m2t.origin_water_escape_world))
        self.assertEqual(rt_rescue.phases[0], 'boat_water_escape')
        self.assertEqual(rt_rescue.phases[1], 'boat_walk_to_pier')
        self.assertIn('boat_wait_and_board', rt_rescue.phases)
        self.assertIn('boat_sailing', rt_rescue.phases)
        # First N walk_to_waypoint goals must match Menethil water_escape_shore_world
        self.assertEqual(tuple(rescue_wps[:len(m2t.origin_water_escape_norm)]), m2t.origin_water_escape_norm)

    def test_dustwallow_highways_zero_dups_zero_backtracks_slope_le_25_and_gate_centerline(self):
        import json
        import math
        from pathlib import Path
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, world_to_zone_norm, zone_norm_to_world
        from wowclient.navigation import trim_waypoints_from_position
        from wowclient.nav3d import (
            Detour3DNavigator,
            path_forbidden_box_hits,
            validate_execution_path,
        )

        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'
        t36 = json.loads((routes_dir / 'theramore_to_dustwallow_36_38_v1.json').read_text(encoding='utf-8'))
        o39 = json.loads((routes_dir / 'dustwallow_36_38_to_39_41_ooze_v1.json').read_text(encoding='utf-8'))
        fs = json.loads((routes_dir / 'field_sessions_v1.json').read_text(encoding='utf-8'))
        danger_boxes = (
            list(fs['profiles']['dustwallow-36-38'].get('danger_exclusion_boxes_world', []))
            + list(fs['profiles']['dustwallow-39-41-ooze'].get('danger_exclusion_boxes_world', []))
        )
        nav = Detour3DNavigator()

        hwy = t36['waypoints_world']
        conn = o39['waypoints_world']
        merged = list(hwy) + list(conn)[1:]

        for label, wps in (
            ('theramore_to_dustwallow_36_38_v1', hwy),
            ('dustwallow_36_38_to_39_41_ooze_v1', conn),
            ('theramore-dustwallow-39-41-ooze', merged),
        ):
            # 0 duplicate / near-duplicate adjacent waypoints
            for i, (a, b) in enumerate(zip(wps, wps[1:])):
                d2 = math.hypot(b[0] - a[0], b[1] - a[1])
                self.assertGreaterEqual(d2, 3.0, f'{label} duplicate/too-close edge {i}->{i+1}: {a} -> {b}')
            # 0 backtracking / reverse loops (no sharp turn > 105 deg)
            for i in range(1, len(wps) - 1):
                v1 = (wps[i][0] - wps[i - 1][0], wps[i][1] - wps[i - 1][1])
                v2 = (wps[i + 1][0] - wps[i][0], wps[i + 1][1] - wps[i][1])
                l1, l2 = math.hypot(*v1), math.hypot(*v2)
                cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
                turn_deg = math.degrees(math.acos(cos_a))
                self.assertLessEqual(turn_deg, 105.0, f'{label} backtrack turn {turn_deg:.1f}deg at WP{i}')
            # Strictly <= 25 deg bidirectional slope, no z=84 cliff/roof spike, 0 exclusion hits, 0 danger boxes
            val = validate_execution_path(wps, 1, nav.exclusions, 25.0)
            self.assertTrue(val['ok'], f'{label} 3D validation failed: {val}')
            self.assertLessEqual(val['max_slope_deg'], 25.0, f'{label} slope={val["max_slope_deg"]}')
            self.assertEqual(val['exclusion_hits'], 0, f'{label} hit nav3d_exclusions')
            self.assertEqual(path_forbidden_box_hits(wps, danger_boxes), [], f'{label} hit danger box')
            self.assertLess(max(p[2] for p in wps), 50.0, f'{label} has roof/cliff z spike')

        # Verify Theramore West Gate & Stone Bridge centerline alignment and smooth trim from stuck spot
        stuck_norm = (0.641459, 0.449775)
        hwy_norm = [world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW) for p in hwy]
        trimmed = trim_waypoints_from_position(hwy_norm, stuck_norm, arrival_radius=0.00095)
        self.assertGreater(len(trimmed), 100)
        next_w = zone_norm_to_world(*trimmed[0], HASH_ZONE_DUSTWALLOW)
        # Must aim cleanly onto the stone bridge midpoint centerline (-3604.6, -4329.5), NOT north wall
        self.assertLess(math.hypot(next_w[0] - (-3604.6), next_w[1] - (-4329.5)), 20.0, next_w)

    def test_hr038_dustwallow_36_38_entry_path_and_highway_library_metadata(self):
        import json
        from pathlib import Path
        from wowclient.cli import _load_canonical_walk_route
        from wowclient.field_session import load_field_profile
        from wowclient.zone_registry import get_zone_spec

        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'

        # 1. dustwallow_36_38_v1.json includes live-verified :8817 `入场路线 1` (43 pts) + preserved metadata
        dw36 = json.loads((routes_dir / 'dustwallow_36_38_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(dw36.get('route_library_map'), 'dustwallow')
        self.assertEqual(dw36.get('route_library_name'), '尘泥沼泽 战士优化36-38')
        self.assertEqual(
            dw36.get('revision'),
            '01280cef278f026a9a9e2ecdb90a6c5043662c4836e706be3c6d2de1018d2974',
        )
        entry_routes = [
            r for r in (dw36.get('data') or {}).get('routes', [])
            if r.get('type') == 'entry' and r.get('name') == '入场路线 1'
        ]
        self.assertEqual(len(entry_routes), 1)
        self.assertEqual(len(entry_routes[0].get('waypoints', [])), 43)

        # field_sessions_v1.json enables entry_path_passive_transit + entry_path_allow_water
        fs = json.loads((routes_dir / 'field_sessions_v1.json').read_text(encoding='utf-8'))
        fs_prof = fs['profiles']['dustwallow-36-38']
        self.assertTrue(fs_prof.get('entry_path_passive_transit'))
        self.assertTrue(fs_prof.get('entry_path_allow_water'))
        loaded_prof = load_field_profile('dustwallow-36-38')
        self.assertEqual(len(loaded_prof['entry_paths']), 1)
        self.assertEqual(loaded_prof['entry_paths'][0]['name'], '入场路线 1')
        self.assertEqual(len(loaded_prof['entry_paths'][0]['waypoints_world']), 43)

        # 2. Both Dustwallow highway JSONs carry :8817 route_library_map / route_library_name and load cleanly
        expected_highways = (
            ('theramore_to_dustwallow_36_38_v1.json', 'theramore-dustwallow-36-38', '塞拉摩_西门公路至36至38练级区_3D', 155),
            ('dustwallow_36_38_to_39_41_ooze_v1.json', 'dustwallow-36-38-to-39-41-ooze', '尘泥沼泽_36至38至39至41软泥怪公路_3D', 55),
        )
        for fname, walk_key, lib_name, exp_n in expected_highways:
            doc = json.loads((routes_dir / fname).read_text(encoding='utf-8'))
            self.assertEqual(doc.get('route_library_map'), 'dustwallow')
            self.assertEqual(doc.get('route_library_name'), lib_name)
            self.assertEqual((doc.get('route_library') or {}).get('map'), 'dustwallow')
            self.assertEqual((doc.get('route_library') or {}).get('name'), lib_name)
            self.assertEqual(len(doc['waypoints_world']), exp_n)
            norm_pts = _load_canonical_walk_route(walk_key)
            self.assertEqual(len(norm_pts), exp_n)

        # 3. zone_registry resolves Dustwallow cleanly
        zspec = get_zone_spec('dustwallow')
        self.assertEqual(zspec.flight_master_key, 'theramore')
        self.assertEqual(zspec.map_id, 1)


if __name__ == '__main__':
    unittest.main()
