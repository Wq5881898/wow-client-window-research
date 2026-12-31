"""Stage E1/E3 offline regression tests:
1. wpl-54-56 baked route (24-point `巡逻路线new`), VMAP coverage, `撤退路线 new` 3D nearest-rail escape, and over-water entry transit.
2. Chillwind Camp vendor (Leonard Porter) 3D return route + `max_sell_quality=3` bag-clearing policy.
3. Patrol `stall_detour` / `route_stalled` `world_pos` recording via `zone_norm_to_world`.
"""

import math
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from audit_wpl_vmap import WPL_VMAP_BOX
from wowclient.cli import build_parser
from wowclient.combat import _plan_escape_paths_3d
from wowclient.constants import (
    HASH_ZONE_WESTERN_PLAGUELANDS,
    world_to_zone_norm,
    zone_norm_to_world,
    zone_xy_ratio,
)
from wowclient.field_session import (
    FIELD_PROFILES,
    MAX_SLOPE,
    load_field_profile,
    plan_entry_path_transit,
)
from wowclient.nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator, validate_execution_path
from wowclient.patrol import PatrolConfig, run_patrol
from wowclient.recovery import walk_route_guarded
from wowclient.town import (
    CHILLWIND_CAMP_VENDOR_SPEC,
    ITEM_FLAG_BOUND,
    ITEM_FLAG_CONSUMABLE,
    ITEM_FLAG_EQUIPPED,
    ITEM_FLAG_QUEST,
    is_sellable_junk_item,
    plan_wpl_to_chillwind_vendor_route,
    vendor_sell_junk,
)


class _InstantLease:
    def __init__(self, fn, duration):
        self._fn = fn
        self.expired = self

    def wait(self, _timeout=None):
        return True

    def is_set(self):
        return True

    def __enter__(self):
        self._fn(True)
        return self

    def __exit__(self, *_exc):
        self._fn(False)


class _FakeIO:
    def capture(self, *_args, **_kwargs):
        return None


class _FakeTelemetry:
    def capture(self, *_args, **_kwargs):
        return None


