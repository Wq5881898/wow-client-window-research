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


if __name__ == '__main__':
    unittest.main()
