"""Regression tests for Lv46 Tanaris <-> Theramore autonomous loop reuse (Gaps 1-4).

100% offline/mocked — NEVER touches live Wow.exe or sends desktop input.
Covers:
  - Gap 1: Per-GUID progress & FlightUnlockTracker sync, Hearthstone ready -> Theramore,
    Hearthstone cooldown fallback -> Flight gadgetzan -> theramore (never 3-leg overland),
    and Lv47 auto-switch to `tanaris-47-49`.
  - Gap 2: Opportunistic `vendor_sell_repair` before `train_mage` (HR-021) when returning
    to a hub with a vendor and `bag_items >= 45` or `min_durability_pct < 90.0`, while
    staying backward compatible when `bag_items=0, min_durability_pct=100.0`.
  - Gap 3: Shared `maybe_exit_theramore_inn` across `exec_vendor_sell_repair`,
    `exec_train_mage`, and Theramore flight departure (`fly_to_taxi_node` /
    `discover_flight_path`), plus 3D-safe Baldruc approaches from Tower/Plaza/Piter/Pier.
  - Gap 4: `tanaris-43-46` `entry_paths` (`tanaris_43_46_entry_corridor_v1`) geometry,
    0 exclusion hits, bidirectional 3D slope <= 44 deg, and `parity_gate` pass.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.campaign import CampaignConfig, plan_next_campaign_action
from wowclient.campaign_live import (
    LiveCampaignConfig,
    load_live_action_bar_config,
    run_live_campaign,
)
from wowclient.char_progress import CharacterProgressStore
from wowclient.constants import (
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_TANARIS,
    world_to_zone_norm,
    zone_norm_to_world,
)
from wowclient.field_session import load_field_profile
from wowclient.nav3d import (
    DEFAULT_MMAPS_DIR,
    Detour3DNavigator,
    path_exclusion_hits,
    validate_execution_path,
)
from wowclient.parity_gate import validate_field_session_parity
from wowclient.town import (
    THERAMORE_FM_TO_PITER,
    THERAMORE_FM_TO_TOWER,
    THERAMORE_INN_JANENE_TO_PLAZA,
    THERAMORE_PIER_TO_BALDRUC,
    build_town_nav3d,
    discover_flight_path,
    fly_to_taxi_node,
    is_inside_theramore_inn,
    maybe_exit_theramore_inn,
    plan_theramore_approach_to_baldruc,
)
from wowclient.town_executors import exec_train_mage, exec_vendor_sell_repair
from wowclient.town_service import FlightUnlockTracker, build_town_visit_plan


ASF_GUID = '0x000000000000000F'
ASF_FLIGHTS = [
    'stormwind',
    'ironforge',
    'darkshire',
    'rebel_camp',
    'menethil',
    'theramore',
    'gadgetzan',
]


class _StubRuntime:
    """Minimal offline runtime stub (never touches live Wow.exe)."""

    def __init__(self, state: dict):
        self.state = dict(state)
        self.running = True
        self.phases: list[str] = []
        self._now = 100.0

    def clock(self) -> float:
        self._now += 0.05
        return self._now

    def phase(self, name: str) -> None:
        self.phases.append(name)

    def read(self, **_kwargs) -> dict:
        self.state['frame'] = int(self.state.get('frame', 0)) + 1
        return dict(self.state)

    def read_state(self) -> dict:
        return self.read()

    def send_key(self, *_args, **_kwargs) -> None:
        return None


class TestGap1ProgressAndHearthFlightRouting(unittest.TestCase):
    def test_lv46_tanaris_dry_run_uses_hearthstone_when_ready(self):
        with tempfile.TemporaryDirectory() as td:
            prog_path = Path(td) / 'char_progress_v1.json'
            fu_path = Path(td) / 'flight_unlocks.json'

            store = CharacterProgressStore(prog_path)
            store.update(
                ASF_GUID,
                identity={'char_name': 'Asf', 'class_name': 'Mage'},
                milestones={
                    'hearthstone_hub_key': 'theramore',
                    'unlocked_flights': ASF_FLIGHTS,
                    'last_trained_level': 44,
                    'last_mail_level': 40,
                },
                auto_save=True,
            )
            ft = FlightUnlockTracker(ASF_FLIGHTS, path=fu_path, player_guid=ASF_GUID)
            ft.save(fu_path)

            with mock.patch('wowclient.campaign_live.ClientRuntime.live') as live_mock:
                res = run_live_campaign(
                    LiveCampaignConfig(
                        dry_run=True,
                        offline_level=46,
                        offline_zone_hash=HASH_ZONE_TANARIS,
                        target_level=49,
                        allow_zone_transition=True,
                        player_guid=ASF_GUID,
                        progress_file=prog_path,
                    )
                )
            live_mock.assert_not_called()

        self.assertTrue(res['ok'])
        self.assertEqual(res['decision']['action'], 'town_service')
        self.assertEqual(res['decision']['target_hub_key'], 'theramore')
        self.assertEqual(res['decision']['reason'], 'core_skill_milestone:46')
        tplan = res['transit_plan']
        self.assertIsNotNone(tplan)
        self.assertTrue(tplan['ok'])
        self.assertTrue(tplan['uses_hearth'])
        self.assertEqual(
            [(leg['kind'], leg['from_node'], leg['to_node']) for leg in tplan['legs']],
            [('hearth', 'tanaris_field', 'theramore')],
        )
        # Offline snapshot has bag_items=0, min_durability_pct=100.0 -> no opportunistic vendor step.
        step_names = [s['step'] for s in res['town_plan']['steps']]
        self.assertNotIn('unlock_flight', step_names)
        self.assertNotIn('vendor_sell_repair', step_names)
        self.assertEqual(step_names[0], 'train_mage')

    def test_lv46_tanaris_hearth_on_cooldown_picks_flight_not_overland(self):
        snap = {
            'player_guid': ASF_GUID,
            'level': 46,
            'zone_hash': HASH_ZONE_TANARIS,
            'bag_items': 65,
            'min_durability_pct': 85.0,
            'hearth_ready': False,
        }
        dec = plan_next_campaign_action(
            snap,
            CampaignConfig(target_level=49),
            last_trained_level=44,
            last_mail_level=40,
            unlocked_flights=FlightUnlockTracker(ASF_FLIGHTS),
            hearth_hub_key='theramore',
            hearth_ready=False,
        )
        self.assertEqual(dec.action, 'town_service')
        self.assertEqual(dec.target_hub_key, 'theramore')
        self.assertIsNotNone(dec.transit_plan)
        self.assertTrue(dec.transit_plan.ok)
        self.assertFalse(dec.transit_plan.uses_hearth)
        self.assertEqual(
            [(leg.kind, leg.from_node, leg.to_node) for leg in dec.transit_plan.legs],
            [
                ('overland', 'tanaris_field', 'gadgetzan'),
                ('flight', 'gadgetzan', 'theramore'),
            ],
        )

    def test_flight_unlocks_json_syncs_into_dry_run_router_when_missing_from_char_progress(self):
        """If `theramore` is unlocked in `flight_unlocks.json` only, dry-run router still sees it."""
        with tempfile.TemporaryDirectory() as td:
            prog_path = Path(td) / 'char_progress_v1.json'
            fu_path = Path(td) / 'flight_unlocks.json'

            # char_progress_v1.json only lists gadgetzan, while flight_unlocks.json has theramore too.
            store = CharacterProgressStore(prog_path)
            store.update(
                ASF_GUID,
                milestones={
                    'hearthstone_hub_key': 'theramore',
                    'unlocked_flights': ['gadgetzan'],
                    'last_trained_level': 44,
                    'last_mail_level': 40,
                },
                auto_save=True,
            )
            FlightUnlockTracker(ASF_FLIGHTS, path=fu_path, player_guid=ASF_GUID).save(fu_path)

            snap = {
                'player_guid': ASF_GUID,
                'level': 46,
                'zone_hash': HASH_ZONE_TANARIS,
                'bag_items': 10,
                'min_durability_pct': 100.0,
                'hearth_ready': False,
            }
            res = run_live_campaign(
                LiveCampaignConfig(
                    dry_run=True,
                    target_level=49,
                    allow_zone_transition=True,
                    player_guid=ASF_GUID,
                    progress_file=prog_path,
                ),
                snapshot_fn=lambda: dict(snap),
            )

        self.assertTrue(res['ok'])
        self.assertFalse(res['transit_plan']['uses_hearth'])
        self.assertEqual(
            [(leg['kind'], leg['from_node'], leg['to_node']) for leg in res['transit_plan']['legs']],
            [
                ('overland', 'tanaris_field', 'gadgetzan'),
                ('flight', 'gadgetzan', 'theramore'),
            ],
        )
        # Because theramore is unlocked via flight_unlocks.json, unlock_flight is omitted.
        self.assertNotIn('unlock_flight', [s['step'] for s in res['town_plan']['steps']])

    def test_lv47_auto_switches_to_tanaris_47_49(self):
        snap = {
            'player_guid': ASF_GUID,
            'level': 47,
            'zone_hash': HASH_ZONE_TANARIS,
            'bag_items': 20,
            'min_durability_pct': 95.0,
        }
        dec = plan_next_campaign_action(
            snap,
            CampaignConfig(target_level=49),
            last_trained_level=46,
            last_mail_level=40,
            unlocked_flights=FlightUnlockTracker(ASF_FLIGHTS),
            hearth_hub_key='theramore',
        )
        self.assertEqual(dec.action, 'grind')
        self.assertEqual(dec.stage_id, 'tanaris_47_49')
        self.assertEqual(dec.field_profile, 'tanaris-47-49')


class TestGap2OpportunisticVendorStep(unittest.TestCase):
    def test_opportunistic_vendor_included_before_train_for_high_bags_or_worn_durability(self):
        # Both bags >= 45 and durability < 90%
        plan_both = build_town_visit_plan(
            'theramore',
            unlocked_flights=ASF_FLIGHTS,
            needs_train=True,
            bag_items=65,
            min_durability_pct=85.0,
        )
        steps_both = [s['step'] for s in plan_both['steps']]
        self.assertIn('vendor_sell_repair', steps_both)
        self.assertIn('train_mage', steps_both)
        self.assertLess(steps_both.index('vendor_sell_repair'), steps_both.index('train_mage'))
        v_step = next(s for s in plan_both['steps'] if s['step'] == 'vendor_sell_repair')
        self.assertEqual(v_step['vendor_key'], 'piter')
        self.assertTrue(v_step['do_repair'])

        # Bags == 45 threshold only (full durability -> sell only, do_repair=False)
        plan_bags = build_town_visit_plan(
            'theramore',
            unlocked_flights=ASF_FLIGHTS,
            needs_train=True,
            bag_items=45,
            min_durability_pct=100.0,
        )
        steps_bags = [s['step'] for s in plan_bags['steps']]
        self.assertIn('vendor_sell_repair', steps_bags)
        self.assertLess(steps_bags.index('vendor_sell_repair'), steps_bags.index('train_mage'))
        v_bags = next(s for s in plan_bags['steps'] if s['step'] == 'vendor_sell_repair')
        self.assertFalse(v_bags['do_repair'])

        # Durability < 90% only (empty bags -> repair enabled)
        plan_dur = build_town_visit_plan(
            'theramore',
            unlocked_flights=ASF_FLIGHTS,
            needs_train=True,
            bag_items=0,
            min_durability_pct=89.5,
        )
        steps_dur = [s['step'] for s in plan_dur['steps']]
        self.assertIn('vendor_sell_repair', steps_dur)
        self.assertLess(steps_dur.index('vendor_sell_repair'), steps_dur.index('train_mage'))
        v_dur = next(s for s in plan_dur['steps'] if s['step'] == 'vendor_sell_repair')
        self.assertTrue(v_dur['do_repair'])

    def test_campaign_plan_injects_opportunistic_vendor_and_preserves_clean_default(self):
        # Lv46 Tanaris with 65/80 bags & 85% durability -> includes Piter before Horace
        dec_dirty = plan_next_campaign_action(
            {
                'level': 46,
                'zone_hash': HASH_ZONE_TANARIS,
                'bag_items': 65,
                'min_durability_pct': 85.0,
                'hearth_ready': True,
            },
            CampaignConfig(target_level=49),
            last_trained_level=44,
            last_mail_level=40,
            unlocked_flights=ASF_FLIGHTS,
            hearth_hub_key='theramore',
        )
        self.assertEqual(dec_dirty.action, 'town_service')
        self.assertEqual(dec_dirty.target_hub_key, 'theramore')
        dirty_steps = [s['step'] for s in dec_dirty.town_plan['steps']]
        self.assertIn('vendor_sell_repair', dirty_steps)
        self.assertIn('train_mage', dirty_steps)
        self.assertLess(dirty_steps.index('vendor_sell_repair'), dirty_steps.index('train_mage'))

        # Backward compatibility: bag_items=0, min_durability_pct=100.0 (and boundary 44 / 90.0)
        for bags, dur in ((0, 100.0), (44, 90.0)):
            with self.subTest(bags=bags, dur=dur):
                dec_clean = plan_next_campaign_action(
                    {
                        'level': 46,
                        'zone_hash': HASH_ZONE_TANARIS,
                        'bag_items': bags,
                        'min_durability_pct': dur,
                        'hearth_ready': True,
                    },
                    CampaignConfig(target_level=49),
                    last_trained_level=44,
                    last_mail_level=40,
                    unlocked_flights=ASF_FLIGHTS,
                    hearth_hub_key='theramore',
                )
                clean_steps = [s['step'] for s in dec_clean.town_plan['steps']]
                self.assertNotIn('vendor_sell_repair', clean_steps)
                self.assertIn('train_mage', clean_steps)

    def test_hub_without_vendor_never_injects_vendor_step(self):
        plan_sw = build_town_visit_plan(
            'stormwind',
            unlocked_flights=ASF_FLIGHTS,
            needs_train=True,
            bag_items=65,
            min_durability_pct=85.0,
        )
        self.assertNotIn('vendor_sell_repair', [s['step'] for s in plan_sw['steps']])


class TestGap3TheramoreInnExitGuardAndBaldrucNav(unittest.TestCase):
    @staticmethod
    def _dustwallow_state(wx: float, wy: float, wz: float = 13.86) -> dict:
        nx, ny = world_to_zone_norm(wx, wy, HASH_ZONE_DUSTWALLOW)
        return {
            'player_guid': ASF_GUID,
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 0,
            'pos_x': nx,
            'pos_y': ny,
            'pos_z': wz,
            'speed': 0.0,
            'dead': False,
            'combat': False,
            'casting': False,
            'frame': 1,
        }

    def test_maybe_exit_theramore_inn_triggers_inside_and_skips_outdoors(self):
        plaza_state = self._dustwallow_state(-3669.34, -4465.62, 12.04)
        walk_calls = []

        def fake_walk(rt, route, **kwargs):
            walk_calls.append((route, kwargs))
            return {'result': 'completed', 'final': dict(plaza_state)}

        # 1. Inside Inn near Janene -> triggers exit with nav3d=None, detour_strafe=False
        inn_state = self._dustwallow_state(-3618.83, -4464.15, 13.86)
        res_in = maybe_exit_theramore_inn(_StubRuntime(inn_state), state=inn_state, walk_fn=fake_walk)
        self.assertTrue(res_in['ok'])
        self.assertTrue(res_in['exited'])
        self.assertEqual(len(walk_calls), 1)
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        self.assertFalse(walk_calls[0][1]['detour_strafe'])
        self.assertEqual(walk_calls[0][0], tuple(THERAMORE_INN_JANENE_TO_PLAZA))

        # 2. Already outdoors in Plaza -> skips cleanly without walking
        walk_calls.clear()
        res_out = maybe_exit_theramore_inn(_StubRuntime(plaza_state), state=plaza_state, walk_fn=fake_walk)
        self.assertTrue(res_out['ok'])
        self.assertFalse(res_out['exited'])
        self.assertEqual(res_out['reason'], 'not_inside_theramore_inn')
        self.assertEqual(len(walk_calls), 0)

        # 3. Different zone (Tanaris) -> skips cleanly
        tanaris_state = {'zone_hash': HASH_ZONE_TANARIS, 'pos_x': 0.51, 'pos_y': 0.29}
        res_other = maybe_exit_theramore_inn(_StubRuntime(tanaris_state), state=tanaris_state, walk_fn=fake_walk)
        self.assertTrue(res_other['ok'])
        self.assertFalse(res_other['exited'])
        self.assertEqual(res_other['reason'], 'not_in_dustwallow')
        self.assertEqual(len(walk_calls), 0)

    def test_exec_vendor_sell_repair_exits_theramore_inn_and_skips_when_outdoors(self):
        plaza_state = self._dustwallow_state(-3669.34, -4465.62, 12.04)
        piter_state = self._dustwallow_state(-3709.658, -4513.762, 12.1)

        def run_case(start_state: dict) -> list[dict]:
            walks = []

            def fake_walk(rt, route, **kwargs):
                walks.append({'route': route, 'nav3d': kwargs.get('nav3d'), 'detour_strafe': kwargs.get('detour_strafe')})
                nxt = plaza_state if len(walks) == 1 and kwargs.get('nav3d') is None else piter_state
                rt.state.update(nxt)
                return {'result': 'completed', 'final': dict(nxt)}

            rt = _StubRuntime(start_state)
            res = exec_vendor_sell_repair(
                rt,
                merchant_key='piter',
                do_repair=True,
                walk_to_vendor=True,
                walk_route_guarded_fn=fake_walk,
                build_town_nav3d_fn=lambda **_kw: None,
                vendor_sell_junk_fn=lambda *_a, **_kw: {'ok': True, 'result': 'sold_junk', 'sold': 5},
            )
            self.assertTrue(res['ok'], res)
            return walks

        # Inside Inn -> 2 walks: inn exit (nav3d=None) then plaza -> piter
        walks_in = run_case(self._dustwallow_state(-3618.83, -4464.15, 13.86))
        self.assertEqual(len(walks_in), 2)
        self.assertIsNone(walks_in[0]['nav3d'])
        self.assertFalse(walks_in[0]['detour_strafe'])

        # Outdoors in Plaza -> 1 walk only (no inn exit)
        walks_out = run_case(plaza_state)
        self.assertEqual(len(walks_out), 1)

    def test_exec_train_mage_theramore_exits_inn_before_tower_walk_and_skips_when_outdoors(self):
        plaza_state = self._dustwallow_state(-3669.34, -4465.62, 12.04)
        tower_base_state = self._dustwallow_state(-3711.128, -4405.612, 17.57)

        def run_case(start_state: dict) -> list[dict]:
            walks = []

            def fake_walk(rt, route, **kwargs):
                walks.append({'route': route, 'nav3d': kwargs.get('nav3d'), 'detour_strafe': kwargs.get('detour_strafe')})
                nxt = plaza_state if kwargs.get('nav3d') is None and route == tuple(THERAMORE_INN_JANENE_TO_PLAZA) else tower_base_state
                rt.state.update(nxt)
                return {'result': 'completed', 'final': dict(nxt)}

            rt = _StubRuntime(start_state)
            res = exec_train_mage(
                rt,
                trainer_key='horace',
                skip_walk_in=False,
                skip_walk_out=True,
                walk_route_guarded_fn=fake_walk,
                build_town_nav3d_fn=lambda **_kw: None,
                follow_indoor_route_fn=lambda *_a, **_kw: {'ok': True, 'steps': 1},
                train_at_mage_trainer_fn=lambda *_a, **_kw: {'ok': True, 'result': 'trained', 'learned': 2},
            )
            self.assertTrue(res['ok'], res)
            return walks

        # Inside Inn -> first walk is Inn exit (`THERAMORE_INN_JANENE_TO_PLAZA`, nav3d=None)
        walks_in = run_case(self._dustwallow_state(-3618.83, -4464.15, 13.86))
        self.assertGreaterEqual(len(walks_in), 2)
        self.assertEqual(walks_in[0]['route'], tuple(THERAMORE_INN_JANENE_TO_PLAZA))
        self.assertIsNone(walks_in[0]['nav3d'])
        self.assertFalse(walks_in[0]['detour_strafe'])

        # Outdoors in Plaza -> never walks `THERAMORE_INN_JANENE_TO_PLAZA`
        walks_out = run_case(plaza_state)
        self.assertFalse(any(w['route'] == tuple(THERAMORE_INN_JANENE_TO_PLAZA) for w in walks_out))

    def test_theramore_flight_departure_exits_inn_and_skips_when_outdoors(self):
        plaza_state = self._dustwallow_state(-3669.34, -4465.62, 12.04)
        baldruc_state = self._dustwallow_state(-3828.88, -4517.51, 10.93)

        class _FakeWalkRes:
            def __init__(self, st):
                self.reached = True
                self.reason = 'arrived'
                self.state = dict(st)

        # 1. Inside Theramore Inn -> fly_to_taxi_node(..., from_node='theramore', walk_to_origin=True)
        #    invokes discover_flight_path -> maybe_exit_theramore_inn before walking to Baldruc.
        inn_state = self._dustwallow_state(-3618.83, -4464.15, 13.86)
        rt_in = _StubRuntime(inn_state)
        inn_exit_calls = []

        def fake_inn_exit(runtime, *, state=None, **_kw):
            inn_exit_calls.append(dict(state or {}))
            runtime.state.update(plaza_state)
            return {'ok': True, 'exited': True, 'reason': 'completed', 'final': dict(plaza_state)}

        with mock.patch('wowclient.town.maybe_exit_theramore_inn', side_effect=fake_inn_exit), \
             mock.patch('wowclient.town.build_town_nav3d', return_value=None), \
             mock.patch('wowclient.town.walk_to_waypoint', side_effect=lambda *a, **kw: _FakeWalkRes(baldruc_state)), \
             mock.patch('wowclient.town.unlock_flight_master', return_value={'result': 'unlocked', 'final': dict(baldruc_state)}), \
             mock.patch('wowclient.town._has_native_taxi_telemetry', return_value=False):
            # Calling fly_to_taxi_node runs discover_flight_path(..., walk_to_npc=True) first;
            # even if no taxi UI mock follows, interact receipt must show inn_exit ran and unlocked Baldruc.
            fly_rec = fly_to_taxi_node(
                rt_in,
                'gadgetzan',
                from_node='theramore',
                walk_to_origin=True,
                wait_for_arrival=False,
                allow_chat_probe=False,
            )

        self.assertEqual(len(inn_exit_calls), 1)
        self.assertTrue(
            is_inside_theramore_inn(
                zone_norm_to_world(inn_exit_calls[0]['pos_x'], inn_exit_calls[0]['pos_y'], HASH_ZONE_DUSTWALLOW)
            )
        )
        self.assertTrue(fly_rec['interact']['ok'], fly_rec['interact'])
        self.assertTrue(fly_rec['interact'].get('inn_exit', {}).get('exited'))

        # 2. Already outdoors in Plaza -> maybe_exit_theramore_inn is a no-op (never invokes walk_route_guarded)
        rt_out = _StubRuntime(plaza_state)
        with mock.patch('wowclient.recovery.walk_route_guarded') as inn_walk_mock, \
             mock.patch('wowclient.town.build_town_nav3d', return_value=None), \
             mock.patch('wowclient.town.walk_to_waypoint', side_effect=lambda *a, **kw: _FakeWalkRes(baldruc_state)), \
             mock.patch('wowclient.town.unlock_flight_master', return_value={'result': 'unlocked', 'final': dict(baldruc_state)}):
            disc_out = discover_flight_path(rt_out, 'theramore', walk_to_npc=True, close_after=False)

        self.assertTrue(disc_out['ok'], disc_out)
        inn_walk_mock.assert_not_called()
        self.assertNotIn('inn_exit', disc_out)

    def test_plan_theramore_approach_to_baldruc_from_tower_plaza_piter_pier(self):
        nav3d = build_town_nav3d(zone_hash=HASH_ZONE_DUSTWALLOW, zone='dustwallow')
        spots = {
            'tower_base': (-3711.128, -4405.612),
            'plaza': (-3669.34, -4465.62),
            'piter': (-3709.658, -4513.762),
            'piter_stuck_corner': (-3713.65, -4521.85),
            'pier': (-4004.15, -4727.99),
        }
        baldruc_xy = (-3828.88, -4517.51)
        for label, (wx, wy) in spots.items():
            with self.subTest(start=label):
                cur_norm = world_to_zone_norm(wx, wy, HASH_ZONE_DUSTWALLOW)
                wps = plan_theramore_approach_to_baldruc(cur_norm, nav3d=nav3d)
                self.assertGreaterEqual(len(wps), 2)
                end_w = zone_norm_to_world(*wps[-1], HASH_ZONE_DUSTWALLOW)
                self.assertLessEqual(math.dist(end_w, baldruc_xy), 5.5)


class TestGap4Tanaris4346EntryCorridor(unittest.TestCase):
    def test_tanaris_43_46_entry_corridor_geometry_3d_audit_and_parity_gate(self):
        prof = load_field_profile('tanaris-43-46')
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertGreaterEqual(len(prof['entry_paths']), 1)

        ep = prof['entry_paths'][0]
        self.assertEqual(ep['name'], 'tanaris_43_46_entry_corridor_v1')
        pts = ep['waypoints_world']
        self.assertGreaterEqual(len(pts), 3)

        # Continuity: Gadgetzan south gate -> safe_escape_anchor -> loop WP[2]
        self.assertLessEqual(math.dist(pts[0][:2], (-7310.0, -3765.0)), 1.0)
        route_doc = json.loads(
            (SCRIPTS_DIR / 'wowclient' / 'routes' / 'tanaris_43_46_user_new_v1.json').read_text(encoding='utf-8')
        )
        anchor = route_doc['safe_escape_anchor']['world_xyz']
        wp2 = route_doc['waypoints_world'][2]
        self.assertTrue(
            any(math.dist(p[:2], anchor[:2]) <= 1.0 for p in pts),
            f'corridor must pass through safe_escape_anchor {anchor}',
        )
        self.assertLessEqual(math.dist(pts[-1][:2], wp2[:2]), 1.0)

        # 0 .vmap / strategic exclusion hits & bidirectional slope <= 44 deg
        self.assertEqual(path_exclusion_hits(pts, 1, prof['exclusions']), [])
        val_fwd = validate_execution_path(pts, 1, prof['exclusions'], 44.0)
        val_rev = validate_execution_path(list(reversed(pts)), 1, prof['exclusions'], 44.0)
        self.assertTrue(val_fwd['ok'], val_fwd)
        self.assertTrue(val_fwd['slope_ok'], val_fwd)
        self.assertLessEqual(val_fwd['max_slope_deg'], 44.0)
        self.assertEqual(val_fwd['exclusion_hits'], 0)
        self.assertTrue(val_rev['ok'], val_rev)
        self.assertTrue(val_rev['slope_ok'], val_rev)
        self.assertLessEqual(val_rev['max_slope_deg'], 44.0)
        self.assertEqual(val_rev['exclusion_hits'], 0)

        # Real .mmap bidirectional Detour 3D reachability when host mmaps are present
        if DEFAULT_MMAPS_DIR.is_dir():
            nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=prof['exclusions'])
            for a, b in zip(pts, pts[1:]):
                fwd = nav.plan_path_world(tuple(a), tuple(b), map_id=1, max_slope_deg=44.0, epsilon_yd=1.5)
                rev = nav.plan_path_world(tuple(b), tuple(a), map_id=1, max_slope_deg=44.0, epsilon_yd=1.5)
                self.assertTrue(fwd['ok'] and fwd['slope_ok'], (a, b, fwd))
                self.assertTrue(rev['ok'] and rev['slope_ok'], (b, a, rev))

        # Parity gate pass
        bar = load_live_action_bar_config()
        gate = validate_field_session_parity(prof, action_bar=bar, turn_mode='mouse_rmb')
        self.assertTrue(gate['ok'], gate)


class TestCastHearthstoneZeroChatRealScannerContract(unittest.TestCase):
    def test_cast_hearthstone_zero_chat_uses_real_scanner_raw_xy_and_click_named_button(self):
        from wowclient.campaign_live import HEARTHSTONE_ITEM_ID, cast_hearthstone_zero_chat
        from wowclient.constants import VK_B, VK_ESCAPE

        tapped_keys: list[int] = []
        clicked_calls: list[tuple] = []

        class _FakeRt:
            def tap_key(self, vk, hold=0.05):
                tapped_keys.append(vk)

            def sleep(self, _s):
                pass

        class _FakeScanner:
            def __init__(self, _rt, **_kw):
                self._setup_calls = 0

            def setup(self):
                self._setup_calls += 1
                # First call fails while bags are closed; second succeeds after VK_B opens Backpack
                return {'ok': self._setup_calls >= 2, 'reason': 'ok' if self._setup_calls >= 2 else 'strip_hidden'}

            def read_merchant_status(self):
                return {'open_bags_mask': 1, 'bag_slots': [16, 16, 16, 16, 16]}

            def read_bag_bar_coords(self):
                return {0: (1400, 810), 1: (1360, 810)}

            def scan_bag(self, bag_idx):
                if bag_idx == 0:
                    return {
                        'frame_idx': 1,
                        'items': [
                            {'slot': 1, 'item_id': HEARTHSTONE_ITEM_ID, 'item_idx': 16, 'raw_x': 1234, 'raw_y': 678},
                        ],
                    }
                return {'frame_idx': 0, 'items': []}

        def _fake_click_named_button(rt, raw_xy, btn_name, **kw):
            clicked_calls.append((raw_xy, btn_name, kw))
            return {'ok': True, 'reason': 'clicked'}

        with mock.patch('wowclient.town.ReadOnlyLuaMerchantScanner', _FakeScanner), \
             mock.patch('wowclient.town.click_named_button', side_effect=_fake_click_named_button):
            res = cast_hearthstone_zero_chat(_FakeRt())

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'hearthstone_clicked')
        self.assertEqual(res['bag'], 0)
        self.assertEqual(res['slot'], 1)
        self.assertEqual(res['button'], 'ContainerFrame1Item16')
        self.assertEqual(len(clicked_calls), 1)
        self.assertEqual(clicked_calls[0][0], (1234, 678))
        self.assertEqual(clicked_calls[0][1], 'ContainerFrame1Item16')
        self.assertEqual(clicked_calls[0][2].get('button'), 'right')
        self.assertEqual(clicked_calls[0][2].get('coord_space'), 'raw')
        self.assertEqual(tapped_keys, [VK_B, VK_B])
        self.assertNotIn(VK_ESCAPE, tapped_keys)

    def test_read_live_snapshot_primes_fresh_frame_guard_on_real_client_runtime(self):
        from client_frame_guard import FrameGuard
        from wowclient.campaign_live import read_live_snapshot
        from wowclient.owner import ClientRuntime
        from wowclient.telemetry import TelemetryReader

        seq = [100]

        def _dec(_img):
            seq[0] += 1
            return {
                'sequence': seq[0],
                'game_ms': 1000 + seq[0] * 50,
                'player_guid': '0x000000000000000F',
                'level': 46,
                'zone_hash': 40151,
                'bag_items': 79,
                'health': 1563,
                'max_health': 1563,
                'power': 3800,
                'combat': False,
                'dead': False,
                'casting': False,
            }

        tel = TelemetryReader(
            capture=lambda: object(),
            display_check=lambda: {'ready': True},
            decode_fn=_dec,
            frame_guard=FrameGuard(),
            expected_player_guid='0x000000000000000F',
        )
        with tempfile.TemporaryDirectory() as td:
            rt = ClientRuntime(
                run_name='test_prime',
                run_dir=td,
                telemetry=tel,
                input_backend=mock.MagicMock(),
                port=None,
                restore_foreground=True,
                restore_foreground_fn=lambda: True,
                sleep=lambda _s: None,
            )
            with mock.patch('wowclient.telemetry.assert_real_frame', side_effect=lambda x: x):
                snap = read_live_snapshot(rt)
        self.assertIsNotNone(snap)
        self.assertEqual(snap['level'], 46)
        self.assertEqual(snap['zone_hash'], 40151)
        self.assertEqual(snap['bag_items'], 79)

    def test_post_theramore_town_service_flies_directly_without_bogus_swamp_walk(self):
        from client_frame_guard import FrameGuard
        from wowclient.campaign_live import LiveCampaignConfig, _execute_live_with_runtime
        from wowclient.char_progress import CharacterProgressStore
        from wowclient.owner import ClientRuntime
        from wowclient.telemetry import TelemetryReader

        world = {
            'seq': 100, 'zone_hash': 40151, 'bag_items': 79, 'level': 46,
            'pos_x': 0.55, 'pos_y': 0.52,
        }
        trace: list[str] = []

        def _dec(_img):
            world['seq'] += 1
            return {
                'sequence': world['seq'], 'game_ms': 1000 + world['seq'] * 50,
                'player_guid': '0x000000000000000F', 'level': world['level'],
                'zone_hash': world['zone_hash'], 'bag_items': world['bag_items'],
                'health': 1563, 'max_health': 1563, 'power': 3800, 'money': 10098070,
                'combat': False, 'dead': False, 'casting': False, 'speed': 0.0,
                'pos_x': world['pos_x'], 'pos_y': world['pos_y'], 'facing': 0.0,
            }

        tel = TelemetryReader(
            capture=lambda: object(),
            display_check=lambda: {'ready': True},
            decode_fn=_dec,
            frame_guard=FrameGuard(),
            expected_player_guid='0x000000000000000F',
        )
        with tempfile.TemporaryDirectory() as td:
            prog_path = Path(td) / 'char_progress_v1.json'
            store = CharacterProgressStore(path=prog_path)
            store.update(
                '0x000000000000000F',
                milestones={
                    'last_trained_level': 44,
                    'last_mail_level': 40,
                    'hearthstone_hub_key': 'theramore',
                    'unlocked_flights': ['theramore', 'gadgetzan'],
                },
                auto_save=True,
            )
            rt = ClientRuntime(
                run_name='sim_direct_flight',
                run_dir=td,
                telemetry=tel,
                input_backend=mock.MagicMock(),
                port=None,
                restore_foreground=True,
                restore_foreground_fn=lambda: True,
                sleep=lambda _s: None,
            )

            def _fake_hearth(_r):
                trace.append('hearth')
                world['zone_hash'] = 2294
                return {'ok': True, 'reason': 'hearthstone_clicked'}

            def _fake_vendor(_r, **kw):
                trace.append(f"vendor:{kw.get('merchant_key')}")
                world['bag_items'] = 25
                return {'ok': True, 'result': 'sold_junk'}

            def _fake_train(_r, **kw):
                trace.append(f"train:{kw.get('trainer_key')}")
                return {'ok': True, 'result': 'trained'}

            def _fake_fly(_r, dest, **kw):
                trace.append(f"fly:{kw.get('from_node')}->{dest}")
                world['zone_hash'] = 40151
                return {'result': 'arrival_confirmed'}

            def _fake_overland(_r, wps, **_kw):
                trace.append(f"overland:{len(wps)}")
                return {'result': 'completed'}

            def _fake_field(_r, prof, **_kw):
                trace.append(f"grind:{prof.get('name')}")
                world['level'] = 49
                return {'task_result': 'level_reached', 'patrol': {'kills_with_xp': 5, 'xp_total_gain': 1500}}

            cfg = LiveCampaignConfig(
                target_level=49,
                budget_s=6500,
                allow_zone_transition=True,
                progress_file=prog_path,
                player_guid='0x000000000000000F',
                after='none',
            )
            with mock.patch('wowclient.telemetry.assert_real_frame', side_effect=lambda x: x), \
                 mock.patch('wowclient.town_executors.exec_vendor_sell_repair', side_effect=_fake_vendor), \
                 mock.patch('wowclient.town_executors.exec_train_mage', side_effect=_fake_train), \
                 mock.patch('wowclient.town_executors.exec_sync_consumables', return_value={'ok': True, 'result': 'synced'}), \
                 mock.patch('wowclient.town_executors.exec_sync_mana_gem', return_value={'ok': True, 'result': 'ok'}), \
                 mock.patch('wowclient.town.fly_to_taxi_node', side_effect=_fake_fly), \
                 mock.patch('wowclient.campaign_live.walk_route_guarded', side_effect=_fake_overland):
                rep = _execute_live_with_runtime(
                    rt,
                    cfg,
                    progress_store=store,
                    send_hearth_fn=_fake_hearth,
                    field_session_fn=_fake_field,
                )

        self.assertTrue(rep['ok'], rep)
        self.assertEqual(
            trace,
            ['hearth', 'vendor:piter', 'train:horace', 'fly:theramore->gadgetzan', 'grind:tanaris-43-46'],
        )

    def test_build_live_town_handlers_defaults_walk_to_vendor_true(self):
        from wowclient.campaign_live import build_live_town_handlers

        captured: dict = {}

        def _fake_factory(rt, **kw):
            captured.update(kw)
            return {'vendor_sell_repair': lambda _s: {'ok': True}}

        handlers = build_live_town_handlers(
            object(),
            default_hub_key='theramore',
            town_handlers_factory=_fake_factory,
        )
        handlers['vendor_sell_repair']({'step': 'vendor_sell_repair', 'hub_key': 'theramore'})
        self.assertTrue(captured.get('walk_to_vendor'))

    def test_campaign_runner_breaks_infinite_degraded_vendor_loop(self):
        from wowclient.campaign import CampaignConfig
        from wowclient.campaign_runner import run_campaign_loop
        from wowclient.receipts import ActionReceipt, SubcheckReceipt, TerminalState

        calls = [0]

        def _degraded_vendor(_step):
            calls[0] += 1
            rec = ActionReceipt.build(
                'vendor_sell_repair',
                [SubcheckReceipt(name='vendor_sell_repair', ok=False, required=False, reason='interact_target_not_matched')],
                terminal_state=TerminalState.TASK_COMPLETED,
                reason='interact_target_not_matched',
            )
            return {'ok': True, 'result': 'interact_target_not_matched', 'receipt': rec.to_dict()}

        snap = {
            'level': 46,
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'bag_items': 78,
            'min_durability_pct': 100.0,
            'at_hub_key': 'theramore',
            'combat': False,
            'dead': False,
        }
        res = run_campaign_loop(
            lambda: dict(snap),
            cfg=CampaignConfig(target_level=49),
            town_handlers={'vendor_sell_repair': _degraded_vendor},
            unlocked_flights={'theramore', 'gadgetzan'},
            max_consecutive_failures=2,
            max_steps=10,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['terminal_state'], TerminalState.BLOCKED.value)
        self.assertIn('town_service_degraded_no_progress', res['reason'])
        self.assertEqual(calls[0], 2)

    def test_discover_flight_path_theramore_exits_citadel_and_passes_eff_walk_nav3d(self):
        from wowclient.town import discover_flight_path

        citadel_state = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 53274,
            'pos_x': 0.67515,
            'pos_y': 0.48028,
            'facing': 0.4,
            'dead': False,
            'combat': False,
        }
        courtyard_state = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 5194,
            'pos_x': 0.67168,
            'pos_y': 0.47352,
            'facing': 0.4,
            'dead': False,
            'combat': False,
        }
        baldruc_state = {
            'zone_hash': HASH_ZONE_DUSTWALLOW,
            'subzone_hash': 5194,
            'pos_x': 0.67500,
            'pos_y': 0.51300,
            'facing': 0.4,
            'dead': False,
            'combat': False,
        }
        rt = _StubRuntime(citadel_state)
        sentinel_nav = object()
        seen_navs: list[object] = []

        def _fake_cit_walk(runtime, wps, **kw):
            self.assertLessEqual(kw.get('max_step_s', 9.0), 0.5)
            self.assertFalse(kw.get('trim_start', True))
            runtime.state.update(courtyard_state)
            return {'result': 'completed', 'final': dict(courtyard_state)}

        def _fake_plan(cur_xy, *, nav3d=None, arrival_yd=3.0):
            seen_navs.append(nav3d)
            return [(baldruc_state['pos_x'], baldruc_state['pos_y'])]

        class _FakeWalkRes:
            reached = True
            reason = 'reached'
            state = baldruc_state

        with mock.patch('wowclient.recovery.walk_route_guarded', side_effect=_fake_cit_walk), \
             mock.patch('wowclient.town.build_town_nav3d', return_value=sentinel_nav), \
             mock.patch('wowclient.town.plan_theramore_approach_to_baldruc', side_effect=_fake_plan), \
             mock.patch('wowclient.town.walk_to_waypoint', return_value=_FakeWalkRes()), \
             mock.patch('wowclient.town.unlock_flight_master', return_value={'result': 'unlocked', 'final': dict(baldruc_state)}):
            rec = discover_flight_path(rt, 'theramore', walk_to_npc=True, close_after=False)

        self.assertTrue(rec['ok'], rec)
        self.assertTrue(rec.get('citadel_exit', {}).get('exited'))
        self.assertEqual(seen_navs, [sentinel_nav])


if __name__ == '__main__':
    unittest.main()
