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

    def test_build_town_nav3d_and_cli_town_commands_wire_nav3d_safely(self):
        from unittest import mock
        from wowclient.cli import (
            build_parser,
            cmd_bind_hearthstone,
            cmd_sell_junk,
            cmd_town,
            cmd_unlock_flight_master,
        )
        from wowclient.constants import (
            HASH_ZONE_DUSTWALLOW,
            HASH_ZONE_ELWYNN_FOREST,
            HASH_ZONE_IRONFORGE,
            HASH_ZONE_TANARIS,
        )
        from wowclient.town import build_town_nav3d

        # Ironforge keeps nav3d=None (grate guard max_stalls=0); explicit nav3d is preserved
        sentinel = object()
        self.assertIs(build_town_nav3d(zone='ironforge', nav3d=sentinel), sentinel)
        self.assertIsNone(build_town_nav3d(zone_hash=HASH_ZONE_IRONFORGE))
        self.assertIsNone(build_town_nav3d(zone='ironforge'))

        # Tanaris selects tanaris_vmap_exclusions.json; Dustwallow/Elwynn select default nav3d_exclusions.json
        with mock.patch('wowclient.nav3d.Detour3DNavigator') as mock_nav_cls:
            mock_inst = mock_nav_cls.return_value
            mock_inst.available.return_value = True
            got_dw = build_town_nav3d(zone_hash=HASH_ZONE_DUSTWALLOW, zone='dustwallow')
            self.assertIs(got_dw, mock_inst)
            self.assertTrue(str(mock_nav_cls.call_args.kwargs['exclusions_path']).endswith('nav3d_exclusions.json'))

            got_tan = build_town_nav3d(zone_hash=HASH_ZONE_TANARIS, zone='tanaris')
            self.assertIs(got_tan, mock_inst)
            self.assertTrue(str(mock_nav_cls.call_args.kwargs['exclusions_path']).endswith('tanaris_vmap_exclusions.json'))

        fake_nav = mock.MagicMock(name='FakeTownNav3D')
        parser = build_parser()

        def _make_fake_rt(state):
            rt = mock.MagicMock()
            rt.__enter__.return_value = rt
            rt.__exit__.return_value = False
            rt.report = {}
            rt.wait_ready.return_value = dict(state)
            return rt

        # 1. cmd_bind_hearthstone passes nav3d to outdoor, indoor, and walk_out while keeping indoor detour_strafe=False
        bind_calls = []

        def _rec_walk(_rt, pts, **kw):
            bind_calls.append(dict(pts=tuple(pts), nav3d=kw.get('nav3d'), detour_strafe=kw.get('detour_strafe')))
            return {'result': 'completed', 'final': {'pos_x': pts[-1][0], 'pos_y': pts[-1][1], 'zone_hash': HASH_ZONE_DUSTWALLOW, 'dead': False}}

        args_bind = parser.parse_args(['--after', 'guard', 'bind-hearthstone', '--inn', 'theramore'])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=_make_fake_rt({'pos_x': 0.674, 'pos_y': 0.513, 'zone_hash': HASH_ZONE_DUSTWALLOW, 'dead': False})), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=_rec_walk), \
             mock.patch('wowclient.cli.bind_hearthstone_at_innkeeper', return_value={'result': 'bound'}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit'):
            rc_bind = cmd_bind_hearthstone(args_bind)
        self.assertEqual(rc_bind, 0)
        self.assertEqual(len(bind_calls), 3)
        for call in bind_calls:
            self.assertIs(call['nav3d'], fake_nav)
        self.assertFalse(bind_calls[1]['detour_strafe'])  # indoor approach
        self.assertFalse(bind_calls[2]['detour_strafe'])  # indoor walk_out

        # 2. cmd_unlock_flight_master passes nav3d to walk_in
        fm_calls = []
        args_fm = parser.parse_args(['--after', 'guard', 'unlock-flight-master', '--node', 'theramore'])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=_make_fake_rt({'pos_x': 0.665, 'pos_y': 0.490, 'zone_hash': HASH_ZONE_DUSTWALLOW, 'dead': False})), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=lambda _rt, pts, **kw: (fm_calls.append(kw) or {'result': 'completed'})), \
             mock.patch('wowclient.cli.unlock_flight_master', return_value={'result': 'unlocked', 'taxi_frame_verified': True}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit'):
            rc_fm = cmd_unlock_flight_master(args_fm)
        self.assertEqual(rc_fm, 0)
        self.assertGreaterEqual(len(fm_calls), 1)
        self.assertIs(fm_calls[0].get('nav3d'), fake_nav)

        # 3. cmd_sell_junk --merchant piter --walk-to-vendor passes nav3d
        sell_calls = []
        args_sell = parser.parse_args(['--after', 'guard', 'sell-junk', '--merchant', 'piter', '--walk-to-vendor'])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=_make_fake_rt({'pos_x': 0.674, 'pos_y': 0.513, 'zone_hash': HASH_ZONE_DUSTWALLOW, 'dead': False})), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=lambda _rt, pts, **kw: (sell_calls.append(kw) or {'result': 'completed'})), \
             mock.patch('wowclient.cli.vendor_sell_junk', return_value={'result': 'sold_junk'}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit'):
            rc_sell = cmd_sell_junk(args_sell)
        self.assertEqual(rc_sell, 0)
        self.assertEqual(len(sell_calls), 1)
        self.assertIs(sell_calls[0].get('nav3d'), fake_nav)

        # 4. cmd_town Goldshire passes nav3d to walk_in & walk_out while keeping detour_strafe=False
        gs_calls = []
        args_gs = parser.parse_args(['--after', 'guard', 'town', '--action', 'train-mage'])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=_make_fake_rt({'pos_x': 0.4369, 'pos_y': 0.6579, 'zone_hash': HASH_ZONE_ELWYNN_FOREST, 'dead': False})), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=lambda _rt, pts, **kw: (gs_calls.append(kw) or {'result': 'completed'})), \
             mock.patch('wowclient.cli.train_at_mage_trainer', return_value={'result': 'trained', 'trained': 1}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit'):
            rc_gs = cmd_town(args_gs)
        self.assertEqual(rc_gs, 0)
        self.assertEqual(len(gs_calls), 2)
        for kw in gs_calls:
            self.assertIs(kw.get('nav3d'), fake_nav)
            self.assertFalse(kw.get('detour_strafe'))

        # 5. cmd_town --theramore passes nav3d outdoors/ground-floor, NEVER enables detour_strafe or multi-floor nav3d on elevated hollow spiral stairs
        th_calls = []
        args_th = parser.parse_args(['--after', 'guard', 'town', '--action', 'train-mage', '--theramore', '--skip-walk-out'])

        def _fake_follow_tower(route, step_fn, **_kw):
            # Exercise both a ground-floor doorway step (z<16) and an elevated spiral stair step (z>=16)
            step_fn(0, 1, (-3742.0, -4455.0, 11.5), (-3740.0, -4452.0, 12.2), arrival_radius_yd=1.5, detour_strafe=False)
            step_fn(10, 11, (-3738.0, -4448.0, 28.0), (-3736.0, -4446.0, 31.0), arrival_radius_yd=1.5, detour_strafe=False)
            return {'ok': True}

        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=_make_fake_rt({'pos_x': 0.674, 'pos_y': 0.513, 'zone_hash': HASH_ZONE_DUSTWALLOW, 'dead': False})), \
             mock.patch('wowclient.cli.build_town_nav3d', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=lambda _rt, pts, **kw: (th_calls.append(kw) or {'result': 'completed'})), \
             mock.patch('wowclient.cli.follow_indoor_route', side_effect=_fake_follow_tower), \
             mock.patch('wowclient.cli.train_at_mage_trainer', return_value={'result': 'trained', 'trained': 1}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit'):
            rc_th = cmd_town(args_th)
        self.assertEqual(rc_th, 0)
        # Calls: [0]=walk_to_tower (outdoor, nav3d ON), [1]=base_rec (ground, nav3d ON),
        # [2]=ground-floor tower step (nav3d ON, detour_strafe=False), [3]=elevated spiral step (nav3d=None, detour_strafe=False), [4]=horace top ring (nav3d=None, detour_strafe=False)
        self.assertGreaterEqual(len(th_calls), 5)
        self.assertIs(th_calls[0].get('nav3d'), fake_nav)
        self.assertIs(th_calls[1].get('nav3d'), fake_nav)
        self.assertIs(th_calls[2].get('nav3d'), fake_nav)
        self.assertFalse(th_calls[2].get('detour_strafe'))
        self.assertIsNone(th_calls[3].get('nav3d'))
        self.assertFalse(th_calls[3].get('detour_strafe'))
        self.assertIsNone(th_calls[4].get('nav3d'))
        self.assertFalse(th_calls[4].get('detour_strafe'))

    def test_narrow_doorway_layer2_bounds_blocked_backoff_and_cliff_guard(self):
        import math
        from unittest import mock
        from wowclient.constants import DUSTWALLOW_XY_RATIO, HASH_ZONE_DUSTWALLOW, VK_S, VK_W
        from wowclient.navigation import forward_vector, walk_to_waypoint

        class _InstantLease:
            def __init__(self, cb, _dur):
                self._cb = cb
                self.expired = self
                self._fired = False

            def __enter__(self):
                self._cb(True)
                return self

            def __exit__(self, *_a):
                self._cb(False)

            def wait(self, _dt):
                if not self._fired:
                    self._fired = True
                    return False
                return True

        # Case A: Pressed against a narrow stone gate wall -> left/right probes both return
        # `ledge_or_missing_navmesh` (layer2_bounds_blocked) while behind is safe.
        # Backoff via VK_S frees the character from the wall, then Detour3D routes cleanly to downstream WP!
        sim = {'x': 0.6415, 'y': 0.4498, 'facing': 0.0, 'now': 0.0, 'keys': []}
        goal = (0.6415, 0.4450)
        downstream = ((0.6380, 0.4420),)

        # Wall blocks straight north when x > 0.6400 and y < 0.4495
        def _blocked(x, y):
            return x > 0.6400 and y < 0.4495

        def _send(vk, down):
            if down:
                sim['keys'].append(vk)
                return
            sim['now'] += 0.1
            fx, fy = forward_vector(sim['facing'], DUSTWALLOW_XY_RATIO)
            if vk == VK_S:
                # Backing off moves cleanly south (+y) off the wall
                sim['x'] -= fx * 0.0020 * DUSTWALLOW_XY_RATIO
                sim['y'] -= fy * 0.0020
            elif vk == VK_W:
                nx = sim['x'] + fx * 0.0030 * DUSTWALLOW_XY_RATIO
                ny = sim['y'] + fy * 0.0030
                if not _blocked(nx, ny):
                    sim['x'], sim['y'] = nx, ny

        def _read():
            return {
                'pos_x': sim['x'],
                'pos_y': sim['y'],
                'facing': sim['facing'],
                'zone_hash': HASH_ZONE_DUSTWALLOW,
                'dead': False,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
                'speed': 0.0,
            }

        class _GateNav3D:
            def available(self):
                return True

            def probe_lateral_safety_norm(self, origin, cand, _zh, **_kw):
                # Moving south (cand[1] > origin[1] + 0.0002) is safe deck behind;
                # left/right lateral strafe probes hit gate walls -> ledge_or_missing_navmesh!
                if cand[1] > origin[1] + 0.0001:
                    return {'safe': True, 'reason': 'ok'}
                return {'safe': False, 'reason': 'ledge_or_missing_navmesh'}

            def replan_unstuck_norm(self, cur, tgt, _zh):
                # While pressed against the wall (cur[1] <= 0.4500), direct replan returns a blocked 1-pt path.
                if cur[1] <= 0.4500:
                    return {'ok': True, 'reason': 'detour3d_replan', 'max_slope_deg': 2.0, 'waypoints_norm': [goal]}
                # After backing off (cur[1] > 0.4500), Detour3D routes cleanly west of wall into downstream archway!
                if tgt == downstream[0]:
                    return {
                        'ok': True,
                        'reason': 'detour3d_replan',
                        'max_slope_deg': 3.0,
                        'waypoints_norm': [(0.6380, 0.4510), downstream[0]],
                    }
                return {'ok': False, 'reason': 'goal_behind_pillar', 'waypoints_norm': []}

        # Patch turn_to to immediately snap facing to target heading in the deterministic sim
        import wowclient.navigation as nav_mod

        def _snap_turn(angle, st, **_kw):
            sim['facing'] = angle
            return angle, []

        with mock.patch.object(nav_mod, 'turn_to', side_effect=_snap_turn):
            res = walk_to_waypoint(
                goal,
                _read(),
                read=_read,
                send=_send,
                allowed=lambda _s: True,
                arrival_radius=0.0010,
                max_stalls=2,
                detour_strafe=True,
                downstream_goals=downstream,
                nav3d=_GateNav3D(),
                zone_hash=HASH_ZONE_DUSTWALLOW,
                xy_ratio=DUSTWALLOW_XY_RATIO,
                clock=lambda: sim['now'],
                sleep=lambda _dt: None,
                lease_type=_InstantLease,
            )

        self.assertTrue(res.reached, res)
        self.assertEqual(res.reason, 'detour_advanced_to_downstream')
        self.assertIn(VK_S, sim['keys'])
        stages = [d.get('stage') for d in res.detours]
        self.assertIn('layer2_bounds_blocked', stages)
        self.assertIn('narrow_backoff_detour3d', stages)

        # Case B: Cliff drop-off behind the player -> backoff is VETOED (zero VK_S sent!)
        sim_cliff = {'x': 0.6415, 'y': 0.4498, 'facing': 0.0, 'now': 0.0, 'keys': []}

        class _CliffBehindNav3D:
            def available(self):
                return True

            def probe_lateral_safety_norm(self, _origin, _cand, _zh, **_kw):
                return {'safe': False, 'reason': 'steep_drop_off'}

            def replan_unstuck_norm(self, _cur, _tgt, _zh):
                return {'ok': False, 'reason': 'no_low_slope_3d_path', 'waypoints_norm': []}

        def _send_cliff(vk, down):
            if down:
                sim_cliff['keys'].append(vk)
            else:
                sim_cliff['now'] += 0.1

        with mock.patch.object(nav_mod, 'turn_to', side_effect=lambda a, s, **_k: (a, [])):
            res_cliff = walk_to_waypoint(
                goal,
                {
                    'pos_x': sim_cliff['x'],
                    'pos_y': sim_cliff['y'],
                    'facing': 0.0,
                    'zone_hash': HASH_ZONE_DUSTWALLOW,
                    'dead': False,
                    'combat': False,
                    'chat_open': False,
                    'game_menu': False,
                    'speed': 0.0,
                },
                read=lambda: {
                    'pos_x': sim_cliff['x'],
                    'pos_y': sim_cliff['y'],
                    'facing': 0.0,
                    'zone_hash': HASH_ZONE_DUSTWALLOW,
                    'dead': False,
                    'combat': False,
                    'chat_open': False,
                    'game_menu': False,
                    'speed': 0.0,
                },
                send=_send_cliff,
                allowed=lambda _s: True,
                arrival_radius=0.0010,
                max_stalls=2,
                detour_strafe=True,
                downstream_goals=downstream,
                nav3d=_CliffBehindNav3D(),
                zone_hash=HASH_ZONE_DUSTWALLOW,
                xy_ratio=DUSTWALLOW_XY_RATIO,
                clock=lambda: sim_cliff['now'],
                sleep=lambda _dt: None,
                lease_type=_InstantLease,
            )

        self.assertFalse(res_cliff.reached)
        self.assertEqual(res_cliff.reason, 'no_progress')
        self.assertNotIn(VK_S, sim_cliff['keys'])
        nb_recs = [d for d in res_cliff.detours if d.get('stage') == 'narrow_backoff_detour3d']
        self.assertTrue(nb_recs)
        self.assertEqual(nb_recs[0].get('backoff_blocked_reason'), 'steep_drop_off')

        # Case C: Indoor doorway (`detour_strafe=False`) with `nav3d` enabled -> backs off doorframe & routes out!
        sim_inn = {'x': 0.6415, 'y': 0.4498, 'facing': 0.0, 'now': 0.0, 'keys': []}

        def _send_inn(vk, down):
            if down:
                sim_inn['keys'].append(vk)
                return
            sim_inn['now'] += 0.1
            fx, fy = forward_vector(sim_inn['facing'], DUSTWALLOW_XY_RATIO)
            if vk == VK_S:
                sim_inn['x'] -= fx * 0.0020 * DUSTWALLOW_XY_RATIO
                sim_inn['y'] -= fy * 0.0020
            elif vk == VK_W:
                nx = sim_inn['x'] + fx * 0.0030 * DUSTWALLOW_XY_RATIO
                ny = sim_inn['y'] + fy * 0.0030
                if not _blocked(nx, ny):
                    sim_inn['x'], sim_inn['y'] = nx, ny

        def _read_inn():
            return {
                'pos_x': sim_inn['x'],
                'pos_y': sim_inn['y'],
                'facing': sim_inn['facing'],
                'zone_hash': HASH_ZONE_DUSTWALLOW,
                'dead': False,
                'combat': False,
                'chat_open': False,
                'game_menu': False,
                'speed': 0.0,
            }

        def _snap_turn_inn(angle, st, **_kw):
            sim_inn['facing'] = angle
            return angle, []

        with mock.patch.object(nav_mod, 'turn_to', side_effect=_snap_turn_inn):
            res_inn = walk_to_waypoint(
                goal,
                _read_inn(),
                read=_read_inn,
                send=_send_inn,
                allowed=lambda _s: True,
                arrival_radius=0.0010,
                max_stalls=2,
                detour_strafe=False,
                downstream_goals=downstream,
                nav3d=_GateNav3D(),
                zone_hash=HASH_ZONE_DUSTWALLOW,
                xy_ratio=DUSTWALLOW_XY_RATIO,
                clock=lambda: sim_inn['now'],
                sleep=lambda _dt: None,
                lease_type=_InstantLease,
            )

        self.assertTrue(res_inn.reached, res_inn)
        self.assertEqual(res_inn.reason, 'detour_advanced_to_downstream')
        self.assertIn(VK_S, sim_inn['keys'])
        nb_inn = [d for d in res_inn.detours if d.get('stage') == 'narrow_backoff_detour3d']
        self.assertTrue(nb_inn)
        self.assertEqual(nb_inn[0].get('trigger'), 'indoor_detour3d_stall')

    def test_hr038_theramore_town_routes_library_backed_and_3d_validated(self):
        import json
        import math
        import tempfile
        from pathlib import Path
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, world_to_zone_norm
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path
        from wowclient.town import (
            FLIGHT_MASTER_PROFILES,
            INNKEEPER_PROFILES,
            THERAMORE_FM_TO_INN_DOOR,
            THERAMORE_FM_TO_PITER,
            THERAMORE_FM_TO_TOWER,
            THERAMORE_INN_DOOR_TO_JANENE,
            THERAMORE_INN_JANENE_TO_PLAZA,
            THERAMORE_PIER_TO_BALDRUC,
            THERAMORE_PLAZA_TO_INN_DOOR,
            THERAMORE_TOWN_ROUTE_ASSETS,
            load_town_library_route_norm,
            load_town_library_route_world,
        )

        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'
        nav = Detour3DNavigator()

        expected_assets = (
            ('inn_janene', 'theramore_inn_janene_v1.json', '塞拉摩_旅店Janene进出_3D', 20),
            ('vendor_piter', 'theramore_vendor_piter_v1.json', '塞拉摩_商贩PiterVerance_3D', 13),
            ('flight_master_baldruc', 'theramore_flight_master_baldruc_v1.json', '塞拉摩_鸟点Baldruc_3D', 15),
            ('fm_to_tower', 'theramore_fm_to_tower_v1.json', '塞拉摩_鸟点至法师塔_3D', 12),
        )
        for asset_key, fname, lib_name, exp_n in expected_assets:
            self.assertEqual(THERAMORE_TOWN_ROUTE_ASSETS[asset_key], fname)
            fpath = routes_dir / fname
            self.assertTrue(fpath.exists(), f'missing HR-038 Theramore route JSON: {fpath}')
            doc = json.loads(fpath.read_text(encoding='utf-8'))
            self.assertEqual(doc.get('route_library_map'), 'dustwallow')
            self.assertEqual(doc.get('route_library_name'), lib_name)
            self.assertEqual((doc.get('route_library') or {}).get('map'), 'dustwallow')
            self.assertEqual((doc.get('route_library') or {}).get('name'), lib_name)
            wps = load_town_library_route_world(fname)
            self.assertEqual(len(wps), exp_n)
            for i, (a, b) in enumerate(zip(wps, wps[1:])):
                self.assertEqual(len(a), 3)
                d2 = math.hypot(b[0] - a[0], b[1] - a[1])
                self.assertGreaterEqual(d2, 1.0, f'{fname} duplicate/too-close edge {i}->{i+1}: {a} -> {b}')
            val = validate_execution_path(wps, 1, nav.exclusions, 30.0)
            self.assertTrue(val['ok'], f'{fname} 3D validation failed: {val}')
            self.assertEqual(val['exclusion_hits'], 0, f'{fname} hit nav3d_exclusions')

        # Verify town.py constants & profiles load directly from the versioned 3D JSON assets
        self.assertEqual(THERAMORE_PLAZA_TO_INN_DOOR, THERAMORE_FM_TO_INN_DOOR)
        self.assertEqual(
            THERAMORE_FM_TO_INN_DOOR,
            load_town_library_route_norm('theramore_inn_janene_v1.json', field='outdoor_approach_world'),
        )
        self.assertEqual(
            THERAMORE_INN_DOOR_TO_JANENE,
            load_town_library_route_norm('theramore_inn_janene_v1.json', field='indoor_approach_world'),
        )
        self.assertEqual(
            THERAMORE_INN_JANENE_TO_PLAZA,
            load_town_library_route_norm('theramore_inn_janene_v1.json', field='walk_out_world'),
        )
        self.assertEqual(
            THERAMORE_FM_TO_PITER,
            load_town_library_route_norm('theramore_vendor_piter_v1.json'),
        )
        self.assertEqual(
            THERAMORE_PIER_TO_BALDRUC,
            load_town_library_route_norm('theramore_flight_master_baldruc_v1.json'),
        )
        self.assertEqual(
            THERAMORE_FM_TO_TOWER,
            load_town_library_route_norm('theramore_fm_to_tower_v1.json'),
        )
        self.assertEqual(INNKEEPER_PROFILES['theramore'].outdoor_approach, THERAMORE_FM_TO_INN_DOOR)
        self.assertEqual(INNKEEPER_PROFILES['theramore'].indoor_approach, THERAMORE_INN_DOOR_TO_JANENE)
        self.assertEqual(INNKEEPER_PROFILES['theramore'].walk_out, THERAMORE_INN_JANENE_TO_PLAZA)
        self.assertEqual(FLIGHT_MASTER_PROFILES['theramore'].approach_route, THERAMORE_PIER_TO_BALDRUC)

        # Verify loader truly prioritizes JSON over fallback
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_w = [[-3800.0, -4500.0, 11.0], [-3750.0, -4480.0, 12.0]]
            (Path(tmpdir) / 'override_v1.json').write_text(
                json.dumps({'waypoints_world': custom_w}),
                encoding='utf-8',
            )
            loaded = load_town_library_route_norm(
                'override_v1.json',
                zone_hash=HASH_ZONE_DUSTWALLOW,
                fallback=((0.1, 0.1),),
                routes_dir=tmpdir,
            )
            expected = tuple(
                tuple(round(v, 5) for v in world_to_zone_norm(p[0], p[1], HASH_ZONE_DUSTWALLOW))
                for p in custom_w
            )
            self.assertEqual(loaded, expected)
            # Missing JSON falls back cleanly
            fb = load_town_library_route_norm(
                'missing_v1.json',
                fallback=((0.2, 0.3),),
                routes_dir=tmpdir,
            )
            self.assertEqual(fb, ((0.2, 0.3),))

    def test_theramore_mailbox_profile_hub_wiring_and_hr038_3d_route(self):
        import json
        import math
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_DUSTWALLOW, world_to_zone_norm
        from wowclient.nav3d import Detour3DNavigator, validate_execution_path
        from wowclient.town import (
            THERAMORE_FM_TO_MAILBOX,
            THERAMORE_MAILBOX_TO_ROAD,
            THERAMORE_TOWN_ROUTE_ASSETS,
            get_mailbox_profile,
            list_mailbox_profiles,
            load_town_library_route_norm,
            load_town_library_route_world,
        )
        from wowclient.town_service import build_town_visit_plan

        # 1. MailboxSpec registered in MAILBOX_PROFILES & TOWN_HUBS['theramore']
        self.assertIn('theramore', MAILBOX_PROFILES)
        self.assertIn('theramore', list_mailbox_profiles())
        mb = get_mailbox_profile('theramore')
        self.assertEqual(mb.world_xy, (-3618.42, -4437.94))
        self.assertEqual(mb.stand_world_xy, (-3616.0, -4437.5))
        self.assertEqual(mb.zone_hash, HASH_ZONE_DUSTWALLOW)
        dist_yd = math.hypot(mb.stand_world_xy[0] - mb.world_xy[0], mb.stand_world_xy[1] - mb.world_xy[1])
        self.assertLessEqual(dist_yd, 4.0)
        self.assertGreaterEqual(dist_yd, 1.5)

        hub = get_town_hub('theramore')
        self.assertEqual(hub.mailbox_key, 'theramore')

        # Lv40 Theramore town plan includes BOTH train_mage (Horace Alder) and mailbox_loot_equip (theramore)
        plan = build_town_visit_plan('theramore', needs_train=True, needs_mailbox=True)
        steps_by_name = {s['step']: s for s in plan['steps']}
        self.assertIn('train_mage', steps_by_name)
        self.assertIn('mailbox_loot_equip', steps_by_name)
        self.assertEqual(steps_by_name['mailbox_loot_equip']['mailbox_key'], 'theramore')

        # CLI accepts `--mailbox theramore`
        parser = build_parser()
        a_mb = parser.parse_args(['mail-equip', '--mailbox', 'theramore'])
        self.assertEqual(a_mb.mailbox, 'theramore')

        # 2. HR-038 route JSON asset, metadata, and 3D geometry
        self.assertEqual(THERAMORE_TOWN_ROUTE_ASSETS.get('mailbox'), 'theramore_mailbox_v1.json')
        route_path = Path(__file__).resolve().parent / 'wowclient' / 'routes' / 'theramore_mailbox_v1.json'
        self.assertTrue(route_path.is_file())
        doc = json.loads(route_path.read_text(encoding='utf-8'))
        self.assertEqual(doc['name'], 'theramore_mailbox_v1')
        self.assertEqual(doc['map_id'], 1)
        self.assertEqual(doc['zone'], 'dustwallow')
        self.assertEqual(doc['zone_hash'], HASH_ZONE_DUSTWALLOW)
        self.assertIs(doc['loop'], False)
        self.assertEqual(doc['route_library_map'], 'dustwallow')
        self.assertEqual(doc['route_library_name'], '塞拉摩_旅店门口邮箱_3D')
        self.assertEqual(tuple(doc['mailbox_world_xy']), mb.world_xy)
        self.assertEqual(tuple(doc['stand_world_xy']), mb.stand_world_xy)

        wps = load_town_library_route_world('theramore_mailbox_v1.json')
        out_wps = load_town_library_route_world('theramore_mailbox_v1.json', field='walk_out_world')
        self.assertEqual(wps[-1][:2], mb.stand_world_xy)
        self.assertEqual(out_wps[0][:2], mb.stand_world_xy)
        self.assertEqual(THERAMORE_FM_TO_MAILBOX, load_town_library_route_norm('theramore_mailbox_v1.json'))
        self.assertEqual(
            THERAMORE_MAILBOX_TO_ROAD,
            load_town_library_route_norm('theramore_mailbox_v1.json', field='walk_out_world'),
        )
        stand_norm = tuple(round(v, 5) for v in world_to_zone_norm(mb.stand_world_xy[0], mb.stand_world_xy[1], HASH_ZONE_DUSTWALLOW))
        self.assertEqual(THERAMORE_FM_TO_MAILBOX[-1], stand_norm)

        nav = Detour3DNavigator()
        val_in = validate_execution_path(wps, 1, nav.exclusions, 44.0)
        val_out = validate_execution_path(out_wps, 1, nav.exclusions, 44.0)
        self.assertTrue(val_in['ok'], val_in)
        self.assertEqual(val_in['exclusion_hits'], 0)
        self.assertTrue(val_out['ok'], val_out)
        self.assertEqual(val_out['exclusion_hits'], 0)


if __name__ == '__main__':
    unittest.main()
