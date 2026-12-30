"""Unit tests for Stage R4-B unified indoor / narrow-ramp routes (`narrow_route.py`)."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.constants import HASH_ZONE_STORMWIND
from wowclient.narrow_route import (
    IndoorRouteSpec,
    PortalEdge,
    ZGate,
    follow_indoor_route,
    get_indoor_route,
    is_portal_edge,
    iter_route_steps,
    list_indoor_routes,
    load_indoor_routes,
    resolve_step_constraints,
    segment_heading_world,
    segment_progress_world,
)
from wowclient.stormwind_mage_route import (
    GRYPHON_TOWER_ROUTE_WORLD,
    INDOOR_POINT,
    RAMP_POINTS,
    ramp_segment,
)


class TestIndoorRoutesRegistry(unittest.TestCase):
    def test_schema_loads_all_three_routes_with_exact_point_counts_and_no_drift(self):
        routes = load_indoor_routes(force_reload=True)
        self.assertEqual(
            list_indoor_routes(),
            ('stormwind_gryphon_tower', 'stormwind_mage_tower', 'theramore_mage_tower'),
        )
        self.assertEqual(set(routes), set(list_indoor_routes()))

        theramore = get_indoor_route('theramore_mage_tower')
        self.assertEqual(theramore.map_id, 1)
        self.assertEqual(theramore.zone_hash, 2294)
        self.assertEqual(len(theramore.waypoints_world), 32)
        self.assertAlmostEqual(theramore.default_arrival_radius_yd, 1.65)
        self.assertFalse(theramore.default_detour_strafe)
        self.assertEqual(theramore.portal_edges, ())
        self.assertEqual(theramore.max_retries_per_step, 2)

        # Verify zero drift from theramore_mage_tower_v1.json
        src_path = (
            Path(__file__).resolve().parent
            / 'wowclient'
            / 'routes'
            / 'theramore_mage_tower_v1.json'
        )
        src_data = json.loads(src_path.read_text(encoding='utf-8'))
        expected_theramore = tuple(tuple(float(v) for v in pt) for pt in src_data['waypoints_world'])
        self.assertEqual(theramore.waypoints_world, expected_theramore)

        sw_mage = get_indoor_route('stormwind_mage_tower')
        self.assertEqual(sw_mage.map_id, 0)
        self.assertEqual(sw_mage.zone_hash, HASH_ZONE_STORMWIND)
        self.assertEqual(len(sw_mage.waypoints_world), 22)
        self.assertAlmostEqual(sw_mage.default_arrival_radius_yd, 1.6)
        self.assertFalse(sw_mage.default_detour_strafe)
        self.assertEqual(sw_mage.max_retries_per_step, 2)
        self.assertEqual(len(sw_mage.portal_edges), 1)
        self.assertEqual(sw_mage.portal_edges[0].from_idx, 20)
        self.assertEqual(sw_mage.portal_edges[0].to_idx, 21)
        self.assertFalse(sw_mage.portal_edges[0].bidirectional)
        # Verify zero drift from stormwind_mage_route.py
        expected_sw_mage = tuple(RAMP_POINTS) + (INDOOR_POINT,)
        self.assertEqual(sw_mage.waypoints_world, expected_sw_mage)

        sw_gryphon = get_indoor_route('stormwind_gryphon_tower')
        self.assertEqual(sw_gryphon.map_id, 0)
        self.assertEqual(sw_gryphon.zone_hash, HASH_ZONE_STORMWIND)
        self.assertEqual(len(sw_gryphon.waypoints_world), 12)
        self.assertAlmostEqual(sw_gryphon.default_arrival_radius_yd, 1.8)
        self.assertFalse(sw_gryphon.default_detour_strafe)
        self.assertEqual(sw_gryphon.portal_edges, ())
        self.assertEqual(sw_gryphon.max_retries_per_step, 2)
        expected_gryphon = tuple((float(x), float(y), None) for x, y in GRYPHON_TOWER_ROUTE_WORLD)
        self.assertEqual(sw_gryphon.waypoints_world, expected_gryphon)

    def test_get_indoor_route_case_insensitive_and_unknown_raises(self):
        spec = get_indoor_route('  Stormwind_Mage_Tower ')
        self.assertEqual(spec.key, 'stormwind_mage_tower')
        with self.assertRaises(KeyError):
            get_indoor_route('nonexistent_tower')


class TestStepConstraintsAndGeometry(unittest.TestCase):
    def test_theramore_z_gates_spiral_vs_lower_ramp(self):
        theramore = get_indoor_route('theramore_mage_tower')

        # Spiral staircase (Z > 31.8): detour_strafe=False, radius=1.65
        radius_hi, strafe_hi = resolve_step_constraints(theramore, (-3764.271, -4438.899, 35.2))
        self.assertAlmostEqual(radius_hi, 1.65)
        self.assertFalse(strafe_hi)

        # Lower ground/entry ramp (Z <= 31.8): detour_strafe=True, radius=2.2
        radius_lo, strafe_lo = resolve_step_constraints(theramore, (-3720.828, -4413.451, 24.8))
        self.assertAlmostEqual(radius_lo, 2.2)
        self.assertTrue(strafe_lo)

        # Boundary Z == 31.8 matches z_max=31.8 gate
        radius_eq, strafe_eq = resolve_step_constraints(theramore, (-3753.0, -4432.0, 31.8))
        self.assertAlmostEqual(radius_eq, 2.2)
        self.assertTrue(strafe_eq)

        # Missing Z falls back to route defaults
        radius_none, strafe_none = resolve_step_constraints(theramore, (-3720.0, -4413.0, None))
        self.assertAlmostEqual(radius_none, 1.65)
        self.assertFalse(strafe_none)

    def test_gryphon_tower_null_z_uses_defaults(self):
        gryphon = get_indoor_route('stormwind_gryphon_tower')
        radius, strafe = resolve_step_constraints(gryphon, gryphon.waypoints_world[0])
        self.assertAlmostEqual(radius, 1.8)
        self.assertFalse(strafe)

    def test_segment_heading_and_progress_match_stormwind_ramp(self):
        sw_mage = get_indoor_route('stormwind_mage_tower')
        _, _, expected_heading = ramp_segment(1, 2)
        heading = segment_heading_world(sw_mage.waypoints_world[0], sw_mage.waypoints_world[1])
        self.assertAlmostEqual(heading, expected_heading, places=6)

        mid_x = (sw_mage.waypoints_world[0][0] + sw_mage.waypoints_world[1][0]) / 2.0
        mid_y = (sw_mage.waypoints_world[0][1] + sw_mage.waypoints_world[1][1]) / 2.0
        along, cross, length = segment_progress_world(
            (mid_x, mid_y),
            sw_mage.waypoints_world[0],
            sw_mage.waypoints_world[1],
        )
        self.assertAlmostEqual(along, length / 2.0, places=5)
        self.assertAlmostEqual(cross, 0.0, places=5)


class TestRouteIterationAndExecutor(unittest.TestCase):
    def test_stormwind_portal_edge_blocks_without_portal_fn_and_succeeds_with_portal_fn(self):
        sw_mage = get_indoor_route('stormwind_mage_tower')
        edge = is_portal_edge(sw_mage, 20, 21)
        self.assertIsNotNone(edge)
        self.assertEqual(edge.from_idx, 20)
        self.assertEqual(edge.to_idx, 21)
        self.assertIsNone(is_portal_edge(sw_mage, 19, 20))

        walked_steps = []

        def fake_step(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd, detour_strafe):
            walked_steps.append((from_idx, to_idx, arrival_radius_yd, detour_strafe))
            return {'ok': True}

        # Without portal_fn: walks 0->20 (20 exterior steps), then STOPS at 20->21
        res_blocked = follow_indoor_route(sw_mage, fake_step)
        self.assertFalse(res_blocked['ok'])
        self.assertEqual(res_blocked['reason'], 'portal_transition_required')
        self.assertEqual(res_blocked['completed_steps'], 20)
        self.assertEqual(res_blocked['total_steps'], 21)
        self.assertEqual(res_blocked['last_idx'], 20)
        self.assertEqual(res_blocked['failed_step'], (20, 21))
        # Crucially, step_fn was NEVER called for (20, 21)
        self.assertEqual(len(walked_steps), 20)
        self.assertNotIn((20, 21), [(a, b) for a, b, _, _ in walked_steps])

        # With portal_fn returning ok=True: completes all 21 steps including portal
        walked_steps.clear()
        portal_calls = []

        def fake_portal(portal_edge, direction):
            portal_calls.append((portal_edge.from_idx, portal_edge.to_idx, direction))
            return {'ok': True}

        res_ok = follow_indoor_route(sw_mage, fake_step, portal_fn=fake_portal)
        self.assertTrue(res_ok['ok'])
        self.assertEqual(res_ok['reason'], 'ok')
        self.assertEqual(res_ok['completed_steps'], 21)
        self.assertEqual(res_ok['total_steps'], 21)
        self.assertEqual(res_ok['last_idx'], 21)
        self.assertIsNone(res_ok['failed_step'])
        self.assertEqual(len(walked_steps), 20)
        self.assertEqual(portal_calls, [(20, 21, 'forward')])

    def test_stormwind_one_way_portal_blocked_in_reverse_even_with_portal_fn(self):
        sw_mage = get_indoor_route('stormwind_mage_tower')
        called = []

        def fake_step(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd, detour_strafe):
            called.append(('step', from_idx, to_idx))
            return True

        def fake_portal(edge, direction):
            called.append(('portal', edge.from_idx, edge.to_idx, direction))
            return True

        res = follow_indoor_route(sw_mage, fake_step, direction='reverse', portal_fn=fake_portal)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'portal_one_way_blocked')
        self.assertEqual(res['failed_step'], (21, 20))
        self.assertEqual(res['completed_steps'], 0)
        self.assertEqual(called, [])

    def test_theramore_reverse_traversal_31_to_0(self):
        theramore = get_indoor_route('theramore_mage_tower')
        steps = list(iter_route_steps(theramore, direction='reverse'))
        self.assertEqual(len(steps), 31)
        self.assertEqual(steps[0][:2], (31, 30))
        self.assertEqual(steps[-1][:2], (1, 0))
        self.assertTrue(all(not is_portal for _, _, _, _, is_portal in steps))

        seen_constraints = {}

        def fake_step(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd, detour_strafe):
            seen_constraints[(from_idx, to_idx)] = (arrival_radius_yd, detour_strafe)
            return {'ok': True}

        res = follow_indoor_route(theramore, fake_step, direction='reverse')
        self.assertTrue(res['ok'])
        self.assertEqual(res['route_key'], 'theramore_mage_tower')
        self.assertEqual(res['direction'], 'reverse')
        self.assertEqual(res['completed_steps'], 31)
        self.assertEqual(res['total_steps'], 31)
        self.assertEqual(res['last_idx'], 0)
        self.assertIsNone(res['failed_step'])
        # Top spiral step (31 -> 30, Z=56.256): no strafe, 1.65 yd
        self.assertEqual(seen_constraints[(31, 30)], (1.65, False))
        # Bottom entry step (1 -> 0, Z=17.347 <= 31.8): strafe enabled, 2.2 yd
        self.assertEqual(seen_constraints[(1, 0)], (2.2, True))

    def test_max_retries_per_step_stops_immediately_and_reports_failed_step(self):
        theramore = get_indoor_route('theramore_mage_tower')
        calls = []

        def flaky_step(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd, detour_strafe):
            calls.append((from_idx, to_idx))
            if (from_idx, to_idx) == (2, 3):
                return {'ok': False, 'reason': 'stuck'}
            return {'ok': True}

        res = follow_indoor_route(theramore, flaky_step, max_retries_per_step=2)
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'step_failed')
        self.assertEqual(res['failed_step'], (2, 3))
        self.assertEqual(res['attempts'], 2)
        self.assertEqual(res['completed_steps'], 2)
        self.assertEqual(res['last_idx'], 2)
        self.assertEqual(res['attempts_by_step'][(0, 1)], 1)
        self.assertEqual(res['attempts_by_step'][(1, 2)], 1)
        self.assertEqual(res['attempts_by_step'][(2, 3)], 2)
        # Never continued past failed step (2, 3)
        self.assertEqual(calls, [(0, 1), (1, 2), (2, 3), (2, 3)])

    def test_step_succeeds_on_second_retry(self):
        gryphon = get_indoor_route('stormwind_gryphon_tower')
        attempt_counts = {}

        def retry_once(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd, detour_strafe):
            key = (from_idx, to_idx)
            attempt_counts[key] = attempt_counts.get(key, 0) + 1
            if key == (3, 4) and attempt_counts[key] == 1:
                return False
            return True

        res = follow_indoor_route(gryphon, retry_once, start_idx=2, end_idx=5, max_retries_per_step=2)
        self.assertTrue(res['ok'])
        self.assertEqual(res['completed_steps'], 3)
        self.assertEqual(res['total_steps'], 3)
        self.assertEqual(res['last_idx'], 5)
        self.assertEqual(res['attempts_by_step'], {(2, 3): 1, (3, 4): 2, (4, 5): 1})

    def test_iter_route_steps_validation_errors(self):
        gryphon = get_indoor_route('stormwind_gryphon_tower')
        with self.assertRaises(ValueError):
            list(iter_route_steps(gryphon, direction='sideways'))
        with self.assertRaises(ValueError):
            list(iter_route_steps(gryphon, direction='forward', start_idx=-1))
        with self.assertRaises(ValueError):
            list(iter_route_steps(gryphon, direction='forward', end_idx=12))
        with self.assertRaises(ValueError):
            list(iter_route_steps(gryphon, direction='forward', start_idx=5, end_idx=3))
        with self.assertRaises(ValueError):
            list(iter_route_steps(gryphon, direction='reverse', start_idx=3, end_idx=5))

    def test_bidirectional_portal_edge_allows_reverse_with_portal_fn(self):
        spec = IndoorRouteSpec(
            key='test_bi_portal',
            display_name='Test Bi Portal',
            map_id=0,
            zone_hash=1519,
            waypoints_world=((0.0, 0.0, 10.0), (5.0, 0.0, 10.0), (50.0, 0.0, 100.0)),
            default_arrival_radius_yd=1.5,
            default_detour_strafe=False,
            z_gates=(ZGate(z_min=None, z_max=20.0, detour_strafe=True, arrival_radius_yd=2.0),),
            portal_edges=(PortalEdge(from_idx=1, to_idx=2, bidirectional=True, note='two-way'),),
            max_retries_per_step=2,
        )
        portal_seen = []

        def ok_step(from_idx, to_idx, start_xyz, end_xyz, *, arrival_radius_yd, detour_strafe):
            return {'ok': True}

        def ok_portal(edge, direction):
            portal_seen.append((edge.from_idx, edge.to_idx, direction))
            return {'ok': True}

        res = follow_indoor_route(spec, ok_step, direction='reverse', portal_fn=ok_portal)
        self.assertTrue(res['ok'])
        self.assertEqual(res['completed_steps'], 2)
        self.assertEqual(res['last_idx'], 0)
        self.assertEqual(portal_seen, [(1, 2, 'reverse')])

    def test_theramore_tower_entry_plan_and_tuned_step_params(self):
        from wowclient.cli import _plan_theramore_tower_entry, _theramore_tower_step_params

        theramore = get_indoor_route('theramore_mage_tower')

        # Explicit --tower-start-idx > 0 ALWAYS skips outdoor walk_to_tower (even on far west side of tower).
        plan_asf = _plan_theramore_tower_entry((-3760.01, -4437.87), theramore, tower_start_idx=3)
        self.assertTrue(plan_asf['skip_outdoor_walk'])
        self.assertEqual(plan_asf['tower_start_idx'], 3)
        self.assertTrue(plan_asf['start_detour_strafe'])  # ground floor z=30.57 <= 31.8

        plan_west = _plan_theramore_tower_entry((-3767.46, -4445.41), theramore, tower_start_idx=26)
        self.assertTrue(plan_west['skip_outdoor_walk'])
        self.assertEqual(plan_west['tower_start_idx'], 26)
        self.assertFalse(plan_west['start_detour_strafe'])  # top floor z=56.25 > 31.8

        # Clamps excessive start index safely.
        plan_clamp = _plan_theramore_tower_entry((-3750.0, -4440.0), theramore, tower_start_idx=99)
        self.assertEqual(plan_clamp['tower_start_idx'], 31)
        self.assertTrue(plan_clamp['skip_outdoor_walk'])

        # With tower_start_idx=0: far away at Flight Master -> walks outdoor approach;
        # anywhere inside the tower (even wp[26], 69 yd from wp[0]) -> skips outdoor approach.
        plan_fm = _plan_theramore_tower_entry((-3828.0, -4517.0), theramore, tower_start_idx=0)
        self.assertFalse(plan_fm['skip_outdoor_walk'])
        plan_inside_west = _plan_theramore_tower_entry((-3767.46, -4445.41), theramore, tower_start_idx=0)
        self.assertTrue(plan_inside_west['skip_outdoor_walk'])

        # Narrow spiral stair edges get tighter max_step_s=0.28 and detour_strafe=False.
        p_spiral = _theramore_tower_step_params(
            theramore.waypoints_world[6],
            theramore.waypoints_world[7],
            arrival_radius_yd=1.65,
            detour_strafe=False,
        )
        self.assertAlmostEqual(p_spiral['max_step_s'], 0.28)
        self.assertFalse(p_spiral['detour_strafe'])

        # Top-floor ring edges (e.g. reverse 26->25) enforce detour_strafe=False and >=1.9 yd radius.
        p_top = _theramore_tower_step_params(
            theramore.waypoints_world[26],
            theramore.waypoints_world[25],
            arrival_radius_yd=1.65,
            detour_strafe=True,
        )
        self.assertGreaterEqual(p_top['arrival_radius_yd'], 1.9)
        self.assertFalse(p_top['detour_strafe'])
        self.assertAlmostEqual(p_top['max_step_s'], 0.36)


if __name__ == '__main__':
    unittest.main()