class TestStageE1Wpl5456(unittest.TestCase):
    def test_e1_wpl_54_56_profile_load_validation_and_config(self):
        self.assertIn('wpl-54-56', FIELD_PROFILES)
        x0, x1, y0, y1 = WPL_VMAP_BOX
        self.assertLessEqual(x0, 1020)
        self.assertGreaterEqual(x1, 1720)
        self.assertLessEqual(y0, -2130)
        self.assertGreaterEqual(y1, -1460)

        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not vmaps_dir.exists():
            self.skipTest('local VMAP directory unavailable on this host')

        prof = load_field_profile('wpl-54-56')
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], MAX_SLOPE)
        self.assertEqual(len(prof['points']), 24)
        self.assertEqual(len(prof['escape_paths']), 1)
        self.assertEqual(prof['escape_paths'][0]['name'], '撤退路线 new')
        self.assertEqual(len(prof['escape_paths'][0]['waypoints_world']), 5)
        self.assertEqual(len(prof['entry_paths']), 1)

        # Profile knobs aligned to Stage E1 specification
        self.assertTrue(prof['dense_mob_mode'])
        self.assertTrue(prof['disable_chase'])
        self.assertTrue(prof['three_add_nova_kill_one_then_retreat'])
        self.assertTrue(prof['three_add_continue_if_healthy'])
        self.assertEqual(prof['second_mob_engage_min_hp_pct'], 50)
        self.assertEqual(prof['second_mob_engage_min_mana_pct'], 40)
        self.assertEqual(prof['slow_push_step_s'], 7.5)
        self.assertTrue(prof['skip_arrival_settle'])
        self.assertEqual(prof['target_levels'], [50, 58])
        self.assertEqual(prof['pull_delta'], 2)
        self.assertEqual(prof['ambush_delta'], 4)
        self.assertEqual(prof['target_hp'], 4600)
        self.assertTrue(prof['entry_path_passive_transit'])
        self.assertTrue(prof['entry_path_allow_water'])

        # Every entry path and escape path passes bidirectional slope & VMAP validation
        for ep in prof['entry_paths']:
            val = validate_execution_path(ep['waypoints_world'], 0, prof['exclusions'], MAX_SLOPE)
            self.assertTrue(val['ok'], (ep['name'], val))
            self.assertEqual(val['exclusion_hits'], 0, (ep['name'], val))
        for ep in prof['escape_paths']:
            val = validate_execution_path(ep['waypoints_world'], 0, prof['exclusions'], MAX_SLOPE)
            self.assertTrue(val['ok'], (ep['name'], val))
            self.assertEqual(val['exclusion_hits'], 0, (ep['name'], val))

    def test_e1_wpl_54_56_24_waypoints_and_retreat_new_nearest_rail_escape_3d(self):
        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not vmaps_dir.exists() or not DEFAULT_MMAPS_DIR.exists():
            self.skipTest('local MMAP/VMAP directories unavailable on this host')

        prof = load_field_profile('wpl-54-56')
        self.assertEqual(len(prof['world']), 24)
        nav = Detour3DNavigator(exclusions=prof['exclusions'], bypass_cache_path=None)
        results = []
        used_indices = []
        for idx, pt in enumerate(prof['world']):
            nx, ny = world_to_zone_norm(pt[0], pt[1], HASH_ZONE_WESTERN_PLAGUELANDS)
            st = dict(zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, pos_x=nx, pos_y=ny, facing=0.0)
            fn, info, _tracker = _plan_escape_paths_3d(
                st,
                nav3d=nav,
                escape_paths=prof['escape_paths'],
                timeout_s=2.0,
            )
            self.assertIsInstance(info, dict, f'WP{idx:02d} missing escape info')
            if info.get('used'):
                self.assertIsNotNone(fn, f'WP{idx:02d} used=True but heading fn is None: {info}')
                self.assertEqual(info['escape_path_name'], '撤退路线 new', f'WP{idx:02d}: {info}')
                self.assertEqual(info['exclusion_hits'], 0, f'WP{idx:02d} hit obstacle: {info}')
                self.assertLessEqual(info['max_slope_deg'], MAX_SLOPE, f'WP{idx:02d} slope too steep: {info}')
                self.assertIn(info['entry_mode'], ('on_rail', 'nav3d_lead_in'), f'WP{idx:02d}: {info}')
                used_indices.append(idx)
            else:
                self.assertIn(
                    info.get('reason'),
                    ('escape_path_entry_too_far', 'escape_path_2d_fallback_unsafe'),
                    f'WP{idx:02d} unexpected refusal: {info}',
                )
            results.append((idx, info))

        # Core patrol waypoints join `撤退路线 new` via 3D lead-in at nearest mid-rail index (no backtrack to start)
        self.assertGreaterEqual(len(used_indices), 14, f'used={used_indices}')
        self.assertTrue(results[4][1]['used'], results[4])
        self.assertEqual(results[4][1]['entry_index'], 2)
        self.assertTrue(results[16][1]['used'], results[16])
        self.assertEqual(results[16][1]['entry_index'], 0)
        self.assertTrue(results[18][1]['used'], results[18])
        self.assertEqual(results[18][1]['entry_index'], 1)

        # Direct points along `撤退路线 new` join on_rail without backtracking; terminus reports already_at_goal
        ep_pts = prof['escape_paths'][0]['waypoints_world']
        for k, pt in enumerate(ep_pts):
            nx, ny = world_to_zone_norm(pt[0], pt[1], HASH_ZONE_WESTERN_PLAGUELANDS)
            st = dict(zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, pos_x=nx, pos_y=ny, facing=0.0)
            fn, info, _tracker = _plan_escape_paths_3d(
                st,
                nav3d=nav,
                escape_paths=prof['escape_paths'],
                timeout_s=2.0,
            )
            if k < len(ep_pts) - 1:
                self.assertIsNotNone(fn, f'EP{k} failed: {info}')
                self.assertTrue(info['used'], f'EP{k}: {info}')
                self.assertEqual(info['escape_path_name'], '撤退路线 new')
                self.assertEqual(info['entry_mode'], 'on_rail')
                self.assertEqual(info['entry_index'], k)
                self.assertEqual(info['exclusion_hits'], 0)
                self.assertLessEqual(info['max_slope_deg'], MAX_SLOPE)
            else:
                self.assertEqual(info['reason'], 'already_at_goal')

    def test_e1_wpl_54_56_entry_path_transit_plan_and_water_crossing(self):
        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not vmaps_dir.exists():
            self.skipTest('local VMAP directory unavailable on this host')

        prof = load_field_profile('wpl-54-56')
        from_entry0 = plan_entry_path_transit(
            (1032.478, -1473.954),
            prof['entry_paths'],
            prof['world'],
            zone=prof['zone_hash'],
            road_recovery=prof.get('road_recovery'),
        )
        self.assertGreaterEqual(len(from_entry0), 21)

        from_chillwind = plan_entry_path_transit(
            CHILLWIND_CAMP_VENDOR_SPEC['stand_world_xyz'],
            prof['entry_paths'],
            prof['world'],
            zone=prof['zone_hash'],
            road_recovery=prof.get('road_recovery'),
        )
        self.assertGreater(len(from_chillwind), len(from_entry0))

        # Already inside patrol loop -> no entry transit needed
        from_patrol = plan_entry_path_transit(
            prof['world'][0],
            prof['entry_paths'],
            prof['world'],
            zone=prof['zone_hash'],
        )
        self.assertEqual(from_patrol, ())

        # Verify walk_route_guarded allows swimming/water crossing without false water block
        w1 = world_to_zone_norm(1240.612, -1843.933, HASH_ZONE_WESTERN_PLAGUELANDS)
        w2 = world_to_zone_norm(1277.982, -1905.287, HASH_ZONE_WESTERN_PLAGUELANDS)
        cur = [w1[0], w1[1]]
        t_now = [0.0]

        class _WaterRT:
            running = True
            io = _FakeIO()
            telemetry = _FakeTelemetry()

            def clock(self):
                return t_now[0]

            def sleep(self, dt):
                t_now[0] += dt

            def phase(self, _name):
                pass

            def send_key(self, _vk, _down):
                pass

            def read(self, **_kw):
                return dict(
                    pos_x=cur[0], pos_y=cur[1], facing=0.0, speed=4.7,
                    zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS, subzone_hash=0,
                    dead=False, combat=False, chat_open=False, game_menu=False,
                    swimming=True, in_water=True,
                    health=2400, max_health=2400, mana=3500, max_mana=3500,
                )

            def wait_ready(self, **_kw):
                return self.read()

            def multiple_attackers(self):
                return False

        rt = _WaterRT()

        def fake_walk(goal, state, **_kw):
            cur[0], cur[1] = goal[0], goal[1]
            t_now[0] += 1.0
            from wowclient.navigation import WalkResult
            return WalkResult(reached=True, reason='arrived', state=rt.read())

        with patch('wowclient.recovery.walk_to_waypoint', side_effect=fake_walk):
            rec = walk_route_guarded(
                rt,
                (w1, w2),
                cast_armor=False,
                allow_water_transit=True,
                xy_ratio=zone_xy_ratio(HASH_ZONE_WESTERN_PLAGUELANDS),
                lease_type=_InstantLease,
            )
        self.assertEqual(rec['result'], 'completed', rec)


