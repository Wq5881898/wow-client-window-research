import json
import math
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.constants import (
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_WETLANDS,
    world_to_zone_norm,
)
from wowclient.nav3d import Detour3DNavigator, validate_execution_path
from wowclient.navigation import (
    GOLDSHIRE_BLACKSMITH_DOOR_IN,
    GOLDSHIRE_BLACKSMITH_TO_ROAD,
    GOLDSHIRE_INN_DOOR_TO_FARLEY,
    GOLDSHIRE_INN_FARLEY_TO_ROAD,
    GOLDSHIRE_ROAD_TO_BLACKSMITH,
    GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH,
    GOLDSHIRE_ROAD_TO_INN_DOOR,
    GOLDSHIRE_ROAD_TO_INN_FARLEY,
    GOLDSHIRE_ROAD_TO_THARYNN,
    GOLDSHIRE_THARYNN_TO_ROAD,
    MENETHIL_FLIGHT_MASTER_TO_GREENBELT,
    MENETHIL_FLIGHT_MASTER_TO_PLAZA,
    MENETHIL_INN_DOOR_TO_HELBREK,
    MENETHIL_INN_HELBREK_TO_PLAZA,
    MENETHIL_PLAZA_TO_FLIGHT_MASTER,
    MENETHIL_PLAZA_TO_INN_DOOR,
    MENETHIL_PLAZA_TO_WETLANDS_GREENBELT,
)
from wowclient.route_library import ROUTE_SCHEMA_V1, local_route_to_library_data
from wowclient.town import (
    FLIGHT_MASTER_PROFILES,
    INNKEEPER_PROFILES,
    MAILBOX_PROFILES,
    load_town_library_route_norm,
    load_town_library_route_world,
)

ROUTES_DIR = SCRIPTS_DIR / 'wowclient' / 'routes'

EXPECTED_EK_TOWN_ROUTES = (
    # Goldshire (Elwynn Forest, map_id=0, zone_hash=48885)
    (
        'goldshire_blacksmith_kurran_v1.json',
        'elwynn',
        '闪金镇_铁匠铺Kurran进出_3D',
        HASH_ZONE_ELWYNN_FOREST,
        15,
        ('outdoor_approach_world', 'indoor_approach_world', 'walk_out_world'),
    ),
    (
        'goldshire_inn_farley_v1.json',
        'elwynn',
        '闪金镇_旅店Farley进出_3D',
        HASH_ZONE_ELWYNN_FOREST,
        11,
        ('outdoor_approach_world', 'indoor_approach_world', 'walk_out_world'),
    ),
    (
        'goldshire_vendor_tharynn_v1.json',
        'elwynn',
        '闪金镇_商贩Tharynn_3D',
        HASH_ZONE_ELWYNN_FOREST,
        7,
        ('walk_out_world',),
    ),
    (
        'goldshire_mailbox_v1.json',
        'elwynn',
        '闪金镇_旅店门口邮箱_3D',
        HASH_ZONE_ELWYNN_FOREST,
        4,
        ('walk_out_world',),
    ),
    # Menethil Harbor (Wetlands, map_id=0, zone_hash=27655)
    (
        'menethil_inn_helbrek_v1.json',
        'wetlands',
        '米奈希尔港_旅店Helbrek进出_3D',
        HASH_ZONE_WETLANDS,
        10,
        ('outdoor_approach_world', 'indoor_approach_world', 'walk_out_world'),
    ),
    (
        'menethil_flight_master_shellei_v1.json',
        'wetlands',
        '米奈希尔港_鸟点Shellei_3D',
        HASH_ZONE_WETLANDS,
        3,
        ('walk_out_world',),
    ),
    (
        'menethil_fm_to_greenbelt_v1.json',
        'wetlands',
        '米奈希尔港_鸟点至绿带练级区_3D',
        HASH_ZONE_WETLANDS,
        18,
        ('plaza_to_greenbelt_world',),
    ),
)


