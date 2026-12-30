import json
import math
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_STORMWIND,
    HASH_ZONE_TANARIS,
)
from wowclient.nav3d import Detour3DNavigator, validate_execution_path
from wowclient.route_library import (
    ROUTE_SCHEMA_V1,
    library_data_to_waypoints_world,
    local_route_to_library_data,
)
from wowclient.town import (
    FLIGHT_MASTER_PROFILES,
    MAILBOX_PROFILES,
    load_town_library_route_norm,
    load_town_library_route_world,
)
from wowclient.town_registry import VENDOR_PROFILES

ROUTES_DIR = SCRIPTS_DIR / 'wowclient' / 'routes'

EXPECTED_REMAINING_TOWN_ROUTES = (
    # Gadgetzan (Tanaris, map_id=1, zone_hash=40151) - Lv42 Tanaris town service warmup
    (
        'gadgetzan_flight_master_bera_v1.json',
        1,
        'tanaris',
        '加基森_鸟点Bera_3D',
        HASH_ZONE_TANARIS,
        13,
        15.0,
        ('krinkle_to_fm_world', 'walk_out_world'),
    ),
    (
        'gadgetzan_vendor_krinkle_v1.json',
        1,
        'tanaris',
        '加基森_商贩Krinkle修装_3D',
        HASH_ZONE_TANARIS,
        7,
        15.0,
        ('from_south_gate_world', 'walk_out_world'),
    ),
    (
        'gadgetzan_mailbox_v1.json',
        1,
        'tanaris',
        '加基森_旅店门口邮箱_3D',
        HASH_ZONE_TANARIS,
        15,
        15.0,
        ('krinkle_to_mailbox_world', 'walk_out_world'),
    ),
    (
        'gadgetzan_inn_fizzgrimble_v1.json',
        1,
        'tanaris',
        '加基森_旅店Fizzgrimble进出_3D',
        HASH_ZONE_TANARIS,
        19,
        15.0,
        ('outdoor_approach_world', 'indoor_approach_world', 'walk_out_world'),
    ),
    (
        'gadgetzan_south_gate_corridor_v1.json',
        1,
        'tanaris',
        '加基森_南门进出走廊_3D',
        HASH_ZONE_TANARIS,
        14,
        15.0,
        ('krinkle_to_south_gate_world', 'walk_in_world'),
    ),
    # Darkshire (Duskwood, map_id=0, zone_hash=16437)
    (
        'darkshire_flight_master_felicia_v1.json',
        0,
        'duskwood',
        '夜色镇_鸟点Felicia_3D',
        HASH_ZONE_DUSKWOOD,
        8,
        20.0,
        ('fm_approach_world', 'walk_out_world'),
    ),
    (
        'darkshire_inn_trelayne_v1.json',
        0,
        'duskwood',
        '夜色镇_旅店Trelayne进出_3D',
        HASH_ZONE_DUSKWOOD,
        17,
        20.0,
        ('outdoor_approach_world', 'indoor_approach_world', 'walk_out_world'),
    ),
    (
        'darkshire_mailbox_v1.json',
        0,
        'duskwood',
        '夜色镇_旅店门口邮箱_3D',
        HASH_ZONE_DUSKWOOD,
        12,
        20.0,
        ('road_to_mailbox_world', 'walk_out_world'),
    ),
    # Stormwind (Stormwind City, map_id=0, zone_hash=25509)
    (
        'stormwind_flight_master_dungar_v1.json',
        0,
        'stormwind',
        '暴风城_鸟点Dungar_3D',
        HASH_ZONE_STORMWIND,
        40,
        28.0,
        ('walk_out_world',),
    ),
    (
        'stormwind_mage_quarter_mailbox_v1.json',
        0,
        'stormwind',
        '暴风城_法师区邮箱_3D',
        HASH_ZONE_STORMWIND,
        48,
        20.0,
        ('tower_to_mailbox_world', 'walk_out_world'),
    ),
    (
        'stormwind_inn_allison_v1.json',
        0,
        'stormwind',
        '暴风城_旅店Allison进出_3D',
        HASH_ZONE_STORMWIND,
        19,
        20.0,
        ('outdoor_approach_world', 'indoor_approach_world', 'walk_out_world'),
    ),
)