class TestStageE1ChillwindVendorClearing(unittest.TestCase):
    def test_e1_chillwind_vendor_spec_and_3d_return_route(self):
        self.assertEqual(CHILLWIND_CAMP_VENDOR_SPEC['npc_name'], 'Leonard Porter')
        self.assertEqual(CHILLWIND_CAMP_VENDOR_SPEC['entry'], 12942)
        self.assertEqual(CHILLWIND_CAMP_VENDOR_SPEC['gossip_menu_id'], 0)
        self.assertTrue(CHILLWIND_CAMP_VENDOR_SPEC['stationary'])
        self.assertTrue(CHILLWIND_CAMP_VENDOR_SPEC['npcflag'] & 128)
        self.assertTrue(CHILLWIND_CAMP_VENDOR_SPEC['npcflag'] & 4096)

        parser = build_parser()
        args = parser.parse_args([
            'sell-junk', '--merchant', 'chillwind', '--walk-to-vendor', '--max-sell-quality', '3',
        ])
        self.assertEqual(args.merchant, 'chillwind')
        self.assertTrue(args.walk_to_vendor)
        self.assertEqual(args.max_sell_quality, 3)

        default_args = parser.parse_args(['sell-junk'])
        self.assertIsNone(default_args.max_sell_quality)
        self.assertIsNone(default_args.sell_profile)

        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not vmaps_dir.exists() or not DEFAULT_MMAPS_DIR.exists():
            self.skipTest('local MMAP/VMAP directories unavailable on this host')

        route = plan_wpl_to_chillwind_vendor_route((1098.572, -1774.724, 63.288))
        self.assertTrue(route['ok'], route)
        self.assertLessEqual(route['max_slope_deg'], MAX_SLOPE)
        end_w = route['waypoints_world'][-1]
        stand_w = CHILLWIND_CAMP_VENDOR_SPEC['stand_world_xyz']
        self.assertLessEqual(math.hypot(end_w[0] - stand_w[0], end_w[1] - stand_w[1]), 3.5)

    def test_e1_is_sellable_junk_item_max_sell_quality_3_and_hard_protections(self):
        base = dict(bag=0, slot=1, count=1, unit_sell_price=500, flags=0)
        grey = {**base, 'item_id': 3299, 'quality': 0}
        white_mat = {**base, 'item_id': 14047, 'quality': 1}
        white_bound = {**base, 'item_id': 12846, 'quality': 1, 'is_bound': True, 'flags': ITEM_FLAG_BOUND}
        white_food = {**base, 'item_id': 8952, 'quality': 1, 'is_consumable': True, 'flags': ITEM_FLAG_CONSUMABLE}
        green_boe = {**base, 'item_id': 10001, 'quality': 2}
        green_replaced = {**base, 'item_id': 10002, 'quality': 2, 'is_bound': True, 'flags': ITEM_FLAG_BOUND}
        blue_boe = {**base, 'item_id': 20001, 'quality': 3}
        blue_replaced = {**base, 'item_id': 20002, 'quality': 3, 'is_bound': True, 'flags': ITEM_FLAG_BOUND}
        epic_gear = {**base, 'item_id': 30001, 'quality': 4, 'is_bound': True, 'flags': ITEM_FLAG_BOUND}
        hearthstone = {**base, 'item_id': 6948, 'quality': 1, 'is_bound': True, 'flags': ITEM_FLAG_BOUND}
        conjured_water = {**base, 'item_id': 8079, 'quality': 1, 'is_conjured': True}
        conjured_custom = {**base, 'item_id': 99001, 'quality': 2, 'is_conjured': True}
        mana_gem = {**base, 'item_id': 8008, 'quality': 1, 'is_conjured': True}
        quest_blue = {**base, 'item_id': 12840, 'quality': 3, 'is_quest': True, 'flags': ITEM_FLAG_QUEST}
        equipped_blue = {**base, 'item_id': 20009, 'quality': 3, 'is_equipped': True, 'flags': ITEM_FLAG_EQUIPPED}

        # Default behavior: grey only (100% backward compatible)
        self.assertTrue(is_sellable_junk_item(grey)[0])
        self.assertFalse(is_sellable_junk_item(white_mat)[0])
        self.assertFalse(is_sellable_junk_item(green_boe)[0])
        self.assertFalse(is_sellable_junk_item(blue_replaced)[0])

        # Explicit max_sell_quality=3 sells grey, unbound white, green (BoE/replaced), and unequipped blue (BoE/replaced)
        self.assertEqual(is_sellable_junk_item(grey, max_sell_quality=3), (True, 'eligible_poor_junk'))
        self.assertEqual(is_sellable_junk_item(white_mat, max_sell_quality=3), (True, 'eligible_common_item'))
        self.assertEqual(is_sellable_junk_item(green_boe, max_sell_quality=3), (True, 'eligible_uncommon_boe'))
        self.assertEqual(is_sellable_junk_item(green_replaced, max_sell_quality=3), (True, 'eligible_uncommon_bound_gear'))
        self.assertEqual(is_sellable_junk_item(blue_boe, max_sell_quality=3), (True, 'eligible_rare_item'))
        self.assertEqual(is_sellable_junk_item(blue_replaced, max_sell_quality=3), (True, 'eligible_rare_bound_gear'))

        # Hard protections even at max_sell_quality=3 (or higher)
        for q in (3, 5):
            self.assertFalse(is_sellable_junk_item(epic_gear, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(hearthstone, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(conjured_water, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(conjured_custom, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(mana_gem, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(quest_blue, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(white_food, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(white_bound, max_sell_quality=q)[0])
            self.assertFalse(is_sellable_junk_item(equipped_blue, max_sell_quality=q)[0])
            self.assertFalse(
                is_sellable_junk_item(blue_replaced, max_sell_quality=q, protected_item_ids=frozenset({6948, 20002}))[0]
            )

    def test_e1_vendor_sell_junk_forwards_max_sell_quality_3_and_protects_essentials(self):
        items_bag0 = [
            dict(bag=0, slot=1, item_id=6948, quality=1, count=1, unit_sell_price=10, is_bound=True, flags=ITEM_FLAG_BOUND, item_idx=16, raw_x=100, raw_y=200),
            dict(bag=0, slot=2, item_id=8079, quality=1, count=20, unit_sell_price=5, is_conjured=True, flags=0, item_idx=15, raw_x=110, raw_y=200),
            dict(bag=0, slot=3, item_id=12840, quality=3, count=1, unit_sell_price=100, is_quest=True, flags=ITEM_FLAG_QUEST, item_idx=14, raw_x=120, raw_y=200),
            dict(bag=0, slot=4, item_id=3299, quality=0, count=2, unit_sell_price=25, flags=0, item_idx=13, raw_x=130, raw_y=200),
            dict(bag=0, slot=5, item_id=14047, quality=1, count=5, unit_sell_price=40, flags=0, item_idx=12, raw_x=140, raw_y=200),
            dict(bag=0, slot=6, item_id=10002, quality=2, count=1, unit_sell_price=800, is_bound=True, flags=ITEM_FLAG_BOUND, item_idx=11, raw_x=150, raw_y=200),
            dict(bag=0, slot=7, item_id=20002, quality=3, count=1, unit_sell_price=2500, is_bound=True, flags=ITEM_FLAG_BOUND, item_idx=10, raw_x=160, raw_y=200),
        ]
        money = [10000]
        bag_items = [len(items_bag0)]
        t_now = [0.0]

        class _FakeScanner:
            def setup(self):
                return dict(ok=True, mode='builtin_addon')

            def read_merchant_status(self):
                return dict(merchant_shown=True, bag_slots=[16, 0, 0, 0, 0], open_bags_mask=1)

            def read_bag_bar_coords(self):
                return {}

            def scan_bag(self, bag_idx):
                if bag_idx == 0:
                    return dict(frame_idx=1, close_xy=(0, 0), items=list(items_bag0), non_grey_count=6)
                return dict(frame_idx=0, close_xy=(0, 0), items=[], non_grey_count=0)

            def teardown(self):
                pass

        class _SellRT:
            running = True
            io = _FakeIO()
            telemetry = _FakeTelemetry()

            def clock(self):
                return t_now[0]

            def sleep(self, dt):
                t_now[0] += dt

            def phase(self, _name):
                pass

            def can_send_input(self):
                return True

            def move_mouse_rel(self, _dx, _dy, **_kw):
                pass

            def read(self, **_kw):
                return dict(
                    dead=False, combat=False, game_menu=False,
                    money=money[0], bag_items=bag_items[0],
                    mouse_focus_hash=0,
                )

        rt = _SellRT()
        clicked_btns = []

        def fake_aim(*_args, **_kw):
            clicked_btns.append(_kw.get('button', 'right'))
            # Credit sale delta for the current item being sold
            idx = len(clicked_btns) - 1
            sellables = [it for it in items_bag0 if it['item_id'] in (3299, 14047, 10002, 20002)]
            if idx < len(sellables):
                it = sellables[idx]
                money[0] += it['unit_sell_price'] * it['count']
                bag_items[0] -= 1
            return SimpleNamespace(ok=True, clicked=True, state=rt.read(), reason='clicked', steps=1)

        with patch('wowclient.town.aim_and_click', side_effect=fake_aim):
            rec = vendor_sell_junk(
                rt,
                already_open=True,
                do_repair=False,
                close_after=False,
                max_sell_quality=3,
                scanner=_FakeScanner(),
                lease_type=_InstantLease,
            )

        self.assertEqual(rec['result'], 'sold_junk', rec)
        self.assertEqual(rec['sell_profile'], 'max_sell_quality_3')
        sold_ids = [s['item_id'] for s in rec['sold']]
        self.assertEqual(sold_ids, [3299, 14047, 10002, 20002])
        skipped_ids = {s['item_id'] for s in rec['skipped']}
        self.assertEqual(skipped_ids, {6948, 8079, 12840})


class TestStageE1PatrolStallWorldPos(unittest.TestCase):
    def _run_stalled_patrol(self, *, route_leg_allowed):
        z = HASH_ZONE_WESTERN_PLAGUELANDS
        start_w = (1454.138, -1919.375)
        goal_w = (1474.471, -1890.506)
        start_n = world_to_zone_norm(*start_w, z)
        goal_n = world_to_zone_norm(*goal_w, z)
        t_now = [0.0]

        class _StallRT:
            running = True
            running_for_combat = True
            io = _FakeIO()
            telemetry = _FakeTelemetry()
            latest = None
            recently_killed_guids = set()

            def clock(self):
                return t_now[0]

            def sleep(self, dt):
                t_now[0] += dt

            def phase(self, _name):
                pass

            def send_key(self, _vk, _down):
                pass

            def read(self, **_kw):
                t_now[0] += 0.05
                seq = int(round(t_now[0] * 20))
                st = dict(
                    sequence=seq, game_ms=int(t_now[0] * 1000), player_guid='0x0000000000000001',
                    pos_x=start_n[0], pos_y=start_n[1], facing=0.0, speed=0.0,
                    zone_hash=z, subzone_hash=0, map_id=0,
                    dead=False, combat=False, chat_open=False, game_menu=False,
                    target_exists=False, target_dead=False, target_attackable=False,
                    target_guid=0, target_health=0, target_max_health=0, target_level=0,
                    health=2500, max_health=2500, power=3500, max_power=3500,
                    level=54, xp=0, max_xp=100000,
                    has_frost_armor=True, has_arcane_intellect=True,
                    has_water=True, has_food=True, consumables_telemetry=True,
                    eating=False, drinking=False, casting=False, moving=False,
                    bag_items=10, max_bag_slots=80,
                )
                self.latest = st
                return st

            def wait_ready(self, **_kw):
                return self.read()

            def multiple_attackers(self):
                return False

            def attacker_count(self):
                return 0

        rt = _StallRT()
        cfg = PatrolConfig(
            waypoints=(goal_n,),
            zone_hash=z,
            allowed_subzones=None,
            bounds_box=(min(start_n[0], goal_n[0]) - 0.05, max(start_n[0], goal_n[0]) + 0.05,
                        min(start_n[1], goal_n[1]) - 0.05, max(start_n[1], goal_n[1]) + 0.05),
            time_budget_s=20.0,
            max_consecutive_stalls=2,
            enable_nameplate_scan=False,
            use_consumables=False,
            enable_loot=False,
            route_leg_allowed=route_leg_allowed,
        )

        def fake_unstuck(state, **_kw):
            return dict(
                state=state,
                ok=False,
                moved=0.0,
                jump_moved=0.0,
                stage='layer2_failed',
                method='strafe',
                side='left',
                attempts=1,
                origin=[state['pos_x'], state['pos_y']],
                after_pos=[state['pos_x'], state['pos_y']],
            )

        with patch('wowclient.patrol.turn_to', return_value=(rt.read(), [])), \
             patch('wowclient.patrol.attempt_detour_unstuck', side_effect=fake_unstuck):
            summary = run_patrol(rt, cfg, lease_type=_InstantLease)
        return summary, start_w, goal_w

    def test_e1_patrol_stall_detour_and_route_stalled_record_world_pos(self):
        # 1. route_leg_allowed enabled -> records both stall_detour and route_stalled with world_pos
        s_guarded, start_w, goal_w = self._run_stalled_patrol(route_leg_allowed=lambda _a, _b: True)
        self.assertEqual(s_guarded['result'], 'route_stalled_replan_required')
        detours = [i for i in s_guarded['incidents'] if i.get('kind') == 'stall_detour']
        stalled = [i for i in s_guarded['incidents'] if i.get('kind') == 'route_stalled']
        self.assertGreaterEqual(len(detours), 1)
        self.assertEqual(len(stalled), 1)
        for inc in detours:
            self.assertIsNotNone(inc.get('world_pos'), inc)
            self.assertAlmostEqual(inc['world_pos'][0], start_w[0], delta=0.2)
            self.assertAlmostEqual(inc['world_pos'][1], start_w[1], delta=0.2)
            self.assertIsNotNone(inc.get('after_world_pos'), inc)
        rs = stalled[0]
        self.assertIsNotNone(rs.get('world_pos'), rs)
        self.assertAlmostEqual(rs['world_pos'][0], start_w[0], delta=0.2)
        self.assertAlmostEqual(rs['world_pos'][1], start_w[1], delta=0.2)
        self.assertIsNotNone(rs.get('goal_world_pos'), rs)
        self.assertAlmostEqual(rs['goal_world_pos'][0], goal_w[0], delta=0.2)
        self.assertAlmostEqual(rs['goal_world_pos'][1], goal_w[1], delta=0.2)

        # 2. route_leg_allowed=None -> records unguarded stall_detour + exhausted stall_detour with world_pos
        s_plain, start_w, _goal_w = self._run_stalled_patrol(route_leg_allowed=None)
        self.assertEqual(s_plain['result'], 'patrol_no_progress')
        plain_detours = [i for i in s_plain['incidents'] if i.get('kind') == 'stall_detour']
        self.assertGreaterEqual(len(plain_detours), 2)
        for inc in plain_detours:
            self.assertIsNotNone(inc.get('world_pos'), inc)
            self.assertAlmostEqual(inc['world_pos'][0], start_w[0], delta=0.2)
            self.assertAlmostEqual(inc['world_pos'][1], start_w[1], delta=0.2)

    def test_e1_wpl_54_56_new2_profile_empty_escape_paths_and_vmap_validation(self):
        from wowclient.field_session import march_escape_heading

        self.assertIn('wpl-54-56-new2', FIELD_PROFILES)
        self.assertIn('wpl-54-56', FIELD_PROFILES)

        # march_escape_heading safely handles fallback=None when no explicit escape anchor exists.
        st_facing = dict(pos_x=0.56, pos_y=0.53, facing=1.2, zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS)
        h_none = march_escape_heading(st_facing, (), None, HASH_ZONE_WESTERN_PLAGUELANDS)
        self.assertAlmostEqual(h_none, (1.2 + math.pi) % math.tau, places=6)

        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if not vmaps_dir.exists():
            self.skipTest('local VMAP directory unavailable on this host')

        prof = load_field_profile('wpl-54-56-new2')
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], MAX_SLOPE)
        self.assertEqual(len(prof['points']), 23)
        # Phase 4B-1 (P0-5): wpl-54-56-new2 now carries a VMAP-audited near-loop escape path & safe anchor.
        self.assertGreaterEqual(len(prof['escape_paths']), 1)
        self.assertGreaterEqual(len(prof['escape_paths'][0]['waypoints_world']), 2)
        self.assertIsNotNone(prof['escape'])
        self.assertFalse(prof['point_retreat'])
        self.assertFalse(prof['prefer_explicit_escape_anchor'])
        ex_ids = {e['id'] for e in prof['exclusions']}
        self.assertIn('wpl_vmap_77807', ex_ids)
        self.assertIn('wpl_vmap_77808', ex_ids)


if __name__ == '__main__':
    unittest.main()