class TestHr038EkTownRoutes(unittest.TestCase):
    def _assert_norm_tuples_equal(self, actual, expected, label, tol=1e-5):
        self.assertEqual(
            len(actual),
            len(expected),
            f'{label}: length mismatch ({len(actual)} vs {len(expected)})',
        )
        for idx, (a, e) in enumerate(zip(actual, expected)):
            self.assertAlmostEqual(
                a[0], e[0], delta=tol,
                msg=f'{label}[{idx}].x mismatch: {a} vs {e}',
            )
            self.assertAlmostEqual(
                a[1], e[1], delta=tol,
                msg=f'{label}[{idx}].y mismatch: {a} vs {e}',
            )

    def test_hr038_ek_town_route_jsons_metadata_and_3d_geometry(self):
        nav = Detour3DNavigator()
        seen_names = set()

        for fname, lib_map, lib_name, zone_hash, exp_n, aux_fields in EXPECTED_EK_TOWN_ROUTES:
            fpath = ROUTES_DIR / fname
            self.assertTrue(fpath.exists(), f'missing HR-038 EK town route JSON: {fpath}')
            doc = json.loads(fpath.read_text(encoding='utf-8'))

            # Metadata & :8817 route-library binding
            self.assertEqual(doc.get('name'), fpath.stem)
            self.assertEqual(doc.get('map_id'), 0)
            self.assertEqual(doc.get('zone'), lib_map)
            self.assertEqual(doc.get('zone_hash'), zone_hash)
            self.assertIs(doc.get('loop'), False)
            self.assertEqual(doc.get('route_library_map'), lib_map)
            self.assertEqual(doc.get('route_library_name'), lib_name)
            self.assertEqual(
                doc.get('route_library'),
                {'map': lib_map, 'source': lib_map, 'name': lib_name, 'loop': False},
            )
            self.assertNotIn((lib_map, lib_name), seen_names)
            seen_names.add((lib_map, lib_name))

            # Primary 3D waypoints
            wps = load_town_library_route_world(fname)
            self.assertEqual(len(wps), exp_n)
            self.assertEqual(doc.get('waypoint_count'), exp_n)

            zs = [pt[2] for pt in wps]
            self.assertEqual(doc.get('z_range'), [min(zs), max(zs)])
            length_2d = round(
                sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(wps, wps[1:])),
                2,
            )
            self.assertAlmostEqual(doc.get('length_yd'), length_2d, delta=0.05)

            # Validate primary + auxiliary 3D segments: 0 duplicate adjacent points, safe slope & exclusions
            for field in ('waypoints_world',) + aux_fields:
                seg = load_town_library_route_world(fname, field=field)
                self.assertGreaterEqual(len(seg), 2, f'{fname}.{field} must have >= 2 waypoints')
                for i, (a, b) in enumerate(zip(seg, seg[1:])):
                    self.assertEqual(len(a), 3)
                    self.assertTrue(all(math.isfinite(v) for v in a))
                    d2 = math.hypot(b[0] - a[0], b[1] - a[1])
                    self.assertGreaterEqual(
                        d2,
                        1.0,
                        f'{fname}.{field} duplicate/too-close edge {i}->{i+1}: {a} -> {b} ({d2:.3f} yd)',
                    )
                val = validate_execution_path(seg, 0, nav.exclusions, 30.0)
                self.assertTrue(val['ok'], f'{fname}.{field} 3D validation failed: {val}')
                self.assertTrue(val['slope_ok'], f'{fname}.{field} slope check failed: {val}')
                self.assertEqual(val['bad_edge_count'], 0)
                self.assertEqual(val['exclusion_hits'], 0, f'{fname}.{field} hit nav3d_exclusions')
                self.assertLessEqual(val['max_slope_deg'], 20.0)
                if field == 'waypoints_world':
                    self.assertAlmostEqual(doc.get('max_slope_deg'), val['max_slope_deg'], delta=0.1)
                    self.assertEqual(doc.get('exclusion_hits'), 0)

        # Ensure pre-existing Goldshire trainer route was NOT modified/overwritten
        zaldimar_path = ROUTES_DIR / 'elwynn_goldshire_to_zaldimar_v1.json'
        self.assertTrue(zaldimar_path.exists())
        zaldimar_doc = json.loads(zaldimar_path.read_text(encoding='utf-8'))
        self.assertEqual(zaldimar_doc.get('name'), '闪金镇_旅店二楼训练师_3D')
        self.assertEqual(len(zaldimar_doc.get('waypoints_world', [])), 16)

    def test_goldshire_routes_roundtrip_match_town_constants(self):
        # 1. Blacksmith Kurran Steele
        bs_doc = json.loads((ROUTES_DIR / 'goldshire_blacksmith_kurran_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(bs_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_blacksmith_kurran_v1.json', zone_hash=HASH_ZONE_ELWYNN_FOREST
            ),
            GOLDSHIRE_ROAD_TO_BLACKSMITH,
            'GOLDSHIRE_ROAD_TO_BLACKSMITH',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_blacksmith_kurran_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='outdoor_approach_world',
            ),
            GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH,
            'GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_blacksmith_kurran_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='indoor_approach_world',
            ),
            GOLDSHIRE_BLACKSMITH_DOOR_IN,
            'GOLDSHIRE_BLACKSMITH_DOOR_IN',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_blacksmith_kurran_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='walk_out_world',
            ),
            GOLDSHIRE_BLACKSMITH_TO_ROAD,
            'GOLDSHIRE_BLACKSMITH_TO_ROAD',
        )

        # 2. Lion's Pride Innkeeper Farley (also matches INNKEEPER_PROFILES['goldshire'])
        inn_doc = json.loads((ROUTES_DIR / 'goldshire_inn_farley_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(inn_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        inn_prof = INNKEEPER_PROFILES['goldshire']
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_inn_farley_v1.json', zone_hash=HASH_ZONE_ELWYNN_FOREST
            ),
            GOLDSHIRE_ROAD_TO_INN_FARLEY,
            'GOLDSHIRE_ROAD_TO_INN_FARLEY',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_inn_farley_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='outdoor_approach_world',
            ),
            inn_prof.outdoor_approach,
            'INNKEEPER_PROFILES[goldshire].outdoor_approach',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_inn_farley_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='indoor_approach_world',
            ),
            inn_prof.indoor_approach,
            'INNKEEPER_PROFILES[goldshire].indoor_approach',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_inn_farley_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='walk_out_world',
            ),
            inn_prof.walk_out,
            'INNKEEPER_PROFILES[goldshire].walk_out',
        )
        self.assertEqual(inn_prof.outdoor_approach, GOLDSHIRE_ROAD_TO_INN_DOOR)
        self.assertEqual(inn_prof.indoor_approach, GOLDSHIRE_INN_DOOR_TO_FARLEY)
        self.assertEqual(inn_prof.walk_out, GOLDSHIRE_INN_FARLEY_TO_ROAD)

        # 3. Trade Supplies vendor Tharynn Bouden
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_vendor_tharynn_v1.json', zone_hash=HASH_ZONE_ELWYNN_FOREST
            ),
            GOLDSHIRE_ROAD_TO_THARYNN,
            'GOLDSHIRE_ROAD_TO_THARYNN',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_vendor_tharynn_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='walk_out_world',
            ),
            GOLDSHIRE_THARYNN_TO_ROAD,
            'GOLDSHIRE_THARYNN_TO_ROAD',
        )

        # 4. Goldshire Mailbox (matches MAILBOX_PROFILES['goldshire'] + road approach/exit)
        mb = MAILBOX_PROFILES['goldshire']
        mb_doc = json.loads((ROUTES_DIR / 'goldshire_mailbox_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(tuple(mb_doc.get('mailbox_world_xy')), mb.world_xy)
        self.assertEqual(tuple(mb_doc.get('stand_world_xy')), mb.stand_world_xy)
        mb_wps = load_town_library_route_world('goldshire_mailbox_v1.json')
        mb_out = load_town_library_route_world('goldshire_mailbox_v1.json', field='walk_out_world')
        self.assertEqual(mb_wps[-1][:2], mb.stand_world_xy)
        self.assertEqual(mb_out[0][:2], mb.stand_world_xy)
        mb_stand_norm = tuple(
            round(v, 5) for v in world_to_zone_norm(mb.stand_world_xy[0], mb.stand_world_xy[1], HASH_ZONE_ELWYNN_FOREST)
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_mailbox_v1.json', zone_hash=HASH_ZONE_ELWYNN_FOREST
            ),
            GOLDSHIRE_ROAD_TO_INN_DOOR[:3] + (mb_stand_norm,),
            'goldshire_mailbox_approach',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'goldshire_mailbox_v1.json',
                zone_hash=HASH_ZONE_ELWYNN_FOREST,
                field='walk_out_world',
            ),
            (mb_stand_norm, GOLDSHIRE_ROAD_TO_INN_DOOR[2]),
            'goldshire_mailbox_walk_out',
        )

    def test_menethil_routes_roundtrip_match_town_constants(self):
        # 1. Deepwater Tavern Innkeeper Helbrek (matches INNKEEPER_PROFILES['menethil'])
        inn_doc = json.loads((ROUTES_DIR / 'menethil_inn_helbrek_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(inn_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        inn_prof = INNKEEPER_PROFILES['menethil']
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_inn_helbrek_v1.json', zone_hash=HASH_ZONE_WETLANDS
            ),
            MENETHIL_PLAZA_TO_INN_DOOR + MENETHIL_INN_DOOR_TO_HELBREK,
            'MENETHIL_PLAZA_TO_INN_HELBREK',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_inn_helbrek_v1.json',
                zone_hash=HASH_ZONE_WETLANDS,
                field='outdoor_approach_world',
            ),
            inn_prof.outdoor_approach,
            'INNKEEPER_PROFILES[menethil].outdoor_approach',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_inn_helbrek_v1.json',
                zone_hash=HASH_ZONE_WETLANDS,
                field='indoor_approach_world',
            ),
            inn_prof.indoor_approach,
            'INNKEEPER_PROFILES[menethil].indoor_approach',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_inn_helbrek_v1.json',
                zone_hash=HASH_ZONE_WETLANDS,
                field='walk_out_world',
            ),
            inn_prof.walk_out,
            'INNKEEPER_PROFILES[menethil].walk_out',
        )
        self.assertEqual(inn_prof.outdoor_approach, MENETHIL_PLAZA_TO_INN_DOOR)
        self.assertEqual(inn_prof.indoor_approach, MENETHIL_INN_DOOR_TO_HELBREK)
        self.assertEqual(inn_prof.walk_out, MENETHIL_INN_HELBREK_TO_PLAZA)

        # 2. Flight Master Shellei Brondir (matches FLIGHT_MASTER_PROFILES['menethil'])
        fm_prof = FLIGHT_MASTER_PROFILES['menethil']
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_flight_master_shellei_v1.json', zone_hash=HASH_ZONE_WETLANDS
            ),
            fm_prof.approach_route,
            'FLIGHT_MASTER_PROFILES[menethil].approach_route',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_flight_master_shellei_v1.json',
                zone_hash=HASH_ZONE_WETLANDS,
                field='walk_out_world',
            ),
            fm_prof.walk_out,
            'FLIGHT_MASTER_PROFILES[menethil].walk_out',
        )
        self.assertEqual(fm_prof.approach_route, MENETHIL_PLAZA_TO_FLIGHT_MASTER)
        self.assertEqual(fm_prof.walk_out, MENETHIL_FLIGHT_MASTER_TO_PLAZA)

        # 3. Flight Master -> Wetlands Greenbelt dry-land transit
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_fm_to_greenbelt_v1.json', zone_hash=HASH_ZONE_WETLANDS
            ),
            MENETHIL_FLIGHT_MASTER_TO_GREENBELT,
            'MENETHIL_FLIGHT_MASTER_TO_GREENBELT',
        )
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'menethil_fm_to_greenbelt_v1.json',
                zone_hash=HASH_ZONE_WETLANDS,
                field='plaza_to_greenbelt_world',
            ),
            MENETHIL_PLAZA_TO_WETLANDS_GREENBELT,
            'MENETHIL_PLAZA_TO_WETLANDS_GREENBELT',
        )

    def test_local_route_to_library_data_payload_compat(self):
        for fname, lib_map, _lib_name, _zh, exp_n, _aux in EXPECTED_EK_TOWN_ROUTES:
            doc = json.loads((ROUTES_DIR / fname).read_text(encoding='utf-8'))
            payload = local_route_to_library_data(
                doc,
                source=doc['route_library']['source'],
                loop=doc['route_library']['loop'],
            )
            self.assertEqual(payload['schema'], ROUTE_SCHEMA_V1)
            self.assertEqual(payload['source'], lib_map)
            self.assertIs(payload['loop'], False)
            self.assertEqual(len(payload['waypoints']), exp_n)
            self.assertEqual([w['xyz'] for w in payload['waypoints']], doc['waypoints_world'])
            self.assertEqual(payload['edges'], [[i, i + 1] for i in range(exp_n - 1)])

    def test_town_registry_assets_cover_all_seven_ek_routes_with_fallback_compat(self):
        from wowclient.town import (
            GOLDSHIRE_TOWN_ROUTE_ASSETS,
            MENETHIL_TOWN_ROUTE_ASSETS,
            TOWN_ROUTE_ASSETS,
            GOLDSHIRE_ROAD_TO_MAILBOX,
            GOLDSHIRE_MAILBOX_TO_ROAD,
            MENETHIL_FLIGHT_MASTER_TO_GREENBELT as TOWN_MH_FM_TO_GB,
        )

        registered = set(GOLDSHIRE_TOWN_ROUTE_ASSETS.values()) | set(MENETHIL_TOWN_ROUTE_ASSETS.values())
        expected = {row[0] for row in EXPECTED_EK_TOWN_ROUTES}
        self.assertEqual(registered, expected)
        self.assertIs(TOWN_ROUTE_ASSETS['goldshire'], GOLDSHIRE_TOWN_ROUTE_ASSETS)
        self.assertIs(TOWN_ROUTE_ASSETS['menethil'], MENETHIL_TOWN_ROUTE_ASSETS)
        self.assertEqual(len(GOLDSHIRE_ROAD_TO_MAILBOX), 4)
        self.assertEqual(len(GOLDSHIRE_MAILBOX_TO_ROAD), 2)
        self.assertEqual(TOWN_MH_FM_TO_GB, MENETHIL_FLIGHT_MASTER_TO_GREENBELT)


if __name__ == '__main__':
    unittest.main()