class TestHr038RemainingTownRoutes(unittest.TestCase):
    def _assert_norm_tuples_equal(self, actual, expected, label, tol=1e-4):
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

    def test_hr038_remaining_town_route_jsons_metadata_and_3d_geometry(self):
        nav = Detour3DNavigator()
        tanaris_excl = json.loads(
            (ROUTES_DIR / 'tanaris_vmap_exclusions.json').read_text(encoding='utf-8')
        )['exclusions']
        seen_names = set()

        for fname, map_id, lib_map, lib_name, zone_hash, exp_n, slope_cap, aux_fields in EXPECTED_REMAINING_TOWN_ROUTES:
            fpath = ROUTES_DIR / fname
            self.assertTrue(fpath.exists(), f'missing HR-038 route JSON: {fpath}')
            doc = json.loads(fpath.read_text(encoding='utf-8'))

            # Metadata & :8817 route-library binding
            self.assertEqual(doc.get('name'), fpath.stem)
            self.assertEqual(doc.get('map_id'), map_id)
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

            # Validate primary + auxiliary 3D segments: 0 duplicate/micro edges, safe slope & 0 exclusions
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
                val = validate_execution_path(seg, map_id, nav.exclusions, 30.0)
                self.assertTrue(val['ok'], f'{fname}.{field} 3D validation failed: {val}')
                self.assertTrue(val['slope_ok'], f'{fname}.{field} slope check failed: {val}')
                self.assertEqual(val['bad_edge_count'], 0)
                self.assertEqual(val['exclusion_hits'], 0, f'{fname}.{field} hit nav3d_exclusions')
                self.assertLessEqual(val['max_slope_deg'], slope_cap)

                if lib_map == 'tanaris':
                    val_tan = validate_execution_path(seg, map_id, tanaris_excl, 30.0)
                    self.assertTrue(val_tan['ok'], f'{fname}.{field} tanaris_vmap failed: {val_tan}')
                    self.assertEqual(val_tan['bad_edge_count'], 0)
                    self.assertEqual(
                        val_tan['exclusion_hits'],
                        0,
                        f'{fname}.{field} clipped Gadgetzan/Tanaris VMAP obstacle',
                    )

                if field == 'waypoints_world':
                    self.assertAlmostEqual(doc.get('max_slope_deg'), val['max_slope_deg'], delta=0.1)
                    self.assertEqual(doc.get('exclusion_hits'), 0)

        # Ensure pre-existing Stormwind routes were NOT overwritten or modified
        sw_tower = json.loads((ROUTES_DIR / 'stormwind_mage_tower_3d_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(sw_tower.get('name'), '暴风城_法师塔螺旋外坡_3D')
        self.assertEqual(len(sw_tower.get('waypoints_world', [])), 29)
        sw_ramp = json.loads((ROUTES_DIR / 'stormwind_to_flight_master_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(sw_ramp.get('name'), '暴风鸟点')
        self.assertEqual(len(sw_ramp.get('waypoints', [])), 38)

    def test_gadgetzan_routes_roundtrip_match_registries_and_tanaris_config(self):
        tan_cfg = json.loads((ROUTES_DIR / 'tanaris_40_50_routes_config.json').read_text(encoding='utf-8'))
        anchors = tan_cfg['gadgetzan_anchors']

        # 1. Flight Master Bera Stonehammer (TaxiNode 39)
        fm_prof = FLIGHT_MASTER_PROFILES['gadgetzan']
        bera_doc = json.loads((ROUTES_DIR / 'gadgetzan_flight_master_bera_v1.json').read_text(encoding='utf-8'))
        bera_wps = load_town_library_route_world('gadgetzan_flight_master_bera_v1.json')
        bera_norm = load_town_library_route_norm('gadgetzan_flight_master_bera_v1.json', zone_hash=HASH_ZONE_TANARIS)
        self._assert_norm_tuples_equal((bera_norm[-1],), (fm_prof.stand_xy,), 'gadgetzan FM stand_xy', tol=1e-4)
        self.assertEqual(bera_doc['npc']['taxi_node_id'], fm_prof.taxi_node_id)
        self.assertEqual(bera_doc['npc']['name'], fm_prof.npc_name)
        self.assertAlmostEqual(
            math.hypot(bera_wps[-1][0] - fm_prof.world_xyz[0], bera_wps[-1][1] - fm_prof.world_xyz[1]),
            1.67,
            delta=0.2,
        )

        # 2. Repair/Junk Vendor Krinkle Goodsteel
        krinkle_prof = VENDOR_PROFILES['krinkle']
        kr_doc = json.loads((ROUTES_DIR / 'gadgetzan_vendor_krinkle_v1.json').read_text(encoding='utf-8'))
        kr_wps = load_town_library_route_world('gadgetzan_vendor_krinkle_v1.json')
        self.assertEqual(kr_doc['npc']['name'], krinkle_prof.npc_name)
        self.assertEqual(kr_wps[0], bera_wps[-1])
        self.assertEqual(kr_wps[-1][:2], tuple(krinkle_prof.world_xyz[:2]))
        self.assertEqual(kr_wps[-1][:2], tuple(anchors['vendor_krinkle_goodsteel']['world_xyz'][:2]))

        # 3. Gadgetzan Mailbox (MAILBOX_PROFILES['gadgetzan'])
        mb_prof = MAILBOX_PROFILES['gadgetzan']
        mb_doc = json.loads((ROUTES_DIR / 'gadgetzan_mailbox_v1.json').read_text(encoding='utf-8'))
        mb_wps = load_town_library_route_world('gadgetzan_mailbox_v1.json')
        mb_out = load_town_library_route_world('gadgetzan_mailbox_v1.json', field='walk_out_world')
        self.assertEqual(tuple(mb_doc['mailbox_world_xy']), mb_prof.world_xy)
        self.assertEqual(tuple(mb_doc['stand_world_xy']), mb_prof.stand_world_xy)
        self.assertEqual(mb_doc['gameobject']['guid'], 17473)
        self.assertEqual(mb_doc['gameobject']['entry'], 144112)
        self.assertEqual(mb_wps[0], bera_wps[-1])
        self.assertEqual(mb_wps[-1][:2], mb_prof.stand_world_xy)
        self.assertEqual(mb_out[0][:2], mb_prof.stand_world_xy)

        # 4. Gadgetzan Innkeeper Fizzgrimble
        inn_doc = json.loads((ROUTES_DIR / 'gadgetzan_inn_fizzgrimble_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(inn_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        inn_wps = load_town_library_route_world('gadgetzan_inn_fizzgrimble_v1.json')
        inn_out_app = load_town_library_route_world('gadgetzan_inn_fizzgrimble_v1.json', field='outdoor_approach_world')
        inn_in_app = load_town_library_route_world('gadgetzan_inn_fizzgrimble_v1.json', field='indoor_approach_world')
        self.assertEqual(inn_out_app + inn_in_app, inn_wps)
        self.assertEqual(inn_out_app[-1][:2], mb_prof.stand_world_xy)
        self.assertEqual(inn_wps[-1][:2], tuple(anchors['innkeeper_fizzgrimble']['world_xyz'][:2]))

        # 5. Gadgetzan South Gate Corridor -> Tanaris Lv40-43 Stage1 entry
        corr_wps = load_town_library_route_world('gadgetzan_south_gate_corridor_v1.json')
        self.assertEqual(corr_wps[0], bera_wps[-1])
        stage1_corr = tan_cfg['stages']['stage1_40_43']['corridor_from_gadgetzan']['waypoints']
        self.assertEqual(corr_wps[-1][:2], tuple(stage1_corr[-1]['world_xyz'][:2]))

        # Z ground-hugging sanity (Gadgetzan flat desert basin: 8.0 <= z <= 12.0, never roof-snapped)
        for fname in (
            'gadgetzan_flight_master_bera_v1.json',
            'gadgetzan_vendor_krinkle_v1.json',
            'gadgetzan_mailbox_v1.json',
            'gadgetzan_inn_fizzgrimble_v1.json',
            'gadgetzan_south_gate_corridor_v1.json',
        ):
            for pt in load_town_library_route_world(fname):
                self.assertGreaterEqual(pt[2], 8.0, f'{fname} Z too low: {pt}')
                self.assertLessEqual(pt[2], 12.0, f'{fname} Z roof-snapped: {pt}')

    def test_darkshire_routes_roundtrip_match_registries(self):
        # 1. Flight Master Felicia Maline (TaxiNode 12)
        fm_prof = FLIGHT_MASTER_PROFILES['darkshire']
        fm_doc = json.loads((ROUTES_DIR / 'darkshire_flight_master_felicia_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(fm_doc['npc']['name'], fm_prof.npc_name)
        self.assertEqual(fm_doc['npc']['taxi_node_id'], fm_prof.taxi_node_id)
        self._assert_norm_tuples_equal(
            load_town_library_route_norm(
                'darkshire_flight_master_felicia_v1.json',
                zone_hash=HASH_ZONE_DUSKWOOD,
                field='fm_approach_world',
            ),
            fm_prof.approach_route,
            'FLIGHT_MASTER_PROFILES[darkshire].approach_route',
            tol=1e-5,
        )
        full_norm = load_town_library_route_norm('darkshire_flight_master_felicia_v1.json', zone_hash=HASH_ZONE_DUSKWOOD)
        self._assert_norm_tuples_equal(full_norm[-2:], fm_prof.approach_route, 'darkshire FM tail', tol=1e-5)

        # 2. Scarlet Raven Tavern Innkeeper Trelayne
        inn_doc = json.loads((ROUTES_DIR / 'darkshire_inn_trelayne_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(inn_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        inn_wps = load_town_library_route_world('darkshire_inn_trelayne_v1.json')
        inn_out = load_town_library_route_world('darkshire_inn_trelayne_v1.json', field='outdoor_approach_world')
        inn_in = load_town_library_route_world('darkshire_inn_trelayne_v1.json', field='indoor_approach_world')
        self.assertEqual(inn_out + inn_in, inn_wps)
        npc_xyz = inn_doc['npc']['world_xyz']
        stand_dist = math.hypot(inn_wps[-1][0] - npc_xyz[0], inn_wps[-1][1] - npc_xyz[1])
        self.assertLessEqual(stand_dist, 5.0, f'Trelayne stand too far ({stand_dist:.2f} yd)')

        # 3. Darkshire Mailbox
        mb_doc = json.loads((ROUTES_DIR / 'darkshire_mailbox_v1.json').read_text(encoding='utf-8'))
        mb_wps = load_town_library_route_world('darkshire_mailbox_v1.json')
        self.assertEqual(mb_doc['gameobject']['guid'], 14131)
        self.assertEqual(mb_doc['gameobject']['entry'], 142089)
        self.assertEqual(mb_wps[-1][:2], tuple(mb_doc['stand_world_xy']))
        mb_dist = math.hypot(
            mb_wps[-1][0] - mb_doc['mailbox_world_xy'][0],
            mb_wps[-1][1] - mb_doc['mailbox_world_xy'][1],
        )
        self.assertLessEqual(mb_dist, 3.0, f'Darkshire mailbox stand too far ({mb_dist:.2f} yd)')

    def test_stormwind_routes_roundtrip_match_registries(self):
        # 1. Flight Master Dungar Longdrink (TaxiNode 2, elevated Gryphon Roost ramp)
        fm_prof = FLIGHT_MASTER_PROFILES['stormwind']
        fm_doc = json.loads((ROUTES_DIR / 'stormwind_flight_master_dungar_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(fm_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        self.assertEqual(fm_doc['npc']['name'], fm_prof.npc_name)
        self.assertEqual(fm_doc['npc']['taxi_node_id'], fm_prof.taxi_node_id)
        fm_wps = load_town_library_route_world('stormwind_flight_master_dungar_v1.json')
        fm_norm = load_town_library_route_norm('stormwind_flight_master_dungar_v1.json', zone_hash=HASH_ZONE_STORMWIND)
        self._assert_norm_tuples_equal((fm_norm[-1],), (fm_prof.stand_xy,), 'stormwind FM stand_xy', tol=1e-4)
        # Anti ground-snap check: elevated Gryphon Roost ramp stays in [94.0, 111.0] (never drops to ground ~78)
        for pt in fm_wps:
            self.assertGreaterEqual(pt[2], 94.0, f'Gryphon Roost Z dropped to ground: {pt}')
            self.assertLessEqual(pt[2], 111.0, f'Gryphon Roost Z roof-snapped: {pt}')
        self.assertAlmostEqual(fm_wps[-1][2], fm_prof.world_xyz[2], delta=0.5)

        # 2. Stormwind Mage Quarter Mailbox (MAILBOX_PROFILES['stormwind_mage_quarter'])
        mb_prof = MAILBOX_PROFILES['stormwind_mage_quarter']
        mb_doc = json.loads((ROUTES_DIR / 'stormwind_mage_quarter_mailbox_v1.json').read_text(encoding='utf-8'))
        mb_wps = load_town_library_route_world('stormwind_mage_quarter_mailbox_v1.json')
        t2mb = load_town_library_route_world('stormwind_mage_quarter_mailbox_v1.json', field='tower_to_mailbox_world')
        self.assertEqual(tuple(mb_doc['mailbox_world_xy']), mb_prof.world_xy)
        self.assertEqual(tuple(mb_doc['stand_world_xy']), mb_prof.stand_world_xy)
        self.assertEqual(mb_doc['gameobject']['guid'], 100506)
        self.assertEqual(mb_doc['gameobject']['entry'], 195610)
        self.assertEqual(mb_wps[-1][:2], mb_prof.stand_world_xy)
        self.assertEqual(t2mb[-1][:2], mb_prof.stand_world_xy)
        # Seamless handoff from Wizard's Sanctum ramp base
        sw_tower = json.loads((ROUTES_DIR / 'stormwind_mage_tower_3d_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(list(t2mb[0]), sw_tower['waypoints_world'][0])

        # 3. Trade District Gilded Rose Innkeeper Allison
        inn_doc = json.loads((ROUTES_DIR / 'stormwind_inn_allison_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(inn_doc.get('indoor_rules'), {'no_simplify': True, 'detour_strafe': False})
        inn_wps = load_town_library_route_world('stormwind_inn_allison_v1.json')
        inn_out = load_town_library_route_world('stormwind_inn_allison_v1.json', field='outdoor_approach_world')
        inn_in = load_town_library_route_world('stormwind_inn_allison_v1.json', field='indoor_approach_world')
        self.assertEqual(inn_out + inn_in, inn_wps)
        npc_xyz = inn_doc['npc']['world_xyz']
        stand_dist = math.hypot(inn_wps[-1][0] - npc_xyz[0], inn_wps[-1][1] - npc_xyz[1])
        self.assertLessEqual(stand_dist, 3.0, f'Innkeeper Allison stand too far ({stand_dist:.2f} yd)')

    def test_local_route_to_library_data_payload_compat_and_zero_roundtrip_err(self):
        for fname, _mid, lib_map, _lib_name, _zh, exp_n, _cap, _aux in EXPECTED_REMAINING_TOWN_ROUTES:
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

            roundtrip = library_data_to_waypoints_world(payload)
            max_err = max(
                abs(float(a[k]) - float(b[k]))
                for a, b in zip(doc['waypoints_world'], roundtrip)
                for k in range(3)
            )
            self.assertEqual(max_err, 0.0, f'{fname} payload roundtrip error != 0.0: {max_err}')


if __name__ == '__main__':
    unittest.main()
