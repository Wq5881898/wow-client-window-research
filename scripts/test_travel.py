"""Unit tests for Stage R4-C `wowclient.travel` package (`flight_graph.py` & `overland.py`)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.town import FLIGHT_MASTER_PROFILES
from wowclient.travel import (
    VALID_TRANSIT_MODES,
    FlightLeg,
    TransitPlan,
    TransitSegment,
    build_transit_segment,
    execute_flight_plan,
    flight_node_for_zone,
    list_continent_flight_nodes,
    plan_flight,
    resolve_flight_node,
    run_overland_transit,
    same_continent,
    select_transit_mode,
)
from wowclient.zone_registry import load_zone_registry


class TestFlightGraphPlanning(unittest.TestCase):
    def test_same_continent_direct_flight_eastern_kingdoms_and_kalimdor(self):
        self.assertTrue(same_continent('chillwind_camp', 'ironforge'))
        ek_plan = plan_flight('chillwind_camp', 'ironforge')
        self.assertTrue(ek_plan['ok'])
        self.assertFalse(ek_plan['requires_boat'])
        self.assertEqual(ek_plan['reason'], 'direct_flight_planned')
        self.assertEqual(len(ek_plan['legs']), 1)
        ek_leg = ek_plan['legs'][0]
        self.assertIsInstance(ek_leg, FlightLeg)
        self.assertEqual(ek_leg.from_key, 'chillwind_camp')
        self.assertEqual(ek_leg.to_key, 'ironforge')
        self.assertEqual(ek_leg.from_node_id, FLIGHT_MASTER_PROFILES['chillwind_camp'].taxi_node_id)
        self.assertEqual(ek_leg.to_node_id, FLIGHT_MASTER_PROFILES['ironforge'].taxi_node_id)
        self.assertEqual(ek_leg.map_id, 0)
        self.assertEqual(ek_leg.node_name, FLIGHT_MASTER_PROFILES['ironforge'].node_name)

        self.assertTrue(same_continent('theramore', 'gadgetzan'))
        kal_plan = plan_flight('theramore', 'gadgetzan')
        self.assertTrue(kal_plan['ok'])
        self.assertFalse(kal_plan['requires_boat'])
        self.assertEqual(kal_plan['reason'], 'direct_flight_planned')
        self.assertEqual(len(kal_plan['legs']), 1)
        kal_leg = kal_plan['legs'][0]
        self.assertEqual(kal_leg.from_key, 'theramore')
        self.assertEqual(kal_leg.to_key, 'gadgetzan')
        self.assertEqual(kal_leg.from_node_id, FLIGHT_MASTER_PROFILES['theramore'].taxi_node_id)
        self.assertEqual(kal_leg.to_node_id, FLIGHT_MASTER_PROFILES['gadgetzan'].taxi_node_id)
        self.assertEqual(kal_leg.map_id, 1)
        self.assertEqual(kal_leg.node_name, FLIGHT_MASTER_PROFILES['gadgetzan'].node_name)

    def test_same_node_already_at_destination(self):
        plan = plan_flight('ironforge', 'ironforge')
        self.assertEqual(
            plan,
            {
                'ok': True,
                'legs': (),
                'requires_boat': False,
                'reason': 'already_at_destination',
            },
        )

    def test_cross_continent_requires_boat(self):
        self.assertFalse(same_continent('ironforge', 'everlook'))
        plan = plan_flight('ironforge', 'everlook')
        self.assertFalse(plan['ok'])
        self.assertEqual(plan['legs'], ())
        self.assertTrue(plan['requires_boat'])
        self.assertEqual(plan['reason'], 'cross_continent_requires_transport')
        self.assertEqual(plan['from_map_id'], 0)
        self.assertEqual(plan['to_map_id'], 1)

        rev = plan_flight('gadgetzan', 'chillwind_camp')
        self.assertFalse(rev['ok'])
        self.assertTrue(rev['requires_boat'])
        self.assertEqual(rev['from_map_id'], 1)
        self.assertEqual(rev['to_map_id'], 0)

    def test_zone_registry_integration_without_coordinate_duplication(self):
        reg = load_zone_registry(force_reload=True)
        for zkey, zspec in reg.items():
            fm = flight_node_for_zone(zkey)
            self.assertIsNotNone(fm, zkey)
            self.assertEqual(fm.key, zspec.flight_master_key)
            self.assertEqual(fm.map_id, zspec.map_id)
            self.assertEqual(flight_node_for_zone(zspec.zone_hash), fm)
            self.assertEqual(resolve_flight_node(zkey), fm)

        self.assertEqual(resolve_flight_node('elwynn-forest').key, 'stormwind')
        ek_nodes = list_continent_flight_nodes(0)
        kal_nodes = list_continent_flight_nodes(1)
        self.assertTrue(all(n.map_id == 0 for n in ek_nodes))
        self.assertTrue(all(n.map_id == 1 for n in kal_nodes))
        self.assertIn(FLIGHT_MASTER_PROFILES['ironforge'], ek_nodes)
        self.assertIn(FLIGHT_MASTER_PROFILES['everlook'], kal_nodes)

    def test_unlocked_keys_gate_and_empty_unlocked_set(self):
        blocked = plan_flight(
            'chillwind_camp',
            'ironforge',
            unlocked_keys={'chillwind_camp'},
        )
        self.assertEqual(
            blocked,
            {
                'ok': False,
                'legs': (),
                'requires_boat': False,
                'reason': 'destination_flight_not_unlocked',
                'unlock_required': 'ironforge',
            },
        )

        empty_blocked = plan_flight('theramore', 'gadgetzan', unlocked_keys=set())
        self.assertFalse(empty_blocked['ok'])
        self.assertEqual(empty_blocked['reason'], 'destination_flight_not_unlocked')
        self.assertEqual(empty_blocked['unlock_required'], 'gadgetzan')

        allowed = plan_flight(
            'theramore',
            'gadgetzan',
            unlocked_keys=['theramore', 'tanaris'],  # alias normalized to gadgetzan
        )
        self.assertTrue(allowed['ok'])
        self.assertEqual(allowed['reason'], 'direct_flight_planned')


class TestExecuteFlightPlan(unittest.TestCase):
    def test_unlock_required_executes_unlock_fn_and_optional_approach(self):
        plan = plan_flight('chillwind_camp', 'ironforge', unlocked_keys={'chillwind_camp'})
        events = []

        def approach_fn(node_key, *, max_npc_dist_yd):
            events.append(('approach', node_key, max_npc_dist_yd))
            return {'ok': True, 'distance_yd': 2.2}

        def unlock_fn(node_key):
            events.append(('unlock', node_key))
            return {'ok': True}

        res = execute_flight_plan(
            plan,
            unlock_fn=unlock_fn,
            approach_fn=approach_fn,
            max_npc_dist_yd=3.0,
        )
        self.assertTrue(res['ok'])
        self.assertTrue(res['unlocked'])
        self.assertEqual(res['reason'], 'flight_node_unlocked')
        self.assertEqual(
            events,
            [('approach', 'ironforge', 3.0), ('unlock', 'ironforge')],
        )

    def test_unlock_required_without_unlock_fn_or_failed_unlock(self):
        plan = plan_flight('theramore', 'everlook', unlocked_keys={'theramore'})
        missing = execute_flight_plan(plan)
        self.assertFalse(missing['ok'])
        self.assertEqual(missing['reason'], 'unlock_fn_required')
        self.assertFalse(missing['unlocked'])

        failed = execute_flight_plan(plan, unlock_fn=lambda key: {'ok': False})
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['reason'], 'unlock_failed')
        self.assertFalse(failed['unlocked'])

    def test_approach_gate_runs_before_flying_and_enforces_3yd_hr017(self):
        plan = plan_flight('chillwind_camp', 'ironforge')
        events = []

        def approach_ok(node_key, *, max_npc_dist_yd):
            events.append(('approach', node_key, max_npc_dist_yd))
            return {'ok': True, 'distance_yd': 2.8}

        def fly_ok(leg):
            events.append(('fly', leg.from_key, leg.to_key, leg.to_node_id))
            return {'ok': True}

        res = execute_flight_plan(plan, approach_fn=approach_ok, fly_fn=fly_ok)
        self.assertTrue(res['ok'])
        self.assertEqual(res['completed_legs'], 1)
        self.assertEqual(res['total_legs'], 1)
        self.assertIsNone(res['failed_leg'])
        self.assertEqual(
            events,
            [
                ('approach', 'chillwind_camp', 3.0),
                ('fly', 'chillwind_camp', 'ironforge', 6),
            ],
        )

    def test_approach_gate_blocks_fly_when_failed_or_too_far(self):
        plan = plan_flight('theramore', 'gadgetzan')
        fly_calls = []

        res_fail = execute_flight_plan(
            plan,
            approach_fn=lambda key, *, max_npc_dist_yd: {'ok': False},
            fly_fn=lambda leg: fly_calls.append(leg) or True,
        )
        self.assertFalse(res_fail['ok'])
        self.assertEqual(res_fail['reason'], 'approach_failed')
        self.assertEqual(res_fail['completed_legs'], 0)
        self.assertEqual(res_fail['failed_leg'], plan['legs'][0])
        self.assertEqual(fly_calls, [])

        res_far = execute_flight_plan(
            plan,
            approach_fn=lambda key, *, max_npc_dist_yd: {'ok': True, 'distance_yd': 3.6},
            fly_fn=lambda leg: fly_calls.append(leg) or True,
            max_npc_dist_yd=3.0,
        )
        self.assertFalse(res_far['ok'])
        self.assertEqual(res_far['reason'], 'npc_too_far')
        self.assertEqual(fly_calls, [])

    def test_fly_failure_and_cross_continent_and_noop_plans(self):
        cross_plan = plan_flight('ironforge', 'everlook')
        cross_res = execute_flight_plan(cross_plan, fly_fn=lambda leg: True)
        self.assertFalse(cross_res['ok'])
        self.assertTrue(cross_res['requires_boat'])
        self.assertEqual(cross_res['reason'], 'cross_continent_requires_transport')

        same_plan = plan_flight('ironforge', 'ironforge')
        called = []
        same_res = execute_flight_plan(
            same_plan,
            approach_fn=lambda *a, **kw: called.append('approach') or True,
            fly_fn=lambda leg: called.append('fly') or True,
        )
        self.assertTrue(same_res['ok'])
        self.assertEqual(same_res['reason'], 'already_at_destination')
        self.assertEqual(called, [])

        direct = plan_flight('chillwind_camp', 'ironforge')
        fly_fail = execute_flight_plan(direct, fly_fn=lambda leg: {'ok': False})
        self.assertFalse(fly_fail['ok'])
        self.assertEqual(fly_fail['reason'], 'fly_failed')
        self.assertEqual(fly_fail['completed_legs'], 0)
        self.assertEqual(fly_fail['failed_leg'], direct['legs'][0])

        no_fly_fn = execute_flight_plan(direct)
        self.assertFalse(no_fly_fn['ok'])
        self.assertEqual(no_fly_fn['reason'], 'fly_fn_required')


class TestOverlandTransit(unittest.TestCase):
    def test_select_transit_mode_precedence(self):
        self.assertEqual(
            select_transit_mode(has_manual_3d_route=True, indoor_route_key='theramore_mage_tower'),
            'indoor_route',
        )
        self.assertEqual(
            select_transit_mode(has_manual_3d_route=False, indoor_route_key='stormwind_mage_tower'),
            'indoor_route',
        )
        self.assertEqual(
            select_transit_mode(has_manual_3d_route=True, indoor_route_key=None),
            'manual_3d_route',
        )
        self.assertEqual(
            select_transit_mode(has_manual_3d_route=True, indoor_route_key='  '),
            'manual_3d_route',
        )
        self.assertEqual(
            select_transit_mode(has_manual_3d_route=False, indoor_route_key=None),
            'detour_3d',
        )
        self.assertEqual(select_transit_mode(), 'detour_3d')
        self.assertEqual(VALID_TRANSIT_MODES, ('manual_3d_route', 'detour_3d', 'indoor_route'))

    def test_segment_validation_and_builder(self):
        with self.assertRaises(ValueError):
            TransitSegment(label='bad', mode='teleport', waypoints_world=((0.0, 0.0, 0.0),))
        with self.assertRaises(ValueError):
            TransitSegment(
                label='bad_slope',
                mode='detour_3d',
                waypoints_world=((0.0, 0.0, 0.0),),
                max_slope_deg=0.0,
            )

        seg_indoor = build_transit_segment(
            'tower_climb',
            ((-3720.0, -4413.0, 24.8),),
            route_ref='ignored_manual_ref',
            indoor_route_key='theramore_mage_tower',
        )
        self.assertEqual(seg_indoor.mode, 'indoor_route')
        self.assertEqual(seg_indoor.route_ref, 'theramore_mage_tower')

        seg_manual = build_transit_segment(
            'theramore_highway',
            ((-3828.0, -4517.0, 10.7),),
            route_ref='theramore_to_dustwallow_v4_highway',
        )
        self.assertEqual(seg_manual.mode, 'manual_3d_route')
        self.assertEqual(seg_manual.route_ref, 'theramore_to_dustwallow_v4_highway')

        seg_detour = build_transit_segment(
            'open_field',
            ((931.0, -1430.0, 64.6),),
        )
        self.assertEqual(seg_detour.mode, 'detour_3d')
        self.assertIsNone(seg_detour.route_ref)

    def test_run_overland_transit_enforces_combat_guard_before_every_segment(self):
        plan = TransitPlan(
            from_label='theramore_dock',
            to_label='quagmire_camp',
            map_id=1,
            segments=(
                TransitSegment(
                    label='mage_tower_exit',
                    mode='indoor_route',
                    waypoints_world=((-3764.0, -4438.0, 35.2), (-3720.0, -4413.0, 24.8)),
                    route_ref='theramore_mage_tower',
                ),
                TransitSegment(
                    label='theramore_highway',
                    mode='manual_3d_route',
                    waypoints_world=((-3700.0, -4400.0, 11.0), (-3500.0, -4100.0, 15.0)),
                    route_ref='theramore_to_dustwallow_v4_highway',
                ),
                TransitSegment(
                    label='quagmire_approach',
                    mode='detour_3d',
                    waypoints_world=((-3500.0, -4100.0, 15.0), (-3300.0, -3900.0, 18.0)),
                ),
            ),
            gold_reference=True,
        )
        events = []

        def guard(seg):
            events.append(('guard', seg.label))
            return {'ok': True}

        def indoor(seg):
            events.append(('indoor', seg.label, seg.route_ref))
            return {'ok': True}

        def walk(seg):
            events.append(('walk', seg.label, seg.mode))
            return {'ok': True}

        res = run_overland_transit(plan, walk_fn=walk, combat_guard_fn=guard, indoor_fn=indoor)
        self.assertTrue(res['ok'])
        self.assertEqual(res['completed_segments'], 3)
        self.assertEqual(res['total_segments'], 3)
        self.assertIsNone(res['failed_segment'])
        self.assertEqual(res['reason'], 'ok')
        self.assertEqual(res['modes_used'], ('indoor_route', 'manual_3d_route', 'detour_3d'))
        self.assertEqual(
            events,
            [
                ('guard', 'mage_tower_exit'),
                ('indoor', 'mage_tower_exit', 'theramore_mage_tower'),
                ('guard', 'theramore_highway'),
                ('walk', 'theramore_highway', 'manual_3d_route'),
                ('guard', 'quagmire_approach'),
                ('walk', 'quagmire_approach', 'detour_3d'),
            ],
        )

    def test_combat_guard_failure_aborts_immediately_before_segment(self):
        plan = TransitPlan(
            from_label='chillwind_camp',
            to_label='sorrow_hill',
            map_id=0,
            segments=(
                TransitSegment(
                    label='seg_1',
                    mode='manual_3d_route',
                    waypoints_world=((931.0, -1430.0, 64.6), (1100.0, -1500.0, 62.0)),
                    route_ref='wpl_sorrowhill_road_v2',
                ),
                TransitSegment(
                    label='seg_2',
                    mode='detour_3d',
                    waypoints_world=((1100.0, -1500.0, 62.0), (1300.0, -1600.0, 60.0)),
                ),
                TransitSegment(
                    label='seg_3',
                    mode='detour_3d',
                    waypoints_world=((1300.0, -1600.0, 60.0), (1450.0, -1650.0, 58.0)),
                ),
            ),
        )
        walked = []
        guard_calls = 0

        def guard_abort_on_second():
            nonlocal guard_calls
            guard_calls += 1
            return {'ok': guard_calls != 2}

        res = run_overland_transit(
            plan,
            walk_fn=lambda seg: walked.append(seg.label) or {'ok': True},
            combat_guard_fn=guard_abort_on_second,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['completed_segments'], 1)
        self.assertEqual(res['total_segments'], 3)
        self.assertEqual(res['failed_segment'], 'seg_2')
        self.assertEqual(res['reason'], 'combat_guard_failed')
        self.assertEqual(res['modes_used'], ('manual_3d_route',))
        self.assertEqual(walked, ['seg_1'])

    def test_indoor_segment_requires_indoor_fn(self):
        plan = TransitPlan(
            from_label='theramore_plaza',
            to_label='horace_alder',
            map_id=1,
            segments=(
                TransitSegment(
                    label='theramore_tower',
                    mode='indoor_route',
                    waypoints_world=((-3720.0, -4413.0, 24.8), (-3764.0, -4438.0, 35.2)),
                    route_ref='theramore_mage_tower',
                ),
            ),
        )
        walk_calls = []
        res = run_overland_transit(
            plan,
            walk_fn=lambda seg: walk_calls.append(seg.label) or True,
            indoor_fn=None,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['completed_segments'], 0)
        self.assertEqual(res['total_segments'], 1)
        self.assertEqual(res['failed_segment'], 'theramore_tower')
        self.assertEqual(res['reason'], 'indoor_fn_required')
        self.assertEqual(res['modes_used'], ())
        self.assertEqual(walk_calls, [])

    def test_walk_failure_stops_cleanly(self):
        plan = TransitPlan(
            from_label='gadgetzan',
            to_label='tanaris_loop',
            map_id=1,
            segments=(
                TransitSegment(
                    label='exit_gate',
                    mode='detour_3d',
                    waypoints_world=((-7224.0, -3738.0, 8.5), (-7150.0, -3800.0, 9.0)),
                ),
                TransitSegment(
                    label='desert_run',
                    mode='manual_3d_route',
                    waypoints_world=((-7150.0, -3800.0, 9.0), (-7000.0, -4000.0, 10.0)),
                    route_ref='tanaris_43_46_user_new_v1',
                ),
            ),
        )
        res = run_overland_transit(
            plan,
            walk_fn=lambda seg: {'ok': seg.label != 'desert_run'},
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['completed_segments'], 1)
        self.assertEqual(res['total_segments'], 2)
        self.assertEqual(res['failed_segment'], 'desert_run')
        self.assertEqual(res['reason'], 'segment_failed')
        self.assertEqual(res['modes_used'], ('detour_3d',))


if __name__ == '__main__':
    unittest.main()
