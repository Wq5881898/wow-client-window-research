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


if __name__ == '__main__':
    unittest.main()
