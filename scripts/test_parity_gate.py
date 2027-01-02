"""Comprehensive anti-regression unit tests for Plan B Stage 1 + Stage 2 overhaul.

Covers all 7 overhaul items:
  1. Talent build order — Lv20 Icy Veins (11th point) & JSON/inline parity
  2. Unified Action Bar baseline (HR-029) + profile-level Wand Finisher wiring
  3. Navigation, Turning (`mouse_rmb` default) & Tree-Detour stall fallthrough / downstream advance
  4. 3D Detour graveyard-fence exit concentric ring sampling (HR-021 zero 2D fallback)
  5. Wetlands Greenbelt full protections (5 exclusion boxes + dry-spine escape paths)
  6. Foreground auto-restore default (`field-session`) + HR-028 Durability/Death-Loop Circuit Breaker
  7. Pre-Flight Parity Gate (`parity_gate.validate_field_session_parity`) & `run_field_session` enforcement
"""
import copy
import json
import math
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient.constants import (
    DEFAULT_ACTION_BAR_PROFILE_PATH,
    HASH_ZONE_WETLANDS,
    KeyChord,
    VK_SHIFT,
    load_live_action_bar_config,
    load_live_wand_finisher_config,
    parse_key_spec,
    world_to_zone_norm,
    zone_norm_to_world,
)
from wowclient.field_session import (
    DurabilityDeathCircuitBreaker,
    FIELD_PROFILES,
    _find_graveyard_exit_3d_path,
    load_field_profile,
    run_field_session,
)
from wowclient.navigation import (
    _should_advance_downstream,
    follow_waypoints,
    walk_to_waypoint,
)
from wowclient.parity_gate import (
    validate_field_session_parity,
)
from wowclient.patrol import _segment_hits_exclusion_boxes
from wowclient.talents import (
    DEFAULT_TALENT_BUILD_PROFILE_PATH,
    FROST_LEVELING_TALENT_TREE,
    TalentAllocationStep,
    TalentTreePlan,
    compute_next_talent_allocations,
    load_talent_build_profile,
)
from wowclient.turning import (
    TurnController,
    _env_default_mode,
    get_active_turn_controller,
    set_active_turn_controller,
)


class _InstantLease:
    def __init__(self, send_fn, duration_s):
        self.send_fn = send_fn
        self.duration_s = duration_s
        self.expired = _InstantEvent()

    def __enter__(self):
        self.send_fn(True)
        return self

    def __exit__(self, *_a):
        self.send_fn(False)


class _InstantEvent:
    def __init__(self):
        self._polls = 0

    def wait(self, _dt=None):
        self._polls += 1
        return self._polls > 1


class TestTalentBuildOrderLv20IcyVeins(unittest.TestCase):
    def test_icy_veins_allocated_at_lv20_11th_point_and_71pt_valid(self):
        plan = load_talent_build_profile('mage_frost_dps')
        self.assertEqual(plan, FROST_LEVELING_TALENT_TREE)
        self.assertEqual(plan.validate(), 71)
        self.assertEqual(plan.total_planned_points(), 71)

        allocs_30 = compute_next_talent_allocations(current_ranks={}, level=30, plan=plan)
        self.assertEqual(len(allocs_30), 21)

        # Lv10-14 (pts 1..5): Improved Frostbolt 5/5
        self.assertEqual([a['talent_name'] for a in allocs_30[0:5]], ['Improved Frostbolt'] * 5)
        # Lv15-17 (pts 6..8): Frostbite 3/3
        self.assertEqual([a['talent_name'] for a in allocs_30[5:8]], ['Frostbite'] * 3)
        # Lv18-19 (pts 9..10): Precision 2/3 -> 10 pts unlocks row 2
        self.assertEqual([a['talent_name'] for a in allocs_30[8:10]], ['Precision'] * 2)
        # Lv20 (11th pt): Icy Veins (12472) 1/1!
        self.assertEqual(allocs_30[10]['talent_name'], 'Icy Veins')
        self.assertEqual(allocs_30[10]['to_rank'], 1)
        self.assertEqual(allocs_30[10]['expected_spell_id'], 12472)
        # Lv21 (12th pt): Precision 3/3
        self.assertEqual(allocs_30[11]['talent_name'], 'Precision')
        self.assertEqual(allocs_30[11]['to_rank'], 3)
        # Lv22-24 (pts 13..15): Piercing Ice 3/3
        self.assertEqual([a['talent_name'] for a in allocs_30[12:15]], ['Piercing Ice'] * 3)
        # Lv25-27 (pts 16..18): Permafrost 3/3
        self.assertEqual([a['talent_name'] for a in allocs_30[15:18]], ['Permafrost'] * 3)
        # Lv28-30 (pts 19..21): Ice Shards 3/3
        self.assertEqual([a['talent_name'] for a in allocs_30[18:21]], ['Ice Shards'] * 3)

        # Lv31-40 intact: Ice Barrier at Lv40 (31st pt)
        allocs_40 = compute_next_talent_allocations(current_ranks={}, level=40, plan=plan)
        self.assertEqual(len(allocs_40), 31)
        self.assertEqual(allocs_40[21]['talent_name'], 'Arctic Reach')
        self.assertEqual(allocs_40[-1]['talent_name'], 'Ice Barrier')

    def test_inline_fallback_tree_matches_json_profile(self):
        # Verify the JSON file has the exact same step order and validates cleanly
        data = json.loads(DEFAULT_TALENT_BUILD_PROFILE_PATH.read_text(encoding='utf-8'))
        steps = data['builds']['mage_frost_dps']['steps']
        names_ranks = [(s['talent_name'], s['target_rank']) for s in steps[:8]]
        self.assertEqual(
            names_ranks,
            [
                ('Improved Frostbolt', 5),
                ('Frostbite', 3),
                ('Precision', 2),
                ('Icy Veins', 1),
                ('Precision', 3),
                ('Piercing Ice', 3),
                ('Permafrost', 3),
                ('Ice Shards', 3),
            ],
        )


class TestUnifiedActionBarAndWandFinisherHR029(unittest.TestCase):
    def test_all_profiles_inherit_baseline_action_bar_without_remapping(self):
        baseline_keys = json.loads(DEFAULT_ACTION_BAR_PROFILE_PATH.read_text(encoding='utf-8'))['keys']
        for name in FIELD_PROFILES:
            prof = load_field_profile(name)
            overrides = prof.get('action_bar_overrides') or {}
            for k, v in overrides.items():
                if not k.endswith('_key'):
                    continue
                self.assertIn(
                    str(v).strip().lower(),
                    ('none', '', 'off', 'disabled'),
                    f'Profile {name} must not remap {k}={v!r} (only "none" allowed)',
                )
            bar_ov = {
                k: (parse_key_spec(v, default=None) if k.endswith('_key') else v)
                for k, v in overrides.items()
            }
            bar = load_live_action_bar_config(**bar_ov)
            for k, spec in baseline_keys.items():
                cur = getattr(bar, k, None)
                if cur is not None:
                    self.assertEqual(cur, parse_key_spec(spec), f'{name}.{k} mismatch')

    def test_level_band_spell_enabling_and_wand_finisher_config(self):
        # Pre-20 profiles disable Lv20 spells
        for name in ('elwynn-northshire-1-4', 'elwynn-fs', 'westfall-10-15', 'westfall-15-19', 'duskwood-18-21'):
            prof = load_field_profile(name)
            ov = prof.get('action_bar_overrides') or {}
            self.assertEqual(ov.get('icy_veins_key'), 'none', name)
            self.assertEqual(ov.get('blink_key'), 'none', name)
            self.assertEqual(ov.get('evocation_key'), 'none', name)
            self.assertFalse(bool(prof.get('slow_push_approach', False)), name)
            self.assertGreaterEqual(float(prof.get('slow_push_approach_step_s', 0.0)), 5.0, name)

        # Lv20+ profiles inherit Icy Veins ('4'), Blink ('-'), Evocation ('F1') and enable wand finisher
        for name in ('duskwood-21-25', 'wetlands-greenbelt', 'wetlands-25-28', 'wetlands-28-31'):
            prof = load_field_profile(name)
            ov = prof.get('action_bar_overrides') or {}
            bar_ov = {
                k: (parse_key_spec(v, default=None) if k.endswith('_key') else v)
                for k, v in ov.items()
            }
            bar = load_live_action_bar_config(**bar_ov)
            self.assertEqual(bar.icy_veins_key, parse_key_spec('4'), name)
            self.assertEqual(bar.blink_key, parse_key_spec('-'), name)
            self.assertEqual(bar.evocation_key, parse_key_spec('F1'), name)
            self.assertIsNone(bar.ice_barrier_key, name)
            self.assertTrue(prof.get('wand_finisher_enabled'), name)
            self.assertFalse(bool(prof.get('slow_push_approach', False)), name)
            self.assertGreaterEqual(float(prof.get('slow_push_approach_step_s', 0.0)), 5.0, name)

        # Lv28-31 unlocks Cone of Cold and Mana Gem keys
        prof28 = load_field_profile('wetlands-28-31')
        self.assertNotIn('cone_of_cold_key', prof28.get('action_bar_overrides') or {})
        self.assertNotIn('mana_gem_key', prof28.get('action_bar_overrides') or {})

        # load_live_wand_finisher_config supports enabled=True override while keeping Shift+1
        wf = load_live_wand_finisher_config(enabled=True)
        self.assertTrue(wf.enabled)
        self.assertEqual(wf.wand_key, 'Shift+1')
        self.assertEqual(parse_key_spec(wf.wand_key), KeyChord(ord('1'), (VK_SHIFT,)))


class TestTreeDetourFallthroughAndDownstreamAdvance(unittest.TestCase):
    def test_nav3d_thin_tree_stall_immediately_falls_through_to_attempt_detour_unstuck(self):
        # Simulate a thin tree trunk missing from mmaps: nav3d returns a sub-waypoint
        # straight into the tree, sub-walk makes zero progress (`sub_ok=False`), and
        # `walk_to_waypoint` MUST invoke `attempt_detour_unstuck` in the SAME stall iteration.
        now = [100.0]
        state = {
            'pos_x': 0.5000,
            'pos_y': 0.5000,
            'facing': 0.0,
            'speed': 0.0,
            'dead': False,
            'combat': False,
            'chat_open': False,
            'game_menu': False,
            'zone_hash': HASH_ZONE_WETLANDS,
            'sequence': 1,
            'game_ms': 1000,
        }

        def clock():
            return now[0]

        def sleep(dt):
            now[0] += float(dt)

        def read():
            state['sequence'] += 1
            state['game_ms'] += 50
            return dict(state)

        replan_calls = []

        class _ThinTreeNav3D:
            def replan_unstuck_norm(self, cur_xy, goal_xy, zone_hash):
                replan_calls.append((cur_xy, goal_xy, zone_hash))
                # Returns a path straight through the invisible thin tree trunk
                return {
                    'ok': True,
                    'reason': 'ok',
                    'max_slope_deg': 2.0,
                    'waypoints_norm': [(0.5050, 0.5000)],
                }

        detour_calls = []

        def fake_detour(cur_s, **kw):
            detour_calls.append(dict(kw))
            # Strafe clears the thin tree and lands at the goal!
            state['pos_x'] = 0.5100
            state['pos_y'] = 0.5000
            return dict(ok=True, stage='layer1_strafe', state=dict(state))

        with mock.patch('wowclient.detour.attempt_detour_unstuck', side_effect=fake_detour), \
             mock.patch('wowclient.navigation.turn_to', side_effect=lambda h, s, **kw: (dict(s, facing=h), [])):
            res = walk_to_waypoint(
                (0.5100, 0.5000),
                dict(state),
                read=read,
                send=lambda _vk, _down: None,
                allowed=lambda _s: True,
                arrival_radius=0.0005,
                max_stalls=2,
                detour_strafe=True,
                nav3d=_ThinTreeNav3D(),
                zone_hash=HASH_ZONE_WETLANDS,
                max_step_s=1.0,
                timeout=10.0,
                clock=clock,
                sleep=sleep,
                lease_type=_InstantLease,
            )

        self.assertTrue(res.reached)
        self.assertEqual(res.reason, 'arrived')
        # Replan ran ONCE, failed on the thin tree, and fell through to attempt_detour_unstuck in the SAME stall!
        self.assertEqual(len(replan_calls), 1)
        self.assertEqual(len(detour_calls), 1)
        stages = [d.get('stage') for d in res.detours]
        self.assertEqual(stages, ['detour3d', 'layer1_strafe'])
        self.assertFalse(res.detours[0]['ok'])

    def test_downstream_advance_prevents_180_backtrack_after_tree_detour(self):
        # Goal is at (0.50, 0.50), downstream is at (0.50, 0.45).
        # Player detoured around a tree and is now at (0.502, 0.492) — past goal toward downstream!
        # Even though d(cur, goal) < d(cur, downstream), turning back to goal would be ~180 deg backtrack.
        self.assertTrue(
            _should_advance_downstream(
                (0.502, 0.492),
                (0.500, 0.500),
                ((0.500, 0.450),),
                1.0,
            )
        )
        # Before reaching goal at (0.500, 0.510): both goal and downstream are ahead -> do NOT skip.
        self.assertFalse(
            _should_advance_downstream(
                (0.500, 0.510),
                (0.500, 0.500),
                ((0.500, 0.450),),
                1.0,
            )
        )

    def test_follow_waypoints_passes_downstream_goals_and_advances_index(self):
        visited = []

        def fake_walk(goal, state, **kw):
            visited.append((goal, kw.get('downstream_goals')))
            if goal == (0.50, 0.50):
                # Simulates detour landing right near wp #2 (skipping wp #1)
                return SimpleNamespace(
                    reached=True,
                    reason='detour_advanced_to_downstream',
                    state=dict(state, pos_x=0.50, pos_y=0.40),
                    steps=[],
                    first_displacement_mono=None,
                    detours=[{'advanced_downstream': True}],
                )
            return SimpleNamespace(
                reached=True,
                reason='arrived',
                state=dict(state, pos_x=goal[0], pos_y=goal[1]),
                steps=[],
                first_displacement_mono=None,
                detours=[],
            )

        wps = ((0.50, 0.50), (0.50, 0.46), (0.50, 0.40))
        st0 = {'pos_x': 0.50, 'pos_y': 0.54, 'facing': 0.0}
        with mock.patch('wowclient.navigation.walk_to_waypoint', side_effect=fake_walk):
            ok, reason, _st, _recs = follow_waypoints(
                wps,
                st0,
                read=lambda: st0,
                send=lambda _vk, _d: None,
                allowed=lambda _s: True,
                xy_ratio=1.0,
            )
        self.assertTrue(ok)
        self.assertEqual(reason, 'completed')
        # Skipped intermediate (0.50, 0.46) and jumped straight to (0.50, 0.40)!
        self.assertEqual([g for g, _ in visited], [(0.50, 0.50), (0.50, 0.40)])
        self.assertEqual(visited[0][1], ((0.50, 0.46), (0.50, 0.40)))


class TestGraveyardFenceExit3DSampling(unittest.TestCase):
    def test_fenced_graveyard_samples_ring_and_finds_low_slope_3d_path_to_corpse(self):
        zone = HASH_ZONE_WETLANDS
        # Baradin Bay fenced graveyard start (-3368, -856) -> corpse in Wetlands Greenbelt (-3531.6, -1390.4)
        start_w = (-3368.0, -856.0)
        goal_w = (-3531.6, -1390.4)
        start_n = world_to_zone_norm(*start_w, zone)
        goal_n = world_to_zone_norm(*goal_w, zone)

        # Gate opens on the 14 yd ring in the -SW direction (wx < -3375, wy < -860)
        class _FencedGraveyardNav:
            def __init__(self):
                self.plan_calls = 0

            def estimate_ground_z(self, wx, wy, map_id=0):
                # Steep wall/cliff to the east/north (wx > -3365 -> cliff Z jump +30 yd)
                if wx > -3365.0:
                    return 40.0
                return 10.0

            def plan_path_norm(self, a_n, b_n, z_hash, **kw):
                self.plan_calls += 1
                aw = zone_norm_to_world(*a_n, z_hash)
                bw = zone_norm_to_world(*b_n, z_hash)
                # Direct from fenced ghost start always fails with no_path/slope=999
                if math.hypot(aw[0] - start_w[0], aw[1] - start_w[1]) < 10.0:
                    return {'ok': False, 'slope_ok': False, 'reason': 'no_path', 'max_slope_deg': 999.0}
                # Ring exit >= 12 yd away on the flat SW side succeeds to within 20 yd of corpse!
                if aw[0] <= -3365.0 and math.hypot(bw[0] - goal_w[0], bw[1] - goal_w[1]) <= 30.0:
                    mid_n = world_to_zone_norm((aw[0] + bw[0]) * 0.5, (aw[1] + bw[1]) * 0.5, z_hash)
                    standoff_n = world_to_zone_norm(goal_w[0] + 15.0, goal_w[1] + 10.0, z_hash)
                    return {
                        'ok': True,
                        'slope_ok': True,
                        'reason': 'ok',
                        'max_slope_deg': 8.5,
                        'waypoints_norm': [a_n, mid_n, standoff_n],
                    }
                return {'ok': False, 'slope_ok': False, 'reason': 'no_path'}

        nav = _FencedGraveyardNav()
        meta = {}
        pts, why = _find_graveyard_exit_3d_path(
            start_n,
            goal_n,
            zone=zone,
            nav=nav,
            map_id=0,
            max_slope_deg=44.0,
            meta_out=meta,
        )
        self.assertEqual(why, 'ok')
        self.assertGreaterEqual(len(pts), 2)
        self.assertEqual(meta['lead_kind'], 'low_slope_z_lead_in')
        self.assertGreaterEqual(meta['radius_yd'], 14.0)
        self.assertLessEqual(meta['radius_yd'], 26.0)

    def test_fenced_graveyard_strictly_honors_hr021_no_2d_fallback_when_all_rings_blocked(self):
        zone = HASH_ZONE_WETLANDS
        start_n = world_to_zone_norm(-3368.0, -856.0, zone)
        goal_n = world_to_zone_norm(-3531.6, -1390.4, zone)

        class _ImpassableNav:
            def estimate_ground_z(self, wx, wy, map_id=0):
                # Steep 80-degree cliff in every direction around ghost start
                d = math.hypot(wx - (-3368.0), wy - (-856.0))
                return 10.0 + d * 5.0

            def plan_path_norm(self, *_a, **_kw):
                return {'ok': False, 'slope_ok': False, 'reason': 'no_path', 'max_slope_deg': 999.0}

        pts, why = _find_graveyard_exit_3d_path(
            start_n,
            goal_n,
            zone=zone,
            nav=_ImpassableNav(),
            map_id=0,
            max_slope_deg=44.0,
        )
        self.assertEqual(pts, ())
        self.assertEqual(why, 'no_graveyard_exit_3d_path')


class TestWetlandsGreenbeltProtections(unittest.TestCase):
    def test_wetlands_greenbelt_has_complete_exclusions_and_dry_spine_escape_paths(self):
        prof = load_field_profile('wetlands-greenbelt')
        self.assertTrue(prof['validation']['ok'])
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        # 5 protection boxes: west water/Menethil Bay, NW Fen Dweller pond, east ridge, north murlocs, south cliffs
        self.assertEqual(len(prof['boxes']), 5)
        self.assertGreaterEqual(len(prof['escape_paths']), 2)
        self.assertNotEqual(prof['escape_world_xy'], prof['escape_continue_world_xy'])

        zone = HASH_ZONE_WETLANDS
        # Menethil Bay western water MUST be inside an exclusion box
        west_water = world_to_zone_norm(-3550.0, -1100.0, zone)
        self.assertTrue(_segment_hits_exclusion_boxes(west_water, west_water, prof['boxes']))
        # NW Fen Dweller pond MUST be inside an exclusion box
        nw_pond = world_to_zone_norm(-3390.0, -1330.0, zone)
        self.assertTrue(_segment_hits_exclusion_boxes(nw_pond, nw_pond, prof['boxes']))
        # East Scytheclaw/Dragonmaw ridge MUST be inside an exclusion box
        east_ridge = world_to_zone_norm(-3550.0, -1750.0, zone)
        self.assertTrue(_segment_hits_exclusion_boxes(east_ridge, east_ridge, prof['boxes']))
        # Dry spine escape anchor MUST NOT hit any exclusion box
        esc_norm = prof['escape']
        esc_cont = prof['escape_continue']
        self.assertFalse(_segment_hits_exclusion_boxes(esc_norm, esc_cont, prof['boxes']))


class TestForegroundAutoRestoreAndHR028Breaker(unittest.TestCase):
    def test_cli_field_session_defaults_restore_foreground_true(self):
        from wowclient.cli import build_parser

        parser = build_parser()
        args_default = parser.parse_args(['field-session', '--profile', 'wetlands-greenbelt'])
        self.assertTrue(args_default.restore_foreground)
        self.assertFalse(args_default.no_restore_foreground)

        args_opt_out = parser.parse_args(['field-session', '--profile', 'wetlands-greenbelt', '--no-restore-foreground'])
        self.assertTrue(args_opt_out.no_restore_foreground)

    def test_owner_runtime_auto_restores_foreground_when_popup_steals_focus(self):
        import tempfile
        from wowclient.owner import ClientRuntime

        now = [100.0]
        fg_ready = [False]
        restore_calls = []

        def fake_restore():
            restore_calls.append(now[0])
            fg_ready[0] = True

        telemetry = SimpleNamespace(
            display_check=lambda: {
                'ready': fg_ready[0],
                'game': {'visible': True, 'iconic': False, 'hwnd': 123},
            },
            is_fresh=lambda: True,
            latest=None,
            last_image=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            rt = ClientRuntime(
                run_name='fg_test',
                run_dir=Path(tmp) / 'run',
                telemetry=telemetry,
                input_backend=SimpleNamespace(release_all=lambda: None),
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                restore_foreground=True,
                restore_foreground_fn=fake_restore,
            )
            self.assertTrue(rt.can_send_input())
            self.assertEqual(len(restore_calls), 1)
            self.assertTrue(
                any(a.get('kind') == 'foreground_auto_restored' for a in rt.report.get('alerts', []))
            )

    def test_hr028_circuit_breaker_death_window_and_max_health_drop(self):
        # 1) Rolling 15-min window: 1st death OK, 2nd death within 900s trips
        cb = DurabilityDeathCircuitBreaker()
        self.assertIsNone(cb.record_death(100.0))
        self.assertFalse(cb.snapshot()['tripped'])
        self.assertEqual(cb.record_death(500.0), 'death_loop_repair_required')
        snap = cb.snapshot()
        self.assertTrue(snap['tripped'])
        self.assertEqual(snap['detail']['trigger'], 'death_loop_window')
        self.assertEqual(snap['detail']['deaths_in_window'], 2)

        # 2) Deaths > 15 min apart do NOT trip
        cb_spaced = DurabilityDeathCircuitBreaker()
        self.assertIsNone(cb_spaced.record_death(100.0))
        self.assertIsNone(cb_spaced.record_death(1001.0))
        self.assertFalse(cb_spaced.snapshot()['tripped'])

        # 3) max_health >= 18% drop below session baseline (e.g. Asf 548 -> 408 = 25.5% red gear) trips
        cb_hp = DurabilityDeathCircuitBreaker()
        self.assertIsNone(cb_hp.observe_alive_state({'dead': False, 'max_health': 548}, 10.0))
        self.assertIsNone(cb_hp.observe_alive_state({'dead': False, 'max_health': 500}, 20.0))  # 8.8% < 18%
        self.assertEqual(
            cb_hp.observe_alive_state({'dead': False, 'max_health': 408}, 30.0),
            'death_loop_repair_required',
        )
        hp_snap = cb_hp.snapshot()
        self.assertEqual(hp_snap['detail']['trigger'], 'max_health_drop')
        self.assertEqual(hp_snap['detail']['baseline_max_health'], 548)
        self.assertEqual(hp_snap['detail']['current_max_health'], 408)
        self.assertGreaterEqual(hp_snap['detail']['drop_pct'], 18.0)

    def test_run_field_session_stops_cleanly_on_hr028_max_health_drop(self):
        prof = load_field_profile('wetlands-greenbelt')
        wp0 = prof['points'][0]
        now = [100.0]
        frames = [
            # Initial frame establishes baseline max_health = 548
            {
                'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
                'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
                'health': 548, 'max_health': 548, 'mana': 1000, 'max_mana': 1000,
                'chat_open': False, 'game_menu': False,
            },
            # Next frame after gear breaks: max_health = 408 (25.5% drop -> HR-028 trip!)
            {
                'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
                'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
                'health': 408, 'max_health': 408, 'mana': 1000, 'max_mana': 1000,
                'chat_open': False, 'game_menu': False,
            },
        ]
        idx = [0]

        def fake_wait_ready(**_kw):
            st = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return dict(st)

        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            wait_ready=fake_wait_ready,
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='hr028_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True
        nav.estimate_ground_z.return_value = 10.0

        def fake_patrol(_rt, _cfg, **_kw):
            return {'result': 'combat_pause', 'final': dict(frames[1])}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}}):
                rep = run_field_session(rt, prof, budget_s=120.0, after='guard', navigator=nav)
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertEqual(rep['task_result'], 'death_loop_repair_required')
        self.assertTrue(rep['durability_guard']['tripped'])
        self.assertEqual(rep['durability_guard']['detail']['trigger'], 'max_health_drop')


class TestPreFlightParityGate(unittest.TestCase):
    def test_all_production_profiles_pass_parity_gate_by_default(self):
        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            for name in FIELD_PROFILES:
                prof = load_field_profile(name)
                ov = {
                    k: (parse_key_spec(v, default=None) if k.endswith('_key') else v)
                    for k, v in (prof.get('action_bar_overrides') or {}).items()
                }
                bar = load_live_action_bar_config(**ov)
                res = validate_field_session_parity(prof, action_bar=bar)
                self.assertTrue(res['ok'], f'{name} failed parity gate: {res}')
        finally:
            set_active_turn_controller(prev_ctrl)

    def test_parity_gate_catches_all_four_regression_classes(self):
        prof = load_field_profile('wetlands-greenbelt')

        # 1) Remapped action bar key (HR-029)
        bad_remap = copy.deepcopy(prof)
        bad_remap['action_bar_overrides'] = dict(prof['action_bar_overrides'], frostbolt_key='7')
        r_remap = validate_field_session_parity(bad_remap, turn_mode='mouse_rmb')
        self.assertFalse(r_remap['ok'])
        self.assertIn('action_bar_key_remap', [e['code'] for e in r_remap['errors']])

        # 2) Lv20+ profile disabling icy_veins_key
        bad_iv = copy.deepcopy(prof)
        bad_iv['action_bar_overrides'] = dict(prof['action_bar_overrides'], icy_veins_key='none')
        r_iv = validate_field_session_parity(bad_iv, turn_mode='mouse_rmb')
        self.assertFalse(r_iv['ok'])
        self.assertIn('lv20_icy_veins_disabled', [e['code'] for e in r_iv['errors']])

        # 3) Talent plan delaying Icy Veins past Lv20
        bad_plan = TalentTreePlan(
            name='bad_delayed_iv',
            class_name='Mage',
            spec='Frost',
            description='',
            steps=(
                TalentAllocationStep('Improved Frostbolt', 5, 3),
                TalentAllocationStep('Frostbite', 3, 3),
                TalentAllocationStep('Precision', 3, 3),
                TalentAllocationStep('Icy Veins', 1, 3),
            ),
        )
        r_tal = validate_field_session_parity(prof, turn_mode='mouse_rmb', talent_plan=bad_plan)
        self.assertFalse(r_tal['ok'])
        self.assertIn('talent_plan_icy_veins_not_lv20', [e['code'] for e in r_tal['errors']])

        # 4) Turn mode regressed to keyboard (fails unless allow_keyboard_turn=True)
        r_kb = validate_field_session_parity(prof, turn_mode='keyboard')
        self.assertFalse(r_kb['ok'])
        self.assertIn('turn_mode_regressed_to_keyboard', [e['code'] for e in r_kb['errors']])
        r_kb_ok = validate_field_session_parity(prof, turn_mode='keyboard', allow_keyboard_turn=True)
        self.assertTrue(r_kb_ok['ok'])

        # 5) Coastal profile missing exclusion boxes
        bad_coast = copy.deepcopy(prof)
        bad_coast['boxes'] = ()
        bad_coast['danger_exclusion_boxes_world'] = []
        r_coast = validate_field_session_parity(bad_coast, turn_mode='mouse_rmb')
        self.assertFalse(r_coast['ok'])
        self.assertIn('coastal_profile_missing_exclusions', [e['code'] for e in r_coast['errors']])

    def test_run_field_session_enforces_parity_gate_and_wires_wand_finisher(self):
        prof = load_field_profile('wetlands-greenbelt')
        bad_prof = copy.deepcopy(prof)
        bad_prof['action_bar_overrides'] = dict(prof['action_bar_overrides'], frostbolt_key='7')

        rt = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: {},
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='parity_fail_test',
        )
        nav = mock.Mock()
        nav.available.return_value = True

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}}):
                rep = run_field_session(rt, bad_prof, budget_s=60.0, after='guard', navigator=nav)
            self.assertEqual(rep['task_result'], 'parity_gate_failed')
            self.assertFalse(rep['parity_gate']['ok'])

            # Good wetlands-greenbelt passes parity gate and wires enabled WandFinisherConfig into PatrolConfig
            captured_cfgs = []
            wp0 = prof['points'][0]
            rt_ok = SimpleNamespace(
                running=True,
                clock=lambda: 100.0,
                sleep=lambda _dt: None,
                wait_ready=lambda **_kw: {
                    'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
                    'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
                    'health': 600, 'max_health': 600, 'mana': 1000, 'max_mana': 1000,
                    'chat_open': False, 'game_menu': False,
                },
                report={},
                persist=lambda **_kw: None,
                allow_live_window_ops=False,
                run_name='parity_ok_test',
            )
            nav_ok = mock.Mock()
            nav_ok.available.return_value = True
            nav_ok.estimate_ground_z.return_value = 10.0

            def spy_patrol(_rt, cfg, **_kw):
                captured_cfgs.append(cfg)
                return {'result': 'max_laps_complete'}

            with mock.patch('wowclient.field_session.run_patrol', side_effect=spy_patrol), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}}):
                rep_ok = run_field_session(rt_ok, prof, budget_s=60.0, max_laps=1, after='guard', navigator=nav_ok)
            self.assertEqual(rep_ok['task_result'], 'max_laps_complete')
            self.assertTrue(rep_ok['parity_gate']['ok'])
            self.assertEqual(len(captured_cfgs), 1)
            self.assertIsNotNone(captured_cfgs[0].wand_finisher_config)
            self.assertTrue(captured_cfgs[0].wand_finisher_config.enabled)
            self.assertEqual(captured_cfgs[0].wand_finisher_config.wand_key, 'Shift+1')
        finally:
            set_active_turn_controller(prev_ctrl)


class TestHR030DirectionalLiveExitAndSafeAnchor(unittest.TestCase):
    def test_declarative_safe_anchors_configured_across_eastern_kingdoms_profiles(self):
        expected_profiles = (
            'elwynn-northshire-1-4',
            'elwynn-fs',
            'westfall-10-15',
            'westfall-15-19',
            'duskwood-18-21',
            'duskwood-21-25',
            'wetlands-greenbelt',
            'wetlands-25-28',
            'wetlands-28-31',
        )
        for name in expected_profiles:
            prof = load_field_profile(name)
            sa = prof.get('safe_anchor_world_xy')
            self.assertIsNotNone(sa, f'{name} missing safe_anchor_world_xy')
            self.assertEqual(len(sa), 2)
            self.assertIsNotNone(prof.get('safe_anchor'))

        wg = load_field_profile('wetlands-greenbelt')
        # Menethil Harbor NE Stone Bridge / Sentry Gate from MENETHIL_PLAZA_TO_WETLANDS_GREENBELT (0.1149, 0.5291)
        mx, my = zone_norm_to_world(0.1149, 0.5291, HASH_ZONE_WETLANDS)
        self.assertAlmostEqual(wg['safe_anchor_world_xy'][0], mx, delta=0.1)
        self.assertAlmostEqual(wg['safe_anchor_world_xy'][1], my, delta=0.1)
        ep_names = [ep['name'] for ep in wg['escape_paths']]
        self.assertNotIn('greenbelt_dry_spine_south_to_center', ep_names)
        self.assertNotIn('greenbelt_dry_spine_north_to_center', ep_names)

    def test_is_safe_live_exit_path_rejects_toxic_mob_center_and_accepts_menethil_exit(self):
        from wowclient import is_safe_live_exit_path

        prof = load_field_profile('wetlands-greenbelt')
        safe_anchor = prof['safe_anchor_world_xy']
        patrol_world = prof['world']

        # Exact asf_revive_3d_v11 regression: Asf revives on road south of Menethil Harbor
        revive_road = (-3687.01, -1317.57)
        toxic_south_to_center = [
            (-3687.01, -1317.57, 12.47),
            (-3630.78, -1349.0, 10.86),
            (-3596.05, -1384.98, 10.78),
            (-3531.55, -1390.35, 9.72),
            (-3494.9, -1442.05, 9.57),
        ]
        self.assertFalse(
            is_safe_live_exit_path(
                revive_road,
                toxic_south_to_center,
                safe_anchor_world=safe_anchor,
                patrol_world=patrol_world,
            )
        )

        # Also rejected by patrol-centroid check when safe_anchor_world is omitted
        revive_north = (-3349.64, -1489.6)
        toxic_north_to_center = [
            (-3349.64, -1489.6, 11.48),
            (-3432.33, -1423.44, 9.92),
            (-3494.9, -1442.05, 9.57),
            (-3531.55, -1390.35, 9.72),
        ]
        self.assertFalse(
            is_safe_live_exit_path(
                revive_north,
                toxic_north_to_center,
                safe_anchor_world=None,
                patrol_world=patrol_world,
            )
        )

        # Town-ward exit from greenbelt center toward Menethil highway is ACCEPTED
        safe_exit = prof['escape_paths'][0]['waypoints_world']
        self.assertTrue(
            is_safe_live_exit_path(
                (-3494.9, -1442.05),
                safe_exit,
                safe_anchor_world=safe_anchor,
                patrol_world=patrol_world,
            )
        )

        # If Asf revives ALREADY west of WP14 (closer to Menethil Harbor than WP14), even WP14 exit is REJECTED
        revive_west_highway = (-3550.0, -1200.0)
        self.assertFalse(
            is_safe_live_exit_path(
                revive_west_highway,
                safe_exit,
                safe_anchor_world=safe_anchor,
                patrol_world=patrol_world,
            )
        )

    def test_parity_gate_fails_on_escape_path_into_patrol_center_or_away_from_safe_anchor(self):
        prof = load_field_profile('wetlands-greenbelt')

        bad_south = copy.deepcopy(prof)
        bad_south['escape_paths'] = (
            {
                'name': 'greenbelt_dry_spine_south_to_center',
                'waypoints_world': (
                    (-3687.01, -1317.57, 12.47),
                    (-3494.9, -1442.05, 9.57),
                ),
            },
        )
        res_south = validate_field_session_parity(bad_south, turn_mode='mouse_rmb')
        self.assertFalse(res_south['ok'])
        codes_south = [e['code'] for e in res_south['errors']]
        self.assertIn('escape_path_away_from_safe_anchor', codes_south)
        self.assertIn('escape_path_into_patrol_center', codes_south)

        bad_north = copy.deepcopy(prof)
        bad_north['escape_paths'] = (
            {
                'name': 'greenbelt_dry_spine_north_to_center',
                'waypoints_world': (
                    (-3349.64, -1489.6, 11.48),
                    (-3531.55, -1390.35, 9.72),
                ),
            },
        )
        res_north = validate_field_session_parity(bad_north, turn_mode='mouse_rmb')
        self.assertFalse(res_north['ok'])
        self.assertIn('escape_path_into_patrol_center', [e['code'] for e in res_north['errors']])

    def test_run_field_session_rejects_inward_escape_path_and_plans_safe_anchor_exit(self):
        prof = load_field_profile('wetlands-greenbelt')
        zone = prof['zone_hash']
        # Revive on the Menethil highway west of ALL greenbelt escape_path endpoints
        revive_w = (-3550.0, -950.0)
        revive_n = world_to_zone_norm(*revive_w, zone)
        sa_w = prof['safe_anchor_world_xy']
        # Place two nearby escape_paths within 95 yd whose endpoints point back EAST into greenbelt
        prof = copy.deepcopy(prof)
        prof['escape_paths'] = (
            {
                'name': 'inward_test_path_1',
                'waypoints_world': ((-3540.0, -990.0, 8.0), (-3510.0, -1350.0, 10.0)),
            },
            {
                'name': 'inward_test_path_2',
                'waypoints_world': ((-3530.0, -1010.0, 8.0), (-3495.0, -1420.0, 10.0)),
            },
        )

        st_ghost = {
            'pos_x': revive_n[0], 'pos_y': revive_n[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': zone, 'map_id': 0, 'dead': True, 'combat': False,
            'health': 1, 'max_health': 548, 'mana': 1000, 'max_mana': 1000,
            'corpse_exists': True, 'corpse_x': revive_n[0], 'corpse_y': revive_n[1],
            'corpse_popup_state': 1, 'chat_open': False, 'game_menu': False,
        }
        rt = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(st_ghost),
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='safe_anchor_exit_test',
        )

        class _SafeAnchorNav:
            def available(self):
                return True

            def estimate_ground_z(self, _wx, _wy, map_id=0, **_kw):
                return 10.0

            def plan_path_norm(self, a_n, b_n, _z, **_kw):
                mid = ((a_n[0] + b_n[0]) * 0.5, (a_n[1] + b_n[1]) * 0.5)
                return {
                    'ok': True,
                    'slope_ok': True,
                    'reason': 'ok',
                    'max_slope_deg': 5.0,
                    'waypoints_norm': [a_n, mid, b_n],
                }

        captured = {}

        def fake_recover(_rt, **kw):
            captured.update(kw)
            return {'result': 'revived_safe'}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}}):
                rep = run_field_session(
                    rt, prof, budget_s=120.0, after='guard',
                    navigator=_SafeAnchorNav(), recovery_only=True,
                    expected_max_health=548, baseline_store_path=None,
                    enforce_parity_gate=False,
                )
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertEqual(rep['task_result'], 'recovery_completed', rep)
        self.assertGreaterEqual(len(rep['recovery'].get('rejected_escape_paths') or ()), 2)
        self.assertEqual(rep['recovery']['live_exit_safe_anchor']['mode'], 'nav3d_safe_anchor_leg')
        live_exit = captured['exit_waypoints']
        self.assertGreaterEqual(len(live_exit), 2)
        end_wx, end_wy = zone_norm_to_world(*live_exit[-1], zone)
        # Endpoint MUST be strictly closer to Menethil Harbor NE Stone Bridge than revive spot!
        self.assertLess(
            math.hypot(end_wx - sa_w[0], end_wy - sa_w[1]),
            math.hypot(revive_w[0] - sa_w[0], revive_w[1] - sa_w[1]),
        )
        # Fallback exit_heading_fn must point toward safe_anchor, NOT toward greenbelt center
        self.assertIsNone(captured['live_exit_segment_allowed'])


class TestHR028PersistentBaselineAndPreReviveGuard(unittest.TestCase):
    def test_persisted_baseline_detects_red_gear_on_ghost_frame_and_aborts_before_corpse_run(self):
        import tempfile
        from wowclient import load_char_baseline
        from wowclient.cli import build_parser

        # Verify --expected-max-health CLI argument
        parser = build_parser()
        cli_args = parser.parse_args(['field-session', '--profile', 'wetlands-greenbelt', '--expected-max-health', '548'])
        self.assertEqual(cli_args.expected_max_health, 548)

        prof = load_field_profile('wetlands-greenbelt')
        zone = prof['zone_hash']
        wp0 = prof['points'][0]
        guid = '0x00000000000000AF'

        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / 'char_baselines.json'

            # Run 1 (intact alive frame): persists Asf's intact max_health=548
            cb1 = DurabilityDeathCircuitBreaker(baseline_store_path=store_path)
            self.assertIsNone(cb1.observe_health({'dead': False, 'max_health': 548, 'player_guid': guid}, 10.0))
            self.assertEqual(load_char_baseline(guid, baseline_store_path=store_path), 548)

            # Run 2 (ghost frame with red broken gear max_health=428): trips IMMEDIATELY on ghost frame!
            cb2 = DurabilityDeathCircuitBreaker(baseline_store_path=store_path)
            trip = cb2.observe_health({'dead': True, 'max_health': 428, 'player_guid': guid}, 50.0)
            self.assertEqual(trip, 'death_loop_repair_required')
            self.assertTrue(cb2.tripped)
            self.assertTrue(cb2.snapshot()['detail']['dead'])
            # Persisted intact baseline must NOT be overwritten by broken-gear 428!
            self.assertEqual(load_char_baseline(guid, baseline_store_path=store_path), 548)

            # Full run_field_session(--recovery-only) aborts BEFORE corpse-run!
            st_ghost_broken = {
                'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
                'zone_hash': zone, 'map_id': 0, 'dead': True, 'combat': False,
                'health': 1, 'max_health': 428, 'mana': 800, 'max_mana': 1000,
                'player_guid': guid, 'corpse_exists': True,
                'corpse_x': wp0[0], 'corpse_y': wp0[1], 'corpse_popup_state': 0,
                'chat_open': False, 'game_menu': False,
            }
            rt = SimpleNamespace(
                running=True,
                clock=lambda: 200.0,
                sleep=lambda _dt: None,
                wait_ready=lambda **_kw: dict(st_ghost_broken),
                report={},
                persist=lambda **_kw: None,
                allow_live_window_ops=False,
                run_name='hr028_ghost_recovery_abort_test',
            )
            nav = mock.Mock()
            nav.available.return_value = True
            recover_mock = mock.Mock(return_value={'result': 'revived_safe'})

            prev_ctrl = get_active_turn_controller()
            set_active_turn_controller(TurnController(mode='mouse_rmb'))
            try:
                with mock.patch('wowclient.field_session.recover_corpse_and_revive', recover_mock), \
                     mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': True, 'speed': 0}}):
                    rep = run_field_session(
                        rt, prof, budget_s=120.0, after='guard',
                        navigator=nav, recovery_only=True,
                        baseline_store_path=store_path,
                    )
            finally:
                set_active_turn_controller(prev_ctrl)

            self.assertEqual(rep['task_result'], 'death_loop_repair_required')
            self.assertTrue(rep['durability_guard']['tripped'])
            self.assertEqual(recover_mock.call_count, 0, 'Must abort BEFORE initiating corpse-run!')

    def test_recover_corpse_pre_revive_guard_waits_on_repeat_corpse_and_honors_abort_fn(self):
        from wowclient.recovery import recover_corpse_and_revive

        zone = HASH_ZONE_WETLANDS
        corpse = world_to_zone_norm(-3531.55, -1390.35, zone)
        now = [100.0]
        ghost_frame = {
            'pos_x': corpse[0], 'pos_y': corpse[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': zone, 'map_id': 0, 'dead': True, 'combat': False,
            'health': 1, 'max_health': 428, 'mana': 800, 'max_mana': 1000,
            'corpse_exists': True, 'corpse_x': corpse[0], 'corpse_y': corpse[1],
            'corpse_popup_state': 1, 'chat_open': False, 'game_menu': False,
            'target_hostile': True,
        }
        phases = []
        rt = SimpleNamespace(
            running=True,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            read=lambda **_kw: dict(ghost_frame),
            phase=lambda p: phases.append(p),
            send_key=lambda *_a: None,
            latest=dict(ghost_frame),
        )

        # 1) pre_revive_abort_fn trips immediately -> NEVER calls accept_corpse_popup_servo
        accept_mock = mock.Mock(return_value={'result': 'resurrected', 'alive': dict(ghost_frame, dead=False, health=200)})
        with mock.patch('wowclient.recovery.wait_advancing_frames', return_value=([dict(ghost_frame)], None)), \
             mock.patch('wowclient.recovery.accept_corpse_popup_servo', accept_mock):
            rec_abort = recover_corpse_and_revive(
                rt,
                waypoints=(),
                exit_waypoints=(),
                expected_zone_hash=zone,
                expected_corpse=corpse,
                pre_revive_abort_fn=lambda _s: 'death_loop_repair_required',
            )
        self.assertEqual(rec_abort['result'], 'death_loop_repair_required')
        self.assertTrue(rec_abort['pre_revive_guard']['aborted'])
        self.assertEqual(accept_mock.call_count, 0)

        # 2) Same-spot repeat corpse (<=25 yd) with pre_revive_clear_wait_s waits before clicking Accept
        now[0] = 100.0
        phases.clear()
        with mock.patch('wowclient.recovery.wait_advancing_frames', return_value=([dict(ghost_frame)], None)), \
             mock.patch('wowclient.recovery.accept_corpse_popup_servo', return_value={'result': 'popup_failed'}):
            rec_wait = recover_corpse_and_revive(
                rt,
                waypoints=(),
                exit_waypoints=(),
                expected_zone_hash=zone,
                expected_corpse=corpse,
                previous_corpse=corpse,
                pre_revive_clear_wait_s=2.0,
            )
        self.assertIn('pre_revive_clear_wait', phases)
        self.assertTrue(rec_wait['pre_revive_guard']['same_spot_repeat'])
        self.assertGreaterEqual(rec_wait['pre_revive_guard']['waited_s'], 2.0)


class TestGhostModeAndWaterCrossings(unittest.TestCase):
    def test_allow_ghost_on_apply_talents_and_bind_spells_slot49_bottom_right(self):
        from wowclient.spellbook import (
            MULTI_BAR_BOTTOM_RIGHT_HASHES,
            action_bar_slot_target,
            bind_spells_to_bar,
            name_hash,
        )
        from wowclient.talents import apply_talents

        # Slot 49 -> MultiBarBottomRightButton1
        btn_name, btn_hash, btn_xy = action_bar_slot_target(49)
        self.assertEqual(btn_name, 'MultiBarBottomRightButton1')
        self.assertEqual(btn_hash, MULTI_BAR_BOTTOM_RIGHT_HASHES[1])
        self.assertEqual(len(btn_xy), 2)

        ghost_state = {
            'dead': True, 'combat': False, 'level': 20, 'health': 1, 'max_health': 548,
            'pos_x': 0.2, 'pos_y': 0.5, 'chat_open': False, 'game_menu': False,
            'mouse_focus_hash': name_hash('PlayerTalentFrameTab3'),
        }
        rt_ghost = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(ghost_state),
            read=lambda **_kw: dict(ghost_state),
            tap_key=lambda *_a, **_kw: None,
            move_mouse_rel=lambda *_a, **_kw: None,
            click_mouse=lambda *_a, **_kw: None,
            mouse_down=lambda *_a, **_kw: None,
            mouse_up=lambda *_a, **_kw: None,
            input_backend=SimpleNamespace(mouse_button=lambda *_a, **_kw: None),
            can_send_input=lambda **_kw: True,
            io=SimpleNamespace(capture=lambda *_a, **_kw: None, directory=Path('.')),
            telemetry=SimpleNamespace(capture=lambda *_a, **_kw: None),
            phase=lambda *_a: None,
            capture=lambda *_a, **_kw: None,
        )

        # Without allow_ghost, apply_talents & bind_spells_to_bar both refuse dead ghost
        res_tal_no = apply_talents(rt_ghost, level=20, max_points=1, dry_run=True, allow_ghost=False)
        self.assertEqual(res_tal_no['result'], 'dead_or_combat')
        res_tal_ok = apply_talents(rt_ghost, level=20, max_points=1, dry_run=True, allow_ghost=True)
        self.assertEqual(res_tal_ok['result'], 'dry_run_ok')

        res_bind_no = bind_spells_to_bar(rt_ghost, [{'tab': 1, 'spell_button': 1, 'slot': 49}], allow_ghost=False)
        self.assertEqual(res_bind_no['result'], 'invalid_start_state')

        fake_click = SimpleNamespace(ok=True, reason='ok', state=dict(ghost_state), final=dict(ghost_state), steps=1)
        with mock.patch('wowclient.spellbook.aim_and_click', return_value=fake_click), \
             mock.patch('wowclient.spellbook.drag_ui_to_ui', return_value=fake_click):
            res_bind_ok = bind_spells_to_bar(
                rt_ghost,
                [{'tab': 1, 'spell_button': 1, 'slot': 49}],
                allow_ghost=True,
            )
        self.assertEqual(res_bind_ok['result'], 'bound', res_bind_ok)
        self.assertEqual(res_bind_ok['bindings'][0]['dst_frame'], 'MultiBarBottomRightButton1')

    def test_wetlands_greenbelt_ghost_water_crossings_bridges_baradin_bay_island_gy(self):
        prof = load_field_profile('wetlands-greenbelt')
        zone = prof['zone_hash']
        gy_w = (-3344.2, -833.1)
        gy_n = world_to_zone_norm(*gy_w, zone)
        corpse_w = (-3531.55, -1390.35)
        corpse_n = world_to_zone_norm(*corpse_w, zone)

        st_ghost = {
            'pos_x': gy_n[0], 'pos_y': gy_n[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': zone, 'map_id': 0, 'dead': True, 'combat': False,
            'health': 1, 'max_health': 548, 'mana': 1000, 'max_mana': 1000,
            'corpse_exists': True, 'corpse_x': corpse_n[0], 'corpse_y': corpse_n[1],
            'corpse_popup_state': 0, 'chat_open': False, 'game_menu': False,
        }
        rt = SimpleNamespace(
            running=True,
            clock=lambda: 100.0,
            sleep=lambda _dt: None,
            wait_ready=lambda **_kw: dict(st_ghost),
            report={},
            persist=lambda **_kw: None,
            allow_live_window_ops=False,
            run_name='ghost_water_crossing_test',
        )

        # Island GY (-3344.2, -833.1) is separated by open water from mainland (-3380, -1050):
        # direct GY -> corpse fails, ring exit fails, island->island_shore & mainland_shore->corpse succeed!
        class _IslandWaterNav:
            def available(self):
                return True

            def estimate_ground_z(self, wx, wy, map_id=0, **_kw):
                if -1040.0 < wy < -960.0:
                    return None  # open water gap
                return 9.5

            def plan_path_norm(self, a_n, b_n, z_hash, **_kw):
                aw = zone_norm_to_world(*a_n, z_hash)
                bw = zone_norm_to_world(*b_n, z_hash)
                # Cannot plan across the open water gap (-1040 < wy < -960)
                if (aw[1] > -960.0 and bw[1] < -1040.0) or (aw[1] < -1040.0 and bw[1] > -960.0):
                    return {'ok': False, 'slope_ok': False, 'reason': 'no_path'}
                mid = ((a_n[0] + b_n[0]) * 0.5, (a_n[1] + b_n[1]) * 0.5)
                return {
                    'ok': True, 'slope_ok': True, 'reason': 'ok', 'max_slope_deg': 6.0,
                    'waypoints_norm': [a_n, mid, b_n],
                }

        captured = {}

        def fake_recover(_rt, **kw):
            captured.update(kw)
            return {'result': 'revived_safe'}

        prev_ctrl = get_active_turn_controller()
        set_active_turn_controller(TurnController(mode='mouse_rmb'))
        try:
            with mock.patch('wowclient.field_session.recover_corpse_and_revive', side_effect=fake_recover), \
                 mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}}):
                rep = run_field_session(
                    rt, prof, budget_s=120.0, after='guard',
                    navigator=_IslandWaterNav(), recovery_only=True,
                    expected_max_health=548, baseline_store_path=None,
                )
        finally:
            set_active_turn_controller(prev_ctrl)

        self.assertEqual(rep['task_result'], 'recovery_completed', rep)
        crossings = rep.get('ghost_water_crossings') or []
        self.assertEqual(len(crossings), 1)
        self.assertEqual(crossings[0]['name'], 'baradin_bay_gy_to_wetlands_mainland')
        self.assertGreaterEqual(len(captured['waypoints']), 4)


class TestTaskAOutdoorObstacleAndStallRecovery(unittest.TestCase):
    def _make_ticking_lease(self, now_ref, tick_dt=0.05):
        class _TickingLease:
            def __init__(self, send_fn, duration_s):
                self.send_fn = send_fn
                self.duration_s = float(duration_s)
                self.start_t = now_ref[0]
                self.elapsed_on_exit = 0.0
                self.expired = self

            def is_set(self):
                return (now_ref[0] - self.start_t) >= self.duration_s

            def wait(self, _dt=None):
                now_ref[0] += tick_dt
                return self.is_set()

            def __enter__(self):
                self.send_fn(True)
                return self

            def __exit__(self, *_a):
                self.elapsed_on_exit = now_ref[0] - self.start_t
                self.send_fn(False)

        return _TickingLease

    def test_mid_step_sliding_window_breaks_vk_w_early_on_wall_hit_and_respects_startup_grace(self):
        from wowclient.constants import DEFAULT_WALK_Y_RATE, ELWYNN_XY_RATIO, VK_W

        # 1) Immediate wall hit during continuous_run=True (step_s=2.5s):
        #    must break VK_W around ~0.55..0.65s instead of blind-pushing for 2.5s!
        now = [0.0]
        w_durations = []
        w_down_t = [None]
        detour_calls = []

        def send_wall(vk, down):
            if vk == VK_W:
                if down:
                    w_down_t[0] = now[0]
                elif w_down_t[0] is not None:
                    w_durations.append(now[0] - w_down_t[0])
                    w_down_t[0] = None

        st_wall = {'pos_x': 0.50, 'pos_y': 0.50, 'facing': 0.0, 'dead': False, 'combat': False, 'speed': 0.0}

        def fake_detour(state, **_kw):
            detour_calls.append(now[0])
            return {'ok': True, 'stage': 'layer1_jump', 'state': dict(state, pos_y=0.4895)}

        with mock.patch('wowclient.detour.attempt_detour_unstuck', side_effect=fake_detour):
            res_wall = walk_to_waypoint(
                (0.50, 0.49),
                dict(st_wall),
                read=lambda: dict(st_wall),
                send=send_wall,
                allowed=lambda _s: True,
                arrival_radius=0.001,
                continuous_run=True,
                max_step_s=2.5,
                timeout=10.0,
                xy_ratio=ELWYNN_XY_RATIO,
                clock=lambda: now[0],
                sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                lease_type=self._make_ticking_lease(now, tick_dt=0.05),
            )
        self.assertTrue(res_wall.reached, res_wall)
        self.assertEqual(len(detour_calls), 1)
        self.assertGreaterEqual(len(w_durations), 1)
        self.assertLess(w_durations[0], 1.0, f'Expected early VK_W break <1.0s, got {w_durations[0]:.2f}s')
        self.assertGreaterEqual(w_durations[0], 0.50)

        # 2) Mid-step wall hit AFTER running smoothly for 1.0s:
        #    cumulative moved > min_step_move, yet sliding window catches stop at ~1.45s
        #    and STILL triggers detour immediately via mid_step_stalled!
        now2 = [0.0]
        pos2 = [0.50, 0.50]
        w_dur2 = []
        w_down2 = [None]
        detour_calls2 = []

        def read_mid_hit():
            if w_down2[0] is not None and (now2[0] - w_down2[0]) <= 1.0:
                pos2[1] = 0.50 - (now2[0] - w_down2[0]) * DEFAULT_WALK_Y_RATE
            return {'pos_x': pos2[0], 'pos_y': pos2[1], 'facing': 0.0, 'dead': False, 'combat': False, 'speed': 7.0}

        def send_mid_hit(vk, down):
            if vk == VK_W:
                if down:
                    w_down2[0] = now2[0]
                elif w_down2[0] is not None:
                    w_dur2.append(now2[0] - w_down2[0])
                    w_down2[0] = None

        def fake_detour2(state, **_kw):
            detour_calls2.append(now2[0])
            return {'ok': True, 'stage': 'layer2_detour', 'state': dict(state, pos_y=0.4795)}

        with mock.patch('wowclient.detour.attempt_detour_unstuck', side_effect=fake_detour2):
            res_mid = walk_to_waypoint(
                (0.50, 0.48),
                {'pos_x': 0.50, 'pos_y': 0.50, 'facing': 0.0, 'dead': False, 'combat': False, 'speed': 0.0},
                read=read_mid_hit,
                send=send_mid_hit,
                allowed=lambda _s: True,
                arrival_radius=0.001,
                continuous_run=True,
                max_step_s=2.5,
                timeout=10.0,
                xy_ratio=ELWYNN_XY_RATIO,
                clock=lambda: now2[0],
                sleep=lambda dt: now2.__setitem__(0, now2[0] + dt),
                lease_type=self._make_ticking_lease(now2, tick_dt=0.05),
            )
        self.assertTrue(res_mid.reached, res_mid)
        self.assertEqual(len(detour_calls2), 1)
        self.assertLess(w_dur2[0], 1.8, f'Expected mid-step early break <1.8s, got {w_dur2[0]:.2f}s')
        self.assertGreaterEqual(w_dur2[0], 1.35)

        # 3) Normal startup acceleration grace (zero motion during initial 0.00..0.30s from rest,
        #    normal speed thereafter): must NOT false-trigger stall or detour!
        now3 = [0.0]
        pos3 = [0.50, 0.50]
        w_down3 = [False]
        last_t3 = [0.0]

        def read_grace():
            if w_down3[0] and now3[0] > last_t3[0]:
                # No displacement during initial 0.00..0.30s acceleration window
                t_eff_start = max(last_t3[0], 0.30)
                if now3[0] > t_eff_start:
                    pos3[1] -= (now3[0] - t_eff_start) * DEFAULT_WALK_Y_RATE
            last_t3[0] = now3[0]
            return {'pos_x': pos3[0], 'pos_y': pos3[1], 'facing': 0.0, 'dead': False, 'combat': False, 'speed': 7.0}

        def send_grace(vk, down):
            if vk == VK_W:
                w_down3[0] = bool(down)
                last_t3[0] = now3[0]

        res_grace = walk_to_waypoint(
            (0.50, 0.4955),
            {'pos_x': 0.50, 'pos_y': 0.50, 'facing': 0.0, 'dead': False, 'combat': False, 'speed': 0.0},
            read=read_grace,
            send=send_grace,
            allowed=lambda _s: True,
            arrival_radius=0.0005,
            continuous_run=True,
            max_step_s=2.5,
            timeout=10.0,
            xy_ratio=ELWYNN_XY_RATIO,
            clock=lambda: now3[0],
            sleep=lambda dt: now3.__setitem__(0, now3[0] + dt),
            lease_type=self._make_ticking_lease(now3, tick_dt=0.05),
        )
        self.assertTrue(res_grace.reached, res_grace)
        self.assertEqual(res_grace.detours, [])

    def test_diagonal_wall_scrape_triggers_proportional_stall_and_detour3d_to_layer123_chain(self):
        from wowclient.constants import ELWYNN_XY_RATIO, VK_W
        import wowclient.navigation as nav_mod

        # Reproduce diagonal wall-scrape with continuous_run=True (step_s=2.5s):
        # moved=0.00070 (> old 0.00035 cap) and goal_progress=0.00040 (> old 0.00020 cap),
        # which previously escaped stalled_step completely!
        pos = [0.5000, 0.5000]
        facing = [0.0]
        scrape_count = [0]
        detour3d_calls = []
        sub_max_steps = []
        layer123_calls = []

        class _BlockedNav3D:
            def replan_unstuck_norm(self, cur, goal, _zh):
                detour3d_calls.append((cur, goal))
                # Return a detour3d sub-waypoint that is still blocked by a thin pillar/tree
                return dict(ok=True, reason='detour3d_replan', max_slope_deg=12.0, waypoints_norm=[(0.5000, 0.4950)])

        def read():
            return {
                'pos_x': pos[0], 'pos_y': pos[1], 'facing': facing[0],
                'dead': False, 'combat': False, 'speed': 7.0, 'game_ms': 1000,
            }

        def send(vk, down):
            if vk == VK_W and down:
                scrape_count[0] += 1
                if scrape_count[0] == 1:
                    # Diagonal wall scrape: 0.00040 toward goal + 0.00038 lateral (~0.00070 total world_dist)
                    pos[0] += 0.00038
                    pos[1] -= 0.00040

        def fake_turn(goal_facing, _state, **_kw):
            facing[0] = goal_facing % math.tau
            return facing[0], []

        orig_walk = nav_mod.walk_to_waypoint

        def spy_walk(goal, state, **kw):
            if kw.get('nav3d') is None and kw.get('detour_strafe') is False:
                sub_max_steps.append(kw.get('max_step_s'))
            return orig_walk(goal, state, **kw)

        def fake_unstuck(state, **kw):
            layer123_calls.append(dict(preferred_side=kw.get('preferred_side'), wide_detour=kw.get('wide_detour')))
            pos[0] = 0.5000
            pos[1] = 0.4895
            return {'ok': True, 'stage': 'layer2_detour', 'state': read()}

        with mock.patch('wowclient.navigation.walk_to_waypoint', side_effect=spy_walk), \
             mock.patch('wowclient.navigation.turn_to', side_effect=fake_turn), \
             mock.patch('wowclient.detour.attempt_detour_unstuck', side_effect=fake_unstuck):
            res = orig_walk(
                (0.5000, 0.4900),
                read(),
                read=read,
                send=send,
                allowed=lambda _s: True,
                arrival_radius=0.001,
                continuous_run=True,
                detour_strafe=True,
                nav3d=_BlockedNav3D(),
                max_step_s=2.5,
                timeout=15.0,
                xy_ratio=ELWYNN_XY_RATIO,
                clock=lambda: 100.0,
                sleep=lambda _dt: None,
                lease_type=_InstantLease,
            )

        self.assertTrue(res.reached, res)
        self.assertEqual(len(detour3d_calls), 1)
        self.assertEqual(len(layer123_calls), 1)
        self.assertEqual([d['stage'] for d in res.detours], ['detour3d', 'layer2_detour'])
        self.assertFalse(res.detours[0]['ok'])
        self.assertTrue(res.detours[1]['ok'])
        self.assertTrue(sub_max_steps, 'Expected detour3d sub-waypoint walk_to_waypoint call')
        self.assertLessEqual(sub_max_steps[0], 0.85, f'detour3d sub-waypoint max_step_s too large: {sub_max_steps[0]}')

    def test_cmd_walk_wetlands_transit_enables_detour_strafe_while_indoor_and_ironforge_disable_it(self):
        from wowclient.cli import build_parser, cmd_walk
        from wowclient.constants import HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_IRONFORGE, HASH_ZONE_WETLANDS
        from wowclient.navigation import (
            IRONFORGE_FM_TO_TRAINER,
            MENETHIL_FLIGHT_MASTER_TO_GREENBELT,
        )

        parser = build_parser()

        def run_case(route_name, start_xy, zone_hash):
            captured_kw = {}
            st = {
                'pos_x': start_xy[0], 'pos_y': start_xy[1], 'facing': 0.0,
                'map_id': 0, 'zone_hash': zone_hash, 'dead': False, 'combat': False,
            }
            fake_rt = mock.MagicMock()
            fake_rt.__enter__.return_value = fake_rt
            fake_rt.__exit__.return_value = False
            fake_rt.report = {}
            fake_rt.wait_ready.return_value = dict(st)

            def fake_walk(_rt, _pts, **kw):
                captured_kw.update(kw)
                return {'result': 'completed', 'final': dict(st)}

            args = parser.parse_args(['walk', '--route', route_name])
            with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
                 mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
                 mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
                 mock.patch('wowclient.cli._emit'):
                rc = cmd_walk(args)
            self.assertEqual(rc, 0)
            return captured_kw

        kw_wet = run_case('menethil-greenbelt', MENETHIL_FLIGHT_MASTER_TO_GREENBELT[0], HASH_ZONE_WETLANDS)
        self.assertTrue(kw_wet['detour_strafe'], 'wetlands_transit outdoor road must enable detour_strafe')

        kw_wet_e = run_case('menethil-greenbelt-east-approach', (0.189746, 0.488762), HASH_ZONE_WETLANDS)
        self.assertTrue(kw_wet_e['detour_strafe'], 'menethil-greenbelt-east-approach must enable detour_strafe')

        kw_indoor = run_case('goldshire-trainer', (0.43, 0.65), HASH_ZONE_ELWYNN_FOREST)
        self.assertFalse(kw_indoor['detour_strafe'], 'indoor route must keep detour_strafe=False')

        kw_if = run_case('ironforge-fm-to-trainer', IRONFORGE_FM_TO_TRAINER[0], HASH_ZONE_IRONFORGE)
        self.assertFalse(kw_if['detour_strafe'], 'ironforge narrow street must keep detour_strafe=False')


class TestTaskBLiveCharacterParityAndBootstrapCli(unittest.TestCase):
    def test_validate_live_character_parity_all_checks_and_boundaries(self):
        from wowclient.parity_gate import validate_live_character_parity

        # 1) Clean Lv24 live telemetry (15-bit spell_bits subset): passes with zero errors/warnings
        good_live = {
            'level': 24,
            'max_health': 548,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'extra_buff_telemetry': True,
            'has_unspent_talents': False,
            'spell_bits': 0x07FF,
            'known_spells': (116, 122, 133, 168, 2136, 1459, 1953, 12472, 12051),
        }
        res_ok = validate_live_character_parity(good_live, profile_name='wetlands-greenbelt', expected_max_health=548)
        self.assertTrue(res_ok['ok'], res_ok)
        self.assertEqual(res_ok['errors'], [])
        self.assertEqual(res_ok['warnings'], [])
        self.assertEqual(res_ok['checks']['core_spells']['spells']['mana_shield']['reason'], 'not_in_spell_bits_mask')

        # 2) Catch (a) enemy nameplates OFF, (b) unspent talents, (c) Lv20+ missing Icy Veins,
        #    (d) HR-028 red gear >=18% max_health drop, (e) missing Armor + AI + Mana Shield
        bad_full = {
            'level': 24,
            'max_health': 408,  # 25.5% drop vs 548
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': False,
            'extra_buff_telemetry': True,
            'has_unspent_talents': True,
            'known_spells': (116, 133),  # explicit full snapshot (no spell_bits key)
        }
        res_bad = validate_live_character_parity(bad_full, profile_name='wetlands-greenbelt', expected_max_health=548)
        self.assertFalse(res_bad['ok'])
        err_codes = {e['code'] for e in res_bad['errors']}
        warn_codes = {w['code'] for w in res_bad['warnings']}
        self.assertEqual(
            err_codes,
            {'enemy_nameplates_off', 'unspent_talents', 'missing_icy_veins', 'hr028_max_health_drop', 'missing_core_armor_spell'},
        )
        self.assertEqual(warn_codes, {'missing_arcane_intellect', 'missing_mana_shield'})

        # 3) Low-level (Lv3) character with only Fireball + Frost Armor: no false positives!
        low_lv = {
            'level': 3,
            'max_health': 90,
            'nameplate_cvar_telemetry': False,
            'enemy_nameplates_on': None,
            'known_spells': (133, 168),
        }
        res_low = validate_live_character_parity(low_lv, expected_max_health=90)
        self.assertTrue(res_low['ok'], res_low)
        self.assertEqual(res_low['warnings'], [])
        self.assertEqual(res_low['checks']['icy_veins']['status'], 'skipped')
        self.assertEqual(res_low['checks']['core_spells']['spells']['arcane_intellect']['status'], 'skipped')
        self.assertEqual(res_low['checks']['core_spells']['spells']['mana_shield']['status'], 'skipped')

        # 4) Higher-rank armor (Ice Armor 7302) + Mana Shield (1463) + yellow-gear warning (12.4% drop)
        high_lv = {
            'level': 36,
            'max_health': 480,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'has_unspent_talents': False,
            'known_spells': (7302, 1459, 1463, 12472),
        }
        res_hi = validate_live_character_parity(high_lv, expected_max_health=548)
        self.assertTrue(res_hi['ok'], res_hi)
        self.assertEqual([w['code'] for w in res_hi['warnings']], ['durability_max_health_degraded'])

        # 5) Lv19 missing Icy Veins is NOT an error yet
        lv19 = {
            'level': 19,
            'spell_bits': 0x00FF,
            'known_spells': (116, 133, 168, 1459),
            'has_unspent_talents': False,
        }
        res_19 = validate_live_character_parity(lv19)
        self.assertTrue(res_19['ok'], res_19)

    def test_field_session_records_live_char_parity_without_blocking_nonfatal_warnings(self):
        prof = load_field_profile('wetlands-greenbelt')
        wp0 = prof['points'][0]

        def _run_with_frame(frame):
            rt = SimpleNamespace(
                running=True,
                clock=lambda: 100.0,
                sleep=lambda _dt: None,
                wait_ready=lambda **_kw: dict(frame),
                report={},
                persist=lambda **_kw: None,
                allow_live_window_ops=False,
                run_name='live_parity_report_test',
            )
            nav = mock.Mock()
            nav.available.return_value = True
            nav.estimate_ground_z.return_value = 10.0
            patrol_called = [0]

            def fake_patrol(_rt, _cfg, **_kw):
                patrol_called[0] += 1
                return {'result': 'completed', 'final': dict(frame)}

            prev_ctrl = get_active_turn_controller()
            set_active_turn_controller(TurnController(mode='mouse_rmb'))
            try:
                with mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
                     mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'guard_completed', 'final': {'combat': False, 'dead': False, 'speed': 0}}):
                    rep = run_field_session(
                        rt, prof, budget_s=120.0, max_laps=1, after='guard',
                        navigator=nav, expected_max_health=548, baseline_store_path=None,
                    )
            finally:
                set_active_turn_controller(prev_ctrl)
            return rep, patrol_called[0]

        # 1) Non-fatal warnings only (e.g. ~12.4% durability health dip): must NOT block grinding
        warn_frame = {
            'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
            'level': 24, 'health': 480, 'max_health': 480, 'mana': 1000, 'max_mana': 1000,
            'nameplate_cvar_telemetry': True, 'enemy_nameplates_on': True,
            'extra_buff_telemetry': True, 'has_unspent_talents': False,
            'spell_bits': 0x00FF,
            'known_spells': (116, 122, 133, 168, 1459, 1463, 1953, 2136, 7302, 12051, 12472),
            'chat_open': False, 'game_menu': False,
        }
        rep_warn, patrol_warn = _run_with_frame(warn_frame)
        self.assertEqual(patrol_warn, 1, 'Warnings-only live_char_parity must not block grinding')
        self.assertIsNotNone(rep_warn.get('live_char_parity'))
        self.assertTrue(rep_warn['live_char_parity']['ok'], rep_warn['live_char_parity'])
        warn_codes = {w['code'] for w in rep_warn['live_char_parity']['warnings']}
        self.assertIn('durability_max_health_degraded', warn_codes)

        # 2) P0 hard parity errors while OOC & alive: must Fail-Fast with live_char_parity_failed
        err_frame = {
            'pos_x': wp0[0], 'pos_y': wp0[1], 'facing': 0.0, 'speed': 0.0,
            'zone_hash': prof['zone_hash'], 'map_id': 0, 'dead': False, 'combat': False,
            'level': 24, 'health': 548, 'max_health': 548, 'mana': 1000, 'max_mana': 1000,
            'nameplate_cvar_telemetry': True, 'enemy_nameplates_on': False,
            'extra_buff_telemetry': True, 'has_unspent_talents': True,
            'spell_bits': 0x00FF, 'known_spells': (116, 133, 168, 1459),
            'chat_open': False, 'game_menu': False,
        }
        rep_err, patrol_err = _run_with_frame(err_frame)
        self.assertEqual(patrol_err, 0, 'P0 live_char_parity errors must Fail-Fast before patrol when OOC & alive')
        self.assertEqual(rep_err.get('task_result'), 'live_char_parity_failed')
        self.assertIsNotNone(rep_err.get('live_char_parity'))
        self.assertFalse(rep_err['live_char_parity']['ok'])
        codes = {e['code'] for e in rep_err['live_char_parity']['errors']}
        self.assertIn('enemy_nameplates_off', codes)
        self.assertIn('unspent_talents', codes)
        self.assertIn('missing_icy_veins', codes)

    def test_bootstrap_char_cli_parser_and_offline_dry_run(self):
        from wowclient.cli import build_parser, cmd_bootstrap_char

        parser = build_parser()
        args = parser.parse_args([
            'bootstrap-char',
            '--dry-run',
            '--offline-level', '20',
            '--profile', 'wetlands-greenbelt',
            '--bind', '3:2:4',
            '--bind', '1:1:49',
            '--expected-max-health', '548',
        ])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.offline_level, 20)
        self.assertEqual(args.camera_view, 2)
        self.assertEqual(args.bind, ['3:2:4', '1:1:49'])

        emitted = []
        with mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_bootstrap_char(args)
        self.assertEqual(rc, 0)
        self.assertEqual(len(emitted), 1)
        out = emitted[0]
        self.assertEqual(out['result'], 'dry_run_ok')
        self.assertTrue(out['offline'])
        self.assertIn('/run SetActionBarToggles(1,1,1,1)', out['steps']['multi_bars']['commands'])
        self.assertIn('/run SetView(2)', out['steps']['multi_bars']['commands'])
        self.assertEqual(out['steps']['talents']['planned_count'], 11)
        self.assertEqual(out['steps']['talents']['planned'][10]['talent_name'], 'Icy Veins')
        self.assertEqual([b['slot'] for b in out['steps']['bind_spells']['bindings']], [4, 49])

    def test_bootstrap_char_live_orchestration_reuses_all_primitives_and_audits_parity(self):
        from wowclient.cli import build_parser, cmd_bootstrap_char
        from wowclient.constants import VK_V

        parser = build_parser()
        now = [100.0]
        live_state = {
            'player_guid': 0xBEEF,
            'level': 20,
            'max_health': 548,
            'health': 548,
            'dead': False,
            'combat': False,
            'chat_open': False,
            'game_menu': False,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': False,
            'extra_buff_telemetry': True,
            'has_unspent_talents': True,
            'spell_bits': 0x01FF,
            'known_spells': (116, 122, 133, 168, 2136, 1459, 1953),
        }
        call_order = []
        v_taps = []

        def fake_tap(vk, **_kw):
            v_taps.append(vk)
            if vk == VK_V:
                call_order.append('nameplates_v')
                live_state['enemy_nameplates_on'] = True

        fake_rt = mock.MagicMock()
        fake_rt.__enter__.return_value = fake_rt
        fake_rt.__exit__.return_value = False
        fake_rt.running = True
        fake_rt.report = {}
        fake_rt.clock = lambda: now[0]
        fake_rt.sleep = lambda dt: now.__setitem__(0, now[0] + dt)
        fake_rt.wait_ready = lambda **_kw: dict(live_state)
        fake_rt.read = lambda **_kw: dict(live_state)
        fake_rt.tap_key = fake_tap

        chat_cmds = []

        def fake_chat(_rt, cmd, **_kw):
            if not chat_cmds:
                call_order.append('multi_bars')
            chat_cmds.append(cmd)
            return {'ok': True, 'cmd': cmd}

        def fake_apply_talents(_rt, **_kw):
            call_order.append('talents')
            live_state['has_unspent_talents'] = False
            live_state['known_spells'] = tuple(list(live_state['known_spells']) + [12472])
            return {'result': 'applied', 'applied_count': 1}

        def fake_bind(_rt, bindings, **_kw):
            call_order.append('bind_spells')
            return {'result': 'bound', 'bindings': list(bindings)}

        baseline_saved = []

        def fake_save_baseline(guid, hp, **_kw):
            call_order.append('baseline')
            baseline_saved.append((guid, hp))
            return True

        emitted = []
        args = parser.parse_args([
            'bootstrap-char',
            '--profile', 'wetlands-greenbelt',
            '--bind', '1:4:66',
            '--bind', '1:1:49',
        ])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.town.send_chat_command', side_effect=fake_chat), \
             mock.patch('wowclient.telemetry.wait_advancing_frames', return_value=([], None)), \
             mock.patch('wowclient.cli.apply_talents', side_effect=fake_apply_talents), \
             mock.patch('wowclient.cli.bind_spells_to_bar', side_effect=fake_bind), \
             mock.patch('wowclient.cli.save_char_baseline', side_effect=fake_save_baseline), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_bootstrap_char(args)

        self.assertEqual(rc, 0, emitted)
        self.assertEqual(call_order, ['multi_bars', 'nameplates_v', 'talents', 'bind_spells', 'baseline'])
        self.assertIn('/run SetActionBarToggles(1,1,1,1)', chat_cmds)
        self.assertIn('/run SetView(2)', chat_cmds)
        self.assertIn('/reload', chat_cmds)
        self.assertEqual(v_taps, [VK_V])
        self.assertEqual(baseline_saved, [(0xBEEF, 548)])
        out = emitted[0]
        self.assertEqual(out['result'], 'bootstrapped')
        self.assertTrue(out['live_char_parity']['ok'], out['live_char_parity'])

        # Skip flags cleanly bypass multi-bars / talents / binds
        emitted2 = []
        args_skip = parser.parse_args([
            'bootstrap-char',
            '--skip-multi-bars',
            '--skip-talents',
            '--skip-binds',
            '--skip-baseline',
        ])
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted2.append(payload)):
            rc2 = cmd_bootstrap_char(args_skip)
        self.assertEqual(rc2, 0, emitted2)
        self.assertEqual(emitted2[0]['steps']['multi_bars']['result'], 'skipped')
        self.assertEqual(emitted2[0]['steps']['talents']['result'], 'skipped')
        self.assertEqual(emitted2[0]['steps']['bind_spells']['result'], 'skipped')
        self.assertEqual(emitted2[0]['steps']['baseline']['result'], 'skipped')
        self.assertEqual(emitted2[0]['steps']['nameplates']['result'], 'already_on')


class TestCanonicalHearthAndGoldshireResume(unittest.TestCase):
    def test_cli_hearth_subcommand_dispatches_guarded_hearthstone(self):
        from wowclient.cli import build_parser, cmd_hearth
        from wowclient.constants import HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_WETLANDS

        parser = build_parser()
        args = parser.parse_args([
            '--after', 'guard',
            'hearth',
            '--dest-zone', 'elwynn',
            '--escape-zone', 'wetlands',
            '--max-attempts', '2',
        ])
        self.assertEqual(args.command, 'hearth')
        self.assertEqual(args.dest_zone, 'elwynn')

        fake_rt = mock.MagicMock()
        fake_rt.__enter__.return_value = fake_rt
        fake_rt.__exit__.return_value = False
        fake_rt.report = {}
        fake_rt.wait_ready.return_value = {
            'zone_hash': HASH_ZONE_WETLANDS,
            'pos_x': 0.22,
            'pos_y': 0.52,
            'dead': False,
            'combat': False,
        }

        seen = {}

        def fake_cast(rt, *, arrived_fn, max_attempts, **kw):
            seen['max_attempts'] = max_attempts
            seen['arrived_wetlands'] = arrived_fn({'zone_hash': HASH_ZONE_WETLANDS, 'dead': False})
            seen['arrived_elwynn'] = arrived_fn({'zone_hash': HASH_ZONE_ELWYNN_FOREST, 'dead': False})
            return {'ok': True, 'reason': 'arrived', 'attempts': 1}

        emitted = []
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.cli.cast_hearthstone_guarded', side_effect=fake_cast), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_hearth(args)

        self.assertEqual(rc, 0, emitted)
        self.assertEqual(seen['max_attempts'], 2)
        self.assertFalse(seen['arrived_wetlands'])
        self.assertTrue(seen['arrived_elwynn'])
        self.assertEqual(emitted[0]['result'], 'arrived')
        self.assertEqual(emitted[0]['dest_zone_hash'], HASH_ZONE_ELWYNN_FOREST)

    def test_cmd_town_train_mage_resumes_directly_from_farley_hearth_landing(self):
        from wowclient.cli import build_parser, cmd_town
        from wowclient.navigation import GOLDSHIRE_INN_STAIRS_UP

        parser = build_parser()
        args = parser.parse_args(['--after', 'guard', 'town', '--action', 'train-mage', '--skip-walk-out'])

        fake_rt = mock.MagicMock()
        fake_rt.__enter__.return_value = fake_rt
        fake_rt.__exit__.return_value = False
        fake_rt.report = {}
        fake_rt.wait_ready.return_value = {'pos_x': 0.4369, 'pos_y': 0.6579, 'dead': False}

        walked_routes = []

        def fake_walk(_rt, pts, **_kw):
            walked_routes.append(tuple(pts))
            return {'result': 'completed'}

        emitted = []
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli.train_at_mage_trainer', return_value={'result': 'trained', 'trained': 5}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_town(args)

        self.assertEqual(rc, 0, emitted)
        self.assertEqual(len(walked_routes), 1)
        self.assertEqual(walked_routes[0], ((0.4363, 0.6595), *GOLDSHIRE_INN_STAIRS_UP[2:]))

    def test_canonical_walk_routes_load_goldshire_sw_fm_and_menethil_raptor_ridge(self):
        from wowclient.cli import _load_canonical_walk_route, build_parser

        parser = build_parser()
        for rname in (
            'goldshire-stormwind-gate',
            'stormwind-gate-to-fm',
            'stormwind-fm-to-gate',
            'elwynn-to-duskwood-river',
            'duskwood-river-to-darkshire-fm',
            'menethil-raptor-ridge',
        ):
            args = parser.parse_args(['walk', '--route', rname])
            self.assertEqual(args.route, rname)
            pts = _load_canonical_walk_route(rname)
            self.assertGreaterEqual(len(pts), 25, rname)
            for x, y in pts:
                self.assertGreater(x, 0.0)
                self.assertLess(x, 1.0)
                self.assertGreater(y, 0.0)
                self.assertLess(y, 1.15)


class TestHR031BridgeDropGuardAndWaterSurfaceEscape(unittest.TestCase):
    def test_pick_detour_side_order_vetoes_3d_bridge_dropoff_sides(self):
        from wowclient.constants import HASH_ZONE_STORMWIND
        from wowclient.detour import pick_detour_side_order

        class _BridgeNav:
            def available(self):
                return True

            def probe_lateral_safety_norm(self, origin, cand, zone_hash, *, max_drop_yd=2.5, max_slope_deg=44.0):
                # Both left and right of Valley of Heroes bridge drop into the moat!
                return dict(safe=False, reason='steep_drop_off', top_z=95.0, end_z=65.65, z_drop=29.35)

        ordered, diag = pick_detour_side_order(
            (0.7005, 0.8103),
            0.2,
            state={'zone_hash': HASH_ZONE_STORMWIND},
            in_bounds=lambda s: s.get('zone_hash') == HASH_ZONE_STORMWIND,
            nav3d=_BridgeNav(),
            zone_hash=HASH_ZONE_STORMWIND,
        )
        self.assertEqual(ordered, [])
        self.assertTrue(diag['left']['lat_3d_unsafe'])
        self.assertTrue(diag['right']['lat_3d_unsafe'])
        self.assertEqual(diag['left']['lat_3d_reason'], 'steep_drop_off')

    def test_real_nav3d_probe_lateral_safety_norm_returns_dict_without_tuple_error(self):
        from wowclient.constants import HASH_ZONE_ELWYNN_FOREST
        from wowclient.nav3d import Detour3DNavigator

        nav = Detour3DNavigator()
        if not nav.available():
            self.skipTest('mmaps not available')
        res = nav.probe_lateral_safety_norm((0.33268, 0.50014), (0.3340, 0.5015), HASH_ZONE_ELWYNN_FOREST)
        self.assertIsInstance(res, dict)
        self.assertIn('safe', res)
        self.assertIn('reason', res)

    def test_surface_and_escape_water_presses_space_first_then_plans_3d_shore_escape(self):
        from wowclient.constants import HASH_ZONE_STORMWIND, VK_SPACE
        from wowclient.navigation import is_submerged_or_drowning, surface_and_escape_water

        # 1) Telemetry breath active triggers immediately
        self.assertTrue(is_submerged_or_drowning({'dead': False, 'water_breath_active': True}))
        # 2) Zero-reload fallback: out-of-combat drowning tick (-151 HP at swim speed) triggers
        self.assertTrue(is_submerged_or_drowning(
            {'dead': False, 'combat': False, 'health': 471, 'max_health': 622, 'speed': 4.7},
            prev_state={'dead': False, 'combat': False, 'health': 622, 'max_health': 622, 'speed': 4.7},
        ))
        # 3) Normal combat damage does NOT falsely trigger drowning
        self.assertFalse(is_submerged_or_drowning(
            {'dead': False, 'combat': True, 'health': 471, 'max_health': 622, 'speed': 0.0},
            prev_state={'dead': False, 'combat': True, 'health': 622, 'max_health': 622, 'speed': 0.0},
        ))

        sent_keys = []
        reads = [0]

        def fake_send(vk, down):
            sent_keys.append((vk, down))

        def fake_read():
            reads[0] += 1
            # Surface clears breath bar after first Space burst
            return {
                'pos_x': 0.69905, 'pos_y': 0.80270, 'facing': 0.0, 'speed': 4.5,
                'dead': False, 'combat': False, 'health': 471, 'max_health': 622,
                'zone_hash': HASH_ZONE_STORMWIND,
                'water_breath_telemetry': True,
                'water_breath_active': reads[0] <= 1,
            }

        shore_called = []

        class _ShoreNav:
            def available(self):
                return True

            def find_3d_shore_escape_norm(self, origin, zone_hash, **_kw):
                shore_called.append((origin, zone_hash))
                return dict(ok=True, reason='shore_escape_3d', z_gain=3.5, waypoints_norm=[(0.69905, 0.80270)])

        class _FakeLease:
            def __init__(self, fn, _dur):
                self._fn = fn
                self.expired = SimpleNamespace(wait=lambda _dt: True)

            def __enter__(self):
                self._fn(True)
                return self

            def __exit__(self, *exc):
                self._fn(False)

        init_st = {
            'pos_x': 0.69905, 'pos_y': 0.80270, 'facing': 0.0, 'speed': 4.5,
            'dead': False, 'combat': False, 'health': 471, 'max_health': 622,
            'zone_hash': HASH_ZONE_STORMWIND,
            'water_breath_telemetry': True, 'water_breath_active': True,
        }
        rec = surface_and_escape_water(
            init_st,
            read=fake_read,
            send=fake_send,
            allowed=lambda s: not s.get('dead'),
            nav3d=_ShoreNav(),
            zone_hash=HASH_ZONE_STORMWIND,
            sleep=lambda _dt: None,
            lease_type=_FakeLease,
        )
        self.assertTrue(rec['surfaced'], rec)
        self.assertIn((VK_SPACE, True), sent_keys)
        self.assertIn((VK_SPACE, False), sent_keys)
        self.assertEqual(len(shore_called), 1)
        self.assertEqual(rec['shore_escape']['reason'], 'shore_escape_3d')

    def test_duskwood_28_30_target_levels_include_observed_23_27_mobs_and_nearest_loop_fallback_works_with_anchors(self):
        from wowclient.field_session import load_field_profile
        from wowclient.parity_gate import validate_field_session_parity

        prof = load_field_profile('duskwood-28-30')
        self.assertLessEqual(prof['target_levels'][0], 23)
        self.assertGreaterEqual(prof['target_levels'][1], 30)
        self.assertGreater(len(prof.get('approach_anchors') or ()), 0)
        gate = validate_field_session_parity(prof, turn_mode='mouse_rmb')
        self.assertTrue(gate['ok'], gate)


class TestHR032RestManaSyncAndExecuteParity(unittest.TestCase):
    def test_rest_policy_defaults_enforce_sync_both_and_90pct_plus_mana(self):
        from wowclient.config import RestPolicyConfig
        from wowclient.targeting import TargetPolicy

        rc = RestPolicyConfig()
        tp = TargetPolicy()
        self.assertEqual(rc.rest_sync_mode, 'sync_both')
        self.assertEqual(tp.rest_sync_mode, 'sync_both')
        self.assertGreaterEqual(rc.target_mana_pct, 90)
        self.assertGreaterEqual(rc.target_hp_pct, 90)

    def test_parity_gate_blocks_below_90pct_mana_or_decoupled_rest_mode(self):
        from wowclient.field_session import load_field_profile
        from wowclient.parity_gate import validate_field_session_parity

        prof = load_field_profile('duskwood-28-29')
        ok_gate = validate_field_session_parity(prof, turn_mode='mouse_rmb')
        self.assertTrue(ok_gate['ok'], ok_gate)

        bad_mp = dict(prof, rest_target_mana_pct=75)
        g_mp = validate_field_session_parity(bad_mp, turn_mode='mouse_rmb')
        self.assertFalse(g_mp['ok'])
        self.assertTrue(any(e['code'] == 'rest_target_mana_below_90' for e in g_mp['errors']))

        bad_mode = dict(prof, rest_sync_mode='decoupled')
        g_mode = validate_field_session_parity(bad_mode, turn_mode='mouse_rmb')
        self.assertFalse(g_mode['ok'])
        self.assertTrue(any(e['code'] == 'rest_sync_mode_not_sync_both' for e in g_mode['errors']))

    def test_rest_until_ready_default_does_not_stand_up_at_70pct_mana_when_triggered_by_low_hp(self):
        """User repro: sitting at 70% HP & 55% MP must NOT stand up at ~70% MP when HP hits 90%; must drink to >=92% MP."""
        from wowclient.config import RestPolicyConfig
        from wowclient.targeting import rest_until_ready

        now = [0.0]
        cur = dict(
            sequence=1, game_ms=1000, combat=False, dead=False, speed=0.0, casting=False,
            chat_open=False, game_menu=False, health=465, max_health=665, power=1150, max_power=2088,
            drinking=False, eating=False, has_water=True, has_food=True, consumables_telemetry=True,
            frost_armor=True, armor_active=True, arcane_intellect=True, has_mana_gem=True,
            bag_items=15, known_spells=[116, 168, 1459], level=30,
        )

        class _RT:
            running = True
            observed_max_power = 2088
            def clock(self): return now[0]
            def sleep(self, dt):
                now[0] += dt
                # Eating heals HP quickly (reaches 100% while MP is only ~70%); drinking restores MP steadily.
                if cur['eating']:
                    cur['health'] = min(cur['max_health'], cur['health'] + int(120 * dt))
                if cur['drinking']:
                    cur['power'] = min(cur['max_power'], cur['power'] + int(180 * dt))
            def read(self):
                cur['sequence'] += 1
                cur['game_ms'] += 100
                return dict(cur)
            def tap_key(self, vk):
                if vk == ord('9'):
                    cur['drinking'] = True
                elif vk == ord('0'):
                    cur['eating'] = True
            def phase(self, *_a, **_kw): pass

        fin = rest_until_ready(_RT(), rest_config=RestPolicyConfig(min_hp_pct=82, min_mana_pct=45), timeout=30.0)
        # Must NOT stop around 70% MP (~1460); must reach >= 92% MP (>= 1920) AND >= 90% HP!
        self.assertGreaterEqual(fin['power'] * 100, 92 * fin['max_power'], fin)
        self.assertGreaterEqual(fin['health'] * 100, 90 * fin['max_health'], fin)

    def test_duskwood_graveyard_two_hop_corpse_path_via_escape_anchor_passes_50deg(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD, world_to_zone_norm
        from wowclient.field_session import load_field_profile
        from wowclient.nav3d import Detour3DNavigator

        nav = Detour3DNavigator()
        if not nav.available():
            self.skipTest('mmaps not available')
        prof = load_field_profile('duskwood-28-29')
        gy = (0.74925, 0.58756)
        corpse = (0.68135, 0.36812)
        esc_w = prof['escape_world_xy']
        via = world_to_zone_norm(float(esc_w[0]), float(esc_w[1]), HASH_ZONE_DUSKWOOD)
        r1 = nav.plan_path_norm(gy, via, HASH_ZONE_DUSKWOOD, max_slope_deg=50.0)
        r2 = nav.plan_path_norm(via, corpse, HASH_ZONE_DUSKWOOD, max_slope_deg=50.0)
        self.assertTrue(r1.get('ok'), r1)
        self.assertTrue(r2.get('ok'), r2)

    def test_detour_refreshes_stale_frame_guard_after_nav3d_lateral_probes(self):
        from wowclient.constants import HASH_ZONE_DUSKWOOD
        from wowclient.detour import attempt_detour_unstuck

        now = [10.0]
        fresh = [True]
        reads_since_probe = [0]
        cur = dict(pos_x=0.7589, pos_y=0.5753, facing=0.4, speed=0.0, dead=True, combat=False,
                   chat_open=False, game_menu=False, zone_hash=HASH_ZONE_DUSKWOOD, game_ms=1000, sequence=1)

        class _SlowNav3D:
            def available(self):
                return True

            def probe_lateral_safety_norm(self, *_a, **_kw):
                now[0] += 0.45  # 4 probes = 1.8s > FrameGuard.max_age (0.7s)
                fresh[0] = False
                return dict(safe=True, reason='ok')

        def read():
            cur['sequence'] += 1
            cur['game_ms'] += 50
            if not fresh[0]:
                reads_since_probe[0] += 1
                if reads_since_probe[0] == 1:
                    raise RuntimeError('waiting for advancing game frames')
                fresh[0] = True
            return dict(cur)

        def send(vk, down):
            if down and not fresh[0]:
                raise RuntimeError('input prohibited without fresh foreground observation')
            if down:
                cur['pos_x'] -= 0.0025
                cur['pos_y'] -= 0.0025

        class _Lease:
            def __init__(self, send_fn, dur):
                self._send = send_fn
                self._ticks = 0
                self.expired = self
            def wait(self, _dt):
                self._ticks += 1
                return self._ticks >= 2
            def __enter__(self):
                self._send(True)
                return self
            def __exit__(self, *_a):
                self._send(False)

        res = attempt_detour_unstuck(
            dict(cur),
            goal=(0.6813, 0.3681),
            read=read,
            send=send,
            allowed=lambda s: True,
            skip_jump=True,
            nav3d=_SlowNav3D(),
            zone_hash=HASH_ZONE_DUSKWOOD,
            clock=lambda: now[0],
            sleep=lambda dt: now.__setitem__(0, now[0] + dt),
            lease_type=_Lease,
        )
        self.assertTrue(fresh[0])
        self.assertGreaterEqual(reads_since_probe[0], 2)
        self.assertTrue(res.get('ok'), res)


class TestFourIronLawsAntiRegression(unittest.TestCase):
    """Iron Laws #1-#4: universal safe_anchor_world_xy, known_spells auto-activation,
    Fail-Fast parity gate Check #7, and Git-tracked 3D bypass seed inheritance."""

    def test_all_22_production_profiles_declare_safe_anchor_and_pass_parity_gate(self):
        from wowclient.field_session import FIELD_PROFILES, load_field_profile
        from wowclient.parity_gate import validate_field_session_parity

        self.assertGreaterEqual(len(FIELD_PROFILES), 22)
        for name in FIELD_PROFILES:
            prof = load_field_profile(name)
            sa = prof.get('safe_anchor_world_xy')
            self.assertIsNotNone(sa, f'{name} missing safe_anchor_world_xy')
            self.assertEqual(len(sa), 2, f'{name} invalid safe_anchor_world_xy: {sa!r}')
            gate = validate_field_session_parity(prof, turn_mode='mouse_rmb')
            self.assertTrue(gate['ok'], f'{name} failed parity gate: {gate}')

    def test_parity_gate_check7_rejects_missing_safe_anchor_world_xy(self):
        from wowclient.field_session import load_field_profile
        from wowclient.parity_gate import validate_field_session_parity

        prof = copy.deepcopy(load_field_profile('tanaris-40-43'))
        prof.pop('safe_anchor_world_xy', None)
        gate = validate_field_session_parity(prof, turn_mode='mouse_rmb')
        self.assertFalse(gate['ok'])
        codes = [e['code'] for e in gate['errors']]
        self.assertIn('missing_safe_anchor_world_xy', codes)

    def test_iron_law2_reconcile_action_bar_auto_activates_known_spells_and_guards_unsynced_gem(self):
        from wowclient.constants import (
            load_live_action_bar_config,
            parse_key_spec,
            reconcile_action_bar_with_live_known_spells,
        )
        from wowclient.field_session import load_field_profile
        from wowclient.parity_gate import validate_live_character_parity

        prof = load_field_profile('duskwood-28-29')
        ov = {
            k: (parse_key_spec(v, default=None) if k.endswith('_key') else v)
            for k, v in (prof.get('action_bar_overrides') or {}).items()
        }
        bar = load_live_action_bar_config(**ov)
        self.assertIsNone(bar.cone_of_cold_key)
        self.assertIsNone(bar.ice_barrier_key)
        self.assertFalse(bar.mana_gem_enabled)

        # Case A: Lv31 Asf knows Cone of Cold (120) & Conjure Mana Agate (759), but slot 6 not synced yet
        st_unsynced = dict(
            level=31, max_health=688, enemy_nameplates_on=True, nameplate_cvar_telemetry=True,
            has_unspent_talents=False, has_mana_gem=False, gem_known_mask=32, gem_stock_mask=0,
            known_spells=[116, 120, 122, 133, 168, 759, 1459, 1953, 2136, 6143, 12051, 12472],
        )
        bar2, activated = reconcile_action_bar_with_live_known_spells(bar, st_unsynced, profile=prof)
        self.assertIn('cone_of_cold_key', activated)
        self.assertIsNotNone(bar2.cone_of_cold_key)
        self.assertIsNone(bar2.ice_barrier_key)  # Not learned yet at Lv31
        self.assertFalse(bar2.mana_gem_enabled)  # Safely guarded until slot 6 synced / gem stocked
        # Parity check must surface explicit warning that Mana Gem (759) is learned but unsynced
        live_p = validate_live_character_parity(st_unsynced, profile_name='duskwood-28-29', action_bar=bar2)
        self.assertTrue(live_p['ok'])
        warn_codes = [w['code'] for w in live_p['warnings']]
        self.assertIn('learned_spell_disabled_on_action_bar', warn_codes)

        # Case B: Lv40 character knows Ice Barrier (11426) AND has Mana Gem stocked -> both auto-activated!
        st_lv40 = dict(
            st_unsynced, level=40, has_mana_gem=True, gem_stock_mask=32,
            known_spells=st_unsynced['known_spells'] + [11426],
        )
        bar3, activated3 = reconcile_action_bar_with_live_known_spells(bar, st_lv40, profile=prof)
        self.assertIn('cone_of_cold_key', activated3)
        self.assertIn('ice_barrier_key', activated3)
        self.assertIn('mana_gem_enabled', activated3)
        self.assertIn('mana_gem_key', activated3)
        self.assertIn('conjure_mana_gem_key', activated3)
        self.assertIsNotNone(bar3.ice_barrier_key)
        self.assertTrue(bar3.mana_gem_enabled)
        live_p3 = validate_live_character_parity(st_lv40, profile_name='duskwood-28-29', action_bar=bar3)
        self.assertEqual(live_p3['checks']['action_bar_known_spells']['status'], 'ok')

        # Case C: Lv39+ knows Cold Snap (11958) while action_bar.cold_snap_key is None -> explicit parity warning!
        from dataclasses import replace as _dc_rep
        st_cs = dict(st_lv40, known_spells=st_lv40['known_spells'] + [11958])
        bar_no_cs = _dc_rep(bar3, cold_snap_key=None)
        live_cs_warn = validate_live_character_parity(st_cs, profile_name='duskwood-28-29', action_bar=bar_no_cs)
        self.assertEqual(live_cs_warn['checks']['action_bar_known_spells']['status'], 'warning')
        self.assertTrue(any('Cold Snap(11958)' in x for x in live_cs_warn['checks']['action_bar_known_spells']['disabled_learned']))
        bar_cs_ok, act_cs = reconcile_action_bar_with_live_known_spells(bar_no_cs, st_cs, profile=prof)
        self.assertIn('cold_snap_key', act_cs)
        self.assertIsNotNone(bar_cs_ok.cold_snap_key)
        live_cs_ok = validate_live_character_parity(st_cs, profile_name='duskwood-28-29', action_bar=bar_cs_ok)
        self.assertEqual(live_cs_ok['checks']['action_bar_known_spells']['status'], 'ok')

        # Case D: Water Elemental (31687) & Ice Block (45438) gated strictly by known_spells
        st_we_ib = dict(st_cs, level=54, known_spells=st_cs['known_spells'] + [31687, 45438])
        bar_no_we_ib = _dc_rep(bar_cs_ok, water_elemental_key=None, ice_block_key=None)
        live_we_ib_warn = validate_live_character_parity(st_we_ib, profile_name='duskwood-28-29', action_bar=bar_no_we_ib)
        self.assertEqual(live_we_ib_warn['checks']['action_bar_known_spells']['status'], 'warning')
        dis_list = live_we_ib_warn['checks']['action_bar_known_spells']['disabled_learned']
        self.assertTrue(any('Summon Water Elemental(31687)' in x for x in dis_list))
        self.assertTrue(any('Ice Block(45438)' in x for x in dis_list))
        # When 31687 and 45438 are NOT in known_spells, missing keys produce NO warning
        live_unlearned_ok = validate_live_character_parity(st_cs, profile_name='duskwood-28-29', action_bar=bar_no_we_ib)
        self.assertEqual(live_unlearned_ok['checks']['action_bar_known_spells']['status'], 'ok')
        # Reconciling restores both Shift+3 and Shift+4 from baseline action_bar_profile.json
        bar_we_ib_ok, act_we_ib = reconcile_action_bar_with_live_known_spells(bar_no_we_ib, st_we_ib, profile=prof)
        self.assertIn('water_elemental_key', act_we_ib)
        self.assertIn('ice_block_key', act_we_ib)
        self.assertIsNotNone(bar_we_ib_ok.water_elemental_key)
        self.assertIsNotNone(bar_we_ib_ok.ice_block_key)
        live_we_ib_ok = validate_live_character_parity(st_we_ib, profile_name='duskwood-28-29', action_bar=bar_we_ib_ok)
        self.assertEqual(live_we_ib_ok['checks']['action_bar_known_spells']['status'], 'ok')

    def test_iron_law4_nav3d_loads_versioned_bypass_seed_when_cache_enabled_and_isolates_when_none(self):
        import tempfile
        from pathlib import Path
        from wowclient.nav3d import DEFAULT_BYPASS_SEED, Detour3DNavigator

        self.assertTrue(DEFAULT_BYPASS_SEED.is_file(), f'missing {DEFAULT_BYPASS_SEED}')
        nav_readonly_seed = Detour3DNavigator(bypass_cache_path=None)
        self.assertGreaterEqual(len(nav_readonly_seed._learned), 100)

        nav_isolated = Detour3DNavigator(bypass_cache_path=None, seed_bypass_path=None)
        self.assertEqual(nav_isolated._learned, {})

        with tempfile.TemporaryDirectory() as td:
            fresh_cache = Path(td) / 'empty_new_machine_cache.json'
            nav_seeded = Detour3DNavigator(bypass_cache_path=fresh_cache)
            self.assertGreaterEqual(len(nav_seeded._learned), 100)


class TestSTVDarkshireRebelNesingwaryRoutes(unittest.TestCase):
    def test_baked_stv_route_json_integrity_and_nizzle_coord_accuracy(self):
        import json
        import math
        from pathlib import Path
        from wowclient.constants import (
            HASH_ZONE_DUSKWOOD,
            HASH_ZONE_STRANGLETHORN,
            ZONE_WORLD_MAP_BOUNDS,
            world_to_zone_norm,
            zone_norm_to_world,
        )
        from wowclient.town import FLIGHT_MASTER_PROFILES

        route_path = (
            Path(__file__).resolve().parent
            / 'wowclient' / 'routes' / 'stv_darkshire_rebel_nesingwary_v1.json'
        )
        self.assertTrue(route_path.is_file(), f'missing {route_path}')
        doc = json.loads(route_path.read_text(encoding='utf-8'))

        # Provenance & schema checks
        self.assertEqual(doc['data']['schema'], 'route-plan/v2')
        self.assertEqual(
            doc['revision'],
            '1982b31a5eb1effaa510c879dfee50622e8f0be0fe683e9c60bc66045e1fd3d5',
        )
        self.assertEqual(
            doc['source_sha256'],
            'b98739784c6da9f55c149f17491c5c285880d29c52c70804cd549dc995d96ac6',
        )
        self.assertEqual(doc['data']['review']['source_sha256'], doc['source_sha256'])
        self.assertEqual(len(doc['data']['routes']), 3)
        self.assertEqual(
            [item['mode'] for item in doc['data']['itinerary']],
            ['land', 'land', 'swim', 'land'],
        )

        # Leg 1, Leg 2, Leg 4 exact start/end preservation & smoothed spacing (~15-25 yd)
        leg1, leg2, leg4 = doc['data']['routes']
        w1 = [p['xyz'] for p in leg1['waypoints']]
        w2 = [p['xyz'] for p in leg2['waypoints']]
        w4 = [p['xyz'] for p in leg4['waypoints']]
        self.assertEqual(w1[0], [-10517.68, -1268.851, 40.282])
        self.assertEqual(w1[-1], [-11322.4, -202.492, 75.6362])
        self.assertEqual(w2[0], [-11322.4, -202.492, 75.6362])
        self.assertEqual(w2[-1], [-11524.0, -52.0, 11.518348526019581])
        self.assertEqual(w4[0], [-11586.0, -60.0, 10.62781405218183])
        self.assertEqual(w4[-1], [-11609.3, -52.9532, 10.9376])

        for label, wps in (('leg1', w1), ('leg2', w2)):
            steps = [
                math.hypot(wps[i + 1][0] - wps[i][0], wps[i + 1][1] - wps[i][1])
                for i in range(len(wps) - 1)
            ]
            avg_step = sum(steps) / len(steps)
            self.assertGreaterEqual(avg_step, 14.0, label)
            self.assertLessEqual(avg_step, 25.0, label)
            self.assertLessEqual(max(steps), 26.0, label)
        self.assertEqual(len(w4), 4)

        # Water segment metadata & straight-line direct swim points
        water = doc['data']['water']
        self.assertEqual(water['mode'], 'swim')
        self.assertEqual(water['chart_role'], 'surface_reference_only')
        self.assertEqual(water['entry'][:2], [-11524.0, -52.0])
        self.assertEqual(water['exit'][:2], [-11586.0, -60.0])
        self.assertAlmostEqual(water['width'], 62.514, delta=0.1)
        self.assertAlmostEqual(water['swim'], 43.164, delta=0.1)
        self.assertGreaterEqual(len(water['direct_swim_waypoints']), 2)
        self.assertEqual(water['direct_swim_waypoints'][0][:2], [-11524.0, -52.0])
        self.assertEqual(water['direct_swim_waypoints'][-1][:2], [-11586.0, -60.0])

        # STV coordinate conversion verification using Rebel Camp FM Nizzle (< 5 yd tolerance)
        self.assertIn(HASH_ZONE_STRANGLETHORN, ZONE_WORLD_MAP_BOUNDS)
        self.assertIn(HASH_ZONE_DUSKWOOD, ZONE_WORLD_MAP_BOUNDS)
        nizzle = FLIGHT_MASTER_PROFILES['rebel_camp']
        nx, ny = world_to_zone_norm(nizzle.world_xyz[0], nizzle.world_xyz[1], HASH_ZONE_STRANGLETHORN)
        self.assertAlmostEqual(nx, nizzle.npc_xy[0], delta=0.001)
        self.assertAlmostEqual(ny, nizzle.npc_xy[1], delta=0.001)
        wx, wy = zone_norm_to_world(nizzle.npc_xy[0], nizzle.npc_xy[1], HASH_ZONE_STRANGLETHORN)
        err_yd = math.hypot(wx - nizzle.world_xyz[0], wy - nizzle.world_xyz[1])
        self.assertLess(err_yd, 5.0, f'Nizzle STV conversion error too high: {err_yd:.3f} yd')
        # Leg 1 end is ~24.6 yd from Nizzle
        leg1_to_nizzle = math.hypot(w1[-1][0] - nizzle.world_xyz[0], w1[-1][1] - nizzle.world_xyz[1])
        self.assertAlmostEqual(leg1_to_nizzle, 24.6, delta=1.0)

    def test_cli_registers_darkshire_rebel_camp_and_executes_cross_zone_handoff(self):
        from types import SimpleNamespace
        from unittest import mock
        from wowclient.cli import (
            _build_stv_walk_segments,
            _load_canonical_walk_route,
            build_parser,
            cmd_walk,
        )
        from wowclient.constants import HASH_ZONE_DUSKWOOD, HASH_ZONE_STRANGLETHORN

        parser = build_parser()
        args = parser.parse_args(['walk', '--route', 'darkshire-rebel-camp', '--timeout', '420'])
        self.assertEqual(args.route, 'darkshire-rebel-camp')
        pts = _load_canonical_walk_route('darkshire-rebel-camp')
        self.assertGreaterEqual(len(pts), 80)
        for x, y in pts:
            self.assertGreater(x, 0.0)
            self.assertLess(x, 1.0)
            self.assertGreater(y, 0.0)
            self.assertLess(y, 1.0)

        segs = _build_stv_walk_segments('darkshire-rebel-camp')
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]['zone_hash'], HASH_ZONE_DUSKWOOD)
        self.assertEqual(segs[0]['stop_zone_hash'], HASH_ZONE_STRANGLETHORN)
        self.assertEqual(segs[1]['zone_hash'], HASH_ZONE_STRANGLETHORN)
        self.assertIsNone(segs[1]['stop_zone_hash'])
        self.assertTrue(segs[0]['detour_strafe'] and segs[0]['continuous_run'])
        self.assertTrue(segs[1]['detour_strafe'] and segs[1]['continuous_run'])

        class _FakeRT:
            def __init__(self, init_state):
                self._init_state = init_state
                self.report = {}
                self.io = SimpleNamespace(capture=lambda *a, **kw: None)
                self.telemetry = SimpleNamespace(capture=lambda *a, **kw: None)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def clock(self):
                return 100.0

            def wait_ready(self):
                return dict(self._init_state)

        fake_nav = SimpleNamespace(available=lambda: True)
        fake_rt = _FakeRT({'zone_hash': HASH_ZONE_DUSKWOOD, 'pos_x': 0.7786, 'pos_y': 0.4450})
        walk_calls = []

        def fake_walk(_rt, wps, **kw):
            walk_calls.append((tuple(wps), dict(kw)))
            if len(walk_calls) == 1:
                # Verify stop_if triggers immediately on entering Stranglethorn Vale
                self.assertFalse(kw['stop_if']({'zone_hash': HASH_ZONE_DUSKWOOD}))
                self.assertTrue(kw['stop_if']({'zone_hash': HASH_ZONE_STRANGLETHORN}))
                return {
                    'result': 'stop_condition',
                    'legs': [],
                    'ambushes': [],
                    'final': {'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': 0.407, 'pos_y': 0.012},
                }
            return {
                'result': 'completed',
                'legs': [],
                'ambushes': [],
                'final': {'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': 0.3798, 'pos_y': 0.0361},
            }

        emitted = []
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.nav3d.Detour3DNavigator', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_walk(args)

        self.assertEqual(rc, 0, emitted)
        self.assertEqual(len(walk_calls), 2)
        self.assertTrue(walk_calls[0][1]['detour_strafe'])
        self.assertIs(walk_calls[0][1]['nav3d'], fake_nav)
        self.assertTrue(walk_calls[1][1]['detour_strafe'])
        self.assertIs(walk_calls[1][1]['nav3d'], fake_nav)
        self.assertIsNone(walk_calls[1][1]['stop_if'])
        self.assertEqual(emitted[-1]['result'], 'completed')
        self.assertEqual(len(emitted[-1]['segments']), 2)

    def test_cli_registers_rebel_camp_nesingwary_with_direct_swim_no_land_nav3d_and_hr031_surface(self):
        from types import SimpleNamespace
        from unittest import mock
        from wowclient.cli import (
            _build_stv_walk_segments,
            _load_canonical_walk_route,
            build_parser,
            cmd_walk,
        )
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, VK_SPACE
        from wowclient.navigation import surface_and_escape_water

        parser = build_parser()
        args = parser.parse_args(['walk', '--route', 'rebel-camp-nesingwary', '--timeout', '240'])
        self.assertEqual(args.route, 'rebel-camp-nesingwary')
        pts = _load_canonical_walk_route('rebel-camp-nesingwary')
        self.assertGreaterEqual(len(pts), 30)
        for x, y in pts:
            self.assertGreater(x, 0.0)
            self.assertLess(x, 1.0)
            self.assertGreater(y, 0.0)
            self.assertLess(y, 1.0)

        segs = _build_stv_walk_segments('rebel-camp-nesingwary')
        self.assertEqual([s['mode'] for s in segs], ['land', 'swim', 'land'])
        self.assertTrue(all(s['zone_hash'] == HASH_ZONE_STRANGLETHORN for s in segs))
        self.assertTrue(segs[0]['use_nav3d'])
        self.assertFalse(segs[1]['use_nav3d'])  # Swim segment MUST NOT use land 3D navmesh
        self.assertTrue(segs[1]['allow_water_transit'])
        self.assertTrue(segs[2]['use_nav3d'])

        class _FakeRT:
            def __init__(self, init_state):
                self._init_state = init_state
                self.report = {}
                self.io = SimpleNamespace(capture=lambda *a, **kw: None)
                self.telemetry = SimpleNamespace(capture=lambda *a, **kw: None)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def clock(self):
                return 100.0

            def wait_ready(self):
                return dict(self._init_state)

        fake_nav = SimpleNamespace(available=lambda: True)
        fake_rt = _FakeRT({'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': 0.3798, 'pos_y': 0.0361})
        walk_calls = []

        def fake_walk(_rt, wps, **kw):
            walk_calls.append((tuple(wps), dict(kw)))
            return {
                'result': 'completed',
                'legs': [],
                'ambushes': [],
                'final': {'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': wps[-1][0], 'pos_y': wps[-1][1]},
            }

        emitted = []
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.nav3d.Detour3DNavigator', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_walk(args)

        self.assertEqual(rc, 0, emitted)
        self.assertEqual(len(walk_calls), 3)
        self.assertIs(walk_calls[0][1]['nav3d'], fake_nav)
        self.assertIsNone(walk_calls[1][1]['nav3d'])  # River swim bypasses land 3D navmesh
        self.assertTrue(walk_calls[1][1]['allow_water_transit'])
        self.assertTrue(walk_calls[1][1]['detour_strafe'])
        self.assertIs(walk_calls[2][1]['nav3d'], fake_nav)

        # Verify HR-031 Space-bar surfacing protection STILL works when nav3d=None during river swim!
        sent_keys = []
        reads = [0]

        class _FakeLease:
            def __init__(self, fn, _dur):
                self._fn = fn
                self.expired = SimpleNamespace(wait=lambda _dt: True)

            def __enter__(self):
                self._fn(True)
                return self

            def __exit__(self, *a):
                self._fn(False)
                return False

        def fake_read():
            reads[0] += 1
            return {
                'pos_x': 0.357, 'pos_y': 0.091, 'facing': 0.0, 'speed': 4.7,
                'dead': False, 'combat': False, 'zone_hash': HASH_ZONE_STRANGLETHORN,
                'water_breath_telemetry': True,
                'water_breath_active': reads[0] <= 1,
            }

        surf = surface_and_escape_water(
            {'pos_x': 0.357, 'pos_y': 0.091, 'dead': False, 'water_breath_active': True, 'zone_hash': HASH_ZONE_STRANGLETHORN},
            read=fake_read,
            send=lambda vk, down: sent_keys.append((vk, down)),
            allowed=lambda s: not s.get('dead'),
            nav3d=None,
            zone_hash=HASH_ZONE_STRANGLETHORN,
            sleep=lambda _dt: None,
            lease_type=_FakeLease,
        )
        self.assertTrue(surf['surfaced'])
        self.assertGreaterEqual(surf['surface_bursts'], 1)
        self.assertIsNone(surf['shore_escape'])
        self.assertIn((VK_SPACE, True), sent_keys)

    def test_rebel_camp_nesingwary_valley_below_ridge_routes_directly_to_swim_exit(self):
        """If Asf is already on the STV river-valley floor (Z~16) and the ridge climb >38 deg,
        cmd_walk must skip climbing back up the cliff and swim directly to the west-bank landing."""
        from types import SimpleNamespace
        from unittest import mock
        from wowclient.cli import build_parser, cmd_walk
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, world_to_zone_norm
        from wowclient.town import get_flight_master_profile

        self.assertIsNone(get_flight_master_profile('rebel_camp').face_heading)

        valley_n = world_to_zone_norm(-11555.2, -180.1, HASH_ZONE_STRANGLETHORN)
        args = build_parser().parse_args(['walk', '--route', 'rebel-camp-nesingwary', '--timeout', '60'])

        class _ValleyNav:
            def available(self):
                return True

            def plan_path_norm(self, _a, _b, _zh, max_slope_deg=44.0, **_kw):
                # Ridge climb is 41.5 deg -> fails 38 deg check
                return {'ok': False, 'reason': 'slope_too_steep', 'max_slope_deg': 41.5}

            def estimate_ground_z(self, wx, wy, map_id=0, **_kw):
                if wx < -11570.0:
                    return 10.7  # west-bank landing Z
                return 16.0  # valley floor Z

        class _FakeRT:
            def __init__(self, st):
                self._st = dict(st)
                self.report = {}
                self.io = SimpleNamespace(capture=lambda *a, **kw: None)
                self.telemetry = SimpleNamespace(capture=lambda *a, **kw: None)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def clock(self):
                return 0.0

            def wait_ready(self, timeout=10.0):
                return dict(self._st)

        fake_nav = _ValleyNav()
        fake_rt = _FakeRT({'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': valley_n[0], 'pos_y': valley_n[1]})
        walk_calls = []

        def fake_walk(_rt, wps, **kw):
            walk_calls.append((tuple(wps), dict(kw)))
            return {
                'result': 'completed',
                'legs': [],
                'ambushes': [],
                'final': {'zone_hash': HASH_ZONE_STRANGLETHORN, 'pos_x': wps[-1][0], 'pos_y': wps[-1][1]},
            }

        emitted = []
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_rt), \
             mock.patch('wowclient.nav3d.Detour3DNavigator', return_value=fake_nav), \
             mock.patch('wowclient.cli.walk_route_guarded', side_effect=fake_walk), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cmd_walk(args)

        self.assertEqual(rc, 0, emitted)
        # Segment 0 (uphill ridge) skipped; Segment 1 (direct valley->west-bank swim) + Segment 2 (west bank->Nesingwary) executed!
        self.assertEqual(len(walk_calls), 2)
        self.assertIsNone(walk_calls[0][1]['nav3d'])
        self.assertTrue(walk_calls[0][1]['allow_water_transit'])
        self.assertEqual(len(walk_calls[0][0]), 4)
        self.assertIs(walk_calls[1][1]['nav3d'], fake_nav)
        self.assertEqual(emitted[0]['segments'][0]['reason'], 'valley_below_ridge_direct_to_swim_exit')

    def test_pushback_sidestep_vetoes_cliff_dropoff_strafe_side(self):
        """HR-031 cliff guard: pushback_sidestep must NOT strafe left (VK_A) off a cliff when nav3d flags safe=False."""
        from types import SimpleNamespace
        from wowclient.combat import engage_single_target
        from wowclient.config import CombatKiteConfig
        from wowclient.constants import HASH_ZONE_STRANGLETHORN, VK_A, VK_D

        class _CliffLeftNav:
            def __init__(self):
                self.probed = []

            def available(self):
                return True

            def probe_lateral_safety_norm(self, a, b, zh, max_drop_yd=2.5):
                self.probed.append((a, b, zh, max_drop_yd))
                # First probe is VK_A (left) -> cliff drop! Second probe is VK_D (right) -> safe!
                return {'safe': len(self.probed) >= 2, 'reason': 'cliff_drop' if len(self.probed) == 1 else 'ok'}

        class _FakeLease:
            def __init__(self, fn, _dur):
                self._fn = fn
                self.expired = SimpleNamespace(wait=lambda _dt: True)

            def __enter__(self):
                self._fn(True)
                return self

            def __exit__(self, *a):
                self._fn(False)
                return False

        t = [0.0]
        sent = []
        reads = [0]

        def clock():
            return t[0]

        def sleep(dt):
            t[0] += float(dt)

        def send(vk, down):
            sent.append((vk, down))

        def read():
            reads[0] += 1
            d_pressed = any(vk == VK_D and down for vk, down in sent)
            took_hit = reads[0] >= 2
            return {
                'pos_x': 0.378 + (0.0005 if d_pressed else 0.0), 'pos_y': 0.083,
                'facing': 0.0, 'speed': 7.0 if d_pressed else 0.0,
                'dead': False, 'combat': not d_pressed, 'zone_hash': HASH_ZONE_STRANGLETHORN,
                'chat_open': False, 'game_menu': False, 'moving': False,
                'health': 650 if took_hit else 712, 'max_health': 712,
                'power': 2000, 'max_power': 2190,
                'attacker_guid': '0xMOB1' if took_hit else '',
                'attacker_serial': 2 if took_hit else 1,
                'attacker_at': 1000 if took_hit else 0,
                'game_ms': 1000 + int(t[0] * 1000),
                'target_guid': '0xMOB1', 'target_exists': not d_pressed, 'target_dead': d_pressed,
                'target_attackable': not d_pressed, 'target_player': False, 'target_reaction': 2,
                'target_health': 0 if d_pressed else 600, 'target_max_health': 900,
                'target_distance': 4.0, 'target_frozen': True,
                'target_level': 31, 'target_hostile': True,
                'spell_range': 1, 'target_range': 1, 'ghost': False, 'corpse_exists': False,
                'casting': False, 'cast_spell_id': 0, 'cast_remaining_ms': 0,
                'gcd_remaining_ms': 0, 'frost_nova_cd_ms': 0, 'blink_cd_ms': 0,
                'ice_barrier_cd_ms': 25000, 'fire_blast_cd_ms': 8000, 'icy_veins_cd_ms': 180000,
                'ice_barrier': False, 'frost_armor': True, 'arcane_intellect': True,
                'has_frost_armor': True, 'has_ice_barrier': False,
                'has_arcane_intellect': True, 'xp': 1000, 'xp_max': 44600, 'level': 32,
                'water_breath_active': False, 'water_breath_telemetry': True,
                'events': [], 'errors': [], 'ui_errors': [], 'seq': reads[0],
            }

        nav = _CliffLeftNav()
        c_cfg = CombatKiteConfig(
            melee_pushback_sidestep_s=0.4,
            melee_pushback_nova_sidestep_enabled=True,
        )
        st0 = read()
        engage_single_target(
            st0,
            '0xMOB1',
            read=read,
            send=send,
            running=lambda: True,
            multiple=lambda _s, _g=None: False,
            budget_s=6.0,
            combat_config=c_cfg,
            nav3d=nav,
            clock=clock,
            sleep=sleep,
            lease_type=_FakeLease,
        )
        # Verify nav3d probed both sides and VK_A was NEVER pressed!
        self.assertGreaterEqual(len(nav.probed), 2)
        self.assertNotIn((VK_A, True), sent)
        self.assertIn((VK_D, True), sent)


class TestHR035MilestoneMailPersistenceAndParityGate(unittest.TestCase):
    """HR-035: last_mail_level persistence in char_baselines.json & parity_gate warning."""

    def test_last_mail_level_persistence_preserves_baseline_and_blocks_mock_guids(self):
        import tempfile
        from pathlib import Path
        from wowclient.field_session import (
            load_char_baseline,
            load_char_mail_level,
            save_char_baseline,
            save_char_mail_level,
        )

        guid = '0x0000000000000077'
        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / 'char_baselines.json'
            self.assertIsNone(load_char_mail_level(guid, baseline_store_path=store))

            # Persist baseline_max_health first, then last_mail_level -> both preserved!
            self.assertTrue(save_char_baseline(guid, 680, baseline_store_path=store, updated_at=100.0))
            self.assertTrue(save_char_mail_level(guid, 30, baseline_store_path=store, updated_at=120.0))
            self.assertEqual(load_char_baseline(guid, baseline_store_path=store), 680)
            self.assertEqual(load_char_mail_level(guid, baseline_store_path=store), 30)

            # Updating baseline_max_health later MUST NOT erase last_mail_level!
            self.assertTrue(save_char_baseline(guid, 860, baseline_store_path=store, updated_at=200.0))
            self.assertEqual(load_char_baseline(guid, baseline_store_path=store), 860)
            self.assertEqual(load_char_mail_level(guid, baseline_store_path=store), 30)

            # Reject mock / invalid GUIDs to prevent polluting char_baselines.json.
            for bad_guid in (None, False, 0, '0', '0x0', '0x0000000000000000', '<MagicMock id="1">'):
                self.assertFalse(save_char_mail_level(bad_guid, 30, baseline_store_path=store))

    def test_validate_live_character_parity_emits_milestone_mail_unclaimed_lv30_and_clears_after_claim(self):
        import tempfile
        from pathlib import Path
        from wowclient.field_session import save_char_mail_level
        from wowclient.parity_gate import validate_live_character_parity

        guid = '0x0000000000000030'
        base_state = {
            'player_guid': guid,
            'level': 32,
            'max_health': 720,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'extra_buff_telemetry': True,
            'has_unspent_talents': False,
            'known_spells': (7302, 1459, 1463, 12472),
        }

        with tempfile.TemporaryDirectory() as td:
            store = Path(td) / 'char_baselines.json'

            # 1) No persisted last_mail_level at Lv32 -> non-blocking warning milestone_mail_unclaimed_lv30!
            res_unclaimed = validate_live_character_parity(
                base_state,
                profile_name='stv-32-34',
                expected_max_health=720,
                baseline_store_path=store,
            )
            self.assertTrue(res_unclaimed['ok'], 'HR-035 mail warning must not hard-block emergency rescue')
            warn_codes = [w['code'] for w in res_unclaimed['warnings']]
            self.assertIn('milestone_mail_unclaimed_lv30', warn_codes)
            self.assertEqual(res_unclaimed['checks']['milestone_mail']['status'], 'warning')
            self.assertEqual(res_unclaimed['checks']['milestone_mail']['due_milestone'], 30)
            self.assertEqual(res_unclaimed['checks']['milestone_mail']['last_mail_level'], 0)

            # 2) Persisted last_mail_level=20 (< 30) still warns milestone_mail_unclaimed_lv30!
            self.assertTrue(save_char_mail_level(guid, 20, baseline_store_path=store))
            res_lv20 = validate_live_character_parity(
                base_state,
                profile_name='stv-32-34',
                expected_max_health=720,
                baseline_store_path=store,
            )
            self.assertTrue(res_lv20['ok'])
            self.assertIn('milestone_mail_unclaimed_lv30', [w['code'] for w in res_lv20['warnings']])
            self.assertEqual(res_lv20['checks']['milestone_mail']['last_mail_level'], 20)

            # 3) After claiming Lv30 gear mail -> warning clears cleanly!
            self.assertTrue(save_char_mail_level(guid, 30, baseline_store_path=store))
            res_claimed = validate_live_character_parity(
                base_state,
                profile_name='stv-32-34',
                expected_max_health=720,
                baseline_store_path=store,
            )
            self.assertTrue(res_claimed['ok'])
            self.assertEqual(res_claimed['warnings'], [])
            self.assertEqual(res_claimed['checks']['milestone_mail']['status'], 'ok')
            self.assertEqual(res_claimed['checks']['milestone_mail']['last_mail_level'], 30)

            # 4) Upon reaching Lv40 with last_mail_level=30 -> warns milestone_mail_unclaimed_lv40!
            lv40_state = dict(base_state, level=40)
            res_lv40 = validate_live_character_parity(
                lv40_state,
                profile_name='tanaris-40-43',
                expected_max_health=720,
                baseline_store_path=store,
            )
            self.assertTrue(res_lv40['ok'])
            self.assertIn('milestone_mail_unclaimed_lv40', [w['code'] for w in res_lv40['warnings']])

            # 5) Below Lv10 -> skipped with zero warnings!
            lv9_state = dict(base_state, level=9)
            res_lv9 = validate_live_character_parity(
                lv9_state,
                expected_max_health=720,
                baseline_store_path=store,
            )
            self.assertTrue(res_lv9['ok'])
            self.assertEqual(res_lv9['checks']['milestone_mail']['status'], 'skipped')
            self.assertEqual(res_lv9['checks']['milestone_mail']['reason'], 'below_level_10')

    def test_global_wand_finisher_enabled_and_hr026_unverified_unlock_rejected(self):
        """HR-034 global wand_finisher enabled in action_bar_profile.json (covers walk/guard/recover)
        and HR-026 unlock_flight_master strictly requires taxi_frame_verified=True."""
        from types import SimpleNamespace
        from unittest import mock
        from wowclient import town
        from wowclient.constants import load_live_wand_finisher_config

        wf = load_live_wand_finisher_config()
        self.assertTrue(wf.enabled)
        self.assertEqual(wf.wand_key, 'Shift+1')
        self.assertTrue(wf.auto_repeat_shoot)
        self.assertGreater(wf.projectile_wait_s, 0.0)

        from wowclient.wand_finisher import should_wait_for_projectile_before_wand

        # Live HR-034 config waits for in-flight Frostbolt when landing could kill or enter 2-wand band,
        # and strictly skips wait on high-HP mobs, ADD, or low player HP.
        st_in_band = dict(
            level=35, health=1020, max_health=1020, combat=True, dead=False,
            chat_open=False, game_menu=False, target_exists=True, target_dead=False,
            target_attackable=True, spell_range=1, target_distance=24.0,
            target_health=310, target_max_health=1403,
        )
        ok_w, thresh_w = should_wait_for_projectile_before_wand(
            st_in_band, wf, observed_bolt_dmg=250.0, fire_blast_ready=False, attacker_count=1
        )
        self.assertTrue(ok_w)
        self.assertGreaterEqual(thresh_w, 380)
        self.assertFalse(
            should_wait_for_projectile_before_wand(
                dict(st_in_band, target_health=950), wf, observed_bolt_dmg=250.0
            )[0]
        )
        self.assertFalse(
            should_wait_for_projectile_before_wand(
                st_in_band, wf, observed_bolt_dmg=250.0, attacker_count=2
            )[0]
        )
        self.assertFalse(
            should_wait_for_projectile_before_wand(
                dict(st_in_band, health=450), wf, observed_bolt_dmg=250.0
            )[0]
        )

        # Unverified TaxiFrame (even with close_after=False / --keep-open) must NOT return 'unlocked'
        st_no_taxi = dict(
            sequence=10, game_ms=1000, health=662, max_health=662, power=2000,
            combat=False, dead=False, pos_x=0.3822, pos_y=0.0410, facing=4.7,
            zone_hash=7960, protocol=22, taxi_telemetry=True,
            taxi_frame_shown=False, taxi_gossip_shown=False, taxi_node_count=0,
        )
        rt = mock.Mock(running=True, latest=st_no_taxi)
        rt.io = SimpleNamespace(capture=lambda *_a, **_k: None)
        rt.telemetry = SimpleNamespace(capture=lambda: None)
        with mock.patch.object(town, 'interact_with_target_npc', return_value=dict(ok=True, reason='interacted', state=st_no_taxi)), \
             mock.patch.object(town, '_read_advancing', return_value=st_no_taxi):
            res = town.unlock_flight_master(rt, node='rebel_camp', close_after=False)
        self.assertEqual(res['result'], 'unlocked_unverified_close')
        self.assertFalse(res['taxi_frame_verified'])

    def test_hr037_default_flag_preserves_patrol_and_equip_bags_auto_empty_slot_policy(self):
        """HR-037 defaults to False for patrol grinding; `equip-bags` CLI + auto empty-slot policy."""
        import inspect
        from wowclient.cli import build_parser
        from wowclient.combat import _two_mob_kite_back_heading, engage_single_target, handle_ambush
        from wowclient.town_zero_chat_ops import equip_bags_builtin

        # HR-037 default MUST stay False so wilderness patrol keeps Winterfall 180° back-off.
        for fn in (_two_mob_kite_back_heading, engage_single_target, handle_ambush):
            sig = inspect.signature(fn)
            self.assertIn('transit_forward_escape', sig.parameters)
            self.assertIs(sig.parameters['transit_forward_escape'].default, False)

        # CLI `equip-bags` parser sanity check.
        args = build_parser().parse_args(['equip-bags', '--item-ids', '7691,7731,9491'])
        self.assertEqual(args.item_ids, '7691,7731,9491')

        # Auto scan without --item-ids: when paperdoll has empty slots, equips compatible items
        # and isolates incompatible failure without blocking the rest.
        worn = {sid: (1000 + sid if sid not in (1, 2, 10) else 0) for sid in range(1, 20)}
        char_shown = [False]
        open_mask = [0]
        bag_entries = [
            {"bag": 1, "slot": 1, "frame_idx": 2, "item_idx": 16, "item_id": 99999, "locked": False},  # incompatible mail
            {"bag": 1, "slot": 2, "frame_idx": 2, "item_idx": 15, "item_id": 7691, "locked": False},   # head
            {"bag": 1, "slot": 3, "frame_idx": 2, "item_idx": 14, "item_id": 1005, "locked": False},   # already worn
        ]

        class _Probe:
            def read_status(self, **_kw):
                return {
                    "char_shown": char_shown[0],
                    "merchant_shown": False,
                    "mail_shown": False,
                    "popup_shown": False,
                    "popup_xy": (0, 0),
                    "cursor_type": 0,
                    "cursor_item_id": 0,
                    "open_bags_mask": open_mask[0],
                }

            def read_paperdoll(self, **_kw):
                return {sid: {"slot_id": sid, "worn_item_id": wid, "raw_xy": (150, 300)} for sid, wid in worn.items()}

            def read_equippable_bag_items(self, **_kw):
                return [
                    dict(e, raw_xy=(1350, 420) if (open_mask[0] & (1 << e["bag"])) else (0, 0))
                    for e in bag_entries
                    if e["item_id"] not in worn.values() or e["item_id"] == 1005
                ]

        def _toggle_bag(b):
            open_mask[0] ^= (1 << int(b))
            return {"ok": True, "bag": int(b)}

        def _rclick(_xy, iid):
            if iid == 7691:
                worn[1] = 7691
            # 99999 intentionally stays unequipped (class incompatible)
            return True

        res = equip_bags_builtin(
            _Probe(),
            click_raw_fn=lambda *_a: True,
            right_click_raw_fn=_rclick,
            read_state_fn=lambda: {"max_health": 662 + (40 if worn[1] == 7691 else 0)},
            toggle_char_fn=lambda: char_shown.__setitem__(0, not char_shown[0]),
            toggle_bag_fn=_toggle_bag,
            item_ids=None,
            auto_all=False,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual([e["item_id"] for e in res["equipped_items"]], [7691])
        skipped_map = {s["item_id"]: s["reason"] for s in res["skipped_items"]}
        self.assertEqual(skipped_map.get(1005), "already_worn")
        self.assertEqual(skipped_map.get(99999), "equip_unverified_or_class_incompatible")
        self.assertEqual(open_mask[0], 0)

    def test_stv_nesingwary_32_34_new_and_34_36_registration_and_parity_gate(self):
        """New STV 32-34 new & 34-36 profiles pass CLI, HR-030, HR-031, HR-033, wand & parity gate."""
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_STRANGLETHORN
        from wowclient.field_session import FIELD_PROFILES, load_field_profile
        from wowclient.parity_gate import COASTAL_WATER_PROFILES, validate_field_session_parity

        expected = {
            'stv-nesingwary-32-34-new': {
                'patrol_id': '53aaf0f86cb24c93a95fc2aee114a2ba',
                'n_points': 18,
                'target_levels': [32, 35],
                'target_hp': 2600,
            },
            'stv-nesingwary-34-36': {
                'patrol_id': 'ee4156d522052ffd9e31e0c4e14e367a',
                'n_points': 31,
                'target_levels': [33, 36],
                'target_hp': 2800,
            },
            'stv-nesingwary-34-36-new': {
                'patrol_id': 'c8a32d6951d1d5b95f293f7f06006e61',
                'n_points': 25,
                'target_levels': [33, 36],
                'target_hp': 2800,
            },
        }
        parser = build_parser()
        for pname, spec in expected.items():
            self.assertIn(pname, FIELD_PROFILES)
            self.assertIn(pname, COASTAL_WATER_PROFILES)
            cli_args = parser.parse_args(['field-session', '--profile', pname])
            self.assertEqual(cli_args.profile, pname)

            prof = load_field_profile(pname)
            self.assertEqual(prof['zone_hash'], HASH_ZONE_STRANGLETHORN)
            self.assertEqual(prof['route'], 'stv_nesingwary_30_36_v1.json')
            self.assertEqual(prof['patrol_id'], spec['patrol_id'])
            self.assertEqual(len(prof['world']), spec['n_points'])
            self.assertEqual(prof['target_levels'], spec['target_levels'])
            self.assertEqual(prof['target_hp'], spec['target_hp'])
            self.assertTrue(prof['wand_finisher_enabled'])
            self.assertEqual(prof['safe_anchor_world_xy'], [-11609.3, -52.95])
            self.assertEqual(len(prof['escape_paths']), 2)
            self.assertGreaterEqual(len(prof['danger_exclusion_boxes_world']), 3)
            self.assertEqual(len(prof['boxes']), len(prof['danger_exclusion_boxes_world']))
            if pname == 'stv-nesingwary-34-36-new':
                self.assertTrue(prof['disable_chase'])
                for mob in ("Sin'Dall", 'Gluggle', 'Elder Saltwater Crocolisk', 'Murkgill Oracle', 'Murkgill Lord'):
                    self.assertIn(mob, prof.get('excluded_mob_names') or ())
                world_pts = [list(p) for p in prof['world']]
                self.assertEqual(prof['escape_paths'][0]['waypoints_world'][:16], list(reversed(world_pts[:16])))
                self.assertEqual(prof['escape_paths'][1]['waypoints_world'][:25], list(reversed(world_pts)))

            ov = {
                k: (parse_key_spec(v, default=None) if k.endswith('_key') else v)
                for k, v in (prof.get('action_bar_overrides') or {}).items()
            }
            bar = load_live_action_bar_config(**ov)
            gate = validate_field_session_parity(prof, action_bar=bar, turn_mode='mouse_rmb')
            self.assertTrue(gate['ok'], f'{pname} failed parity gate: {gate}')

            # HR-031 regression guard: clearing coastal/cliff exclusion boxes must fail parity gate
            bad_ex = copy.deepcopy(prof)
            bad_ex['boxes'] = ()
            bad_ex['danger_exclusion_boxes_world'] = []
            r_ex = validate_field_session_parity(bad_ex, action_bar=bar, turn_mode='mouse_rmb')
            self.assertFalse(r_ex['ok'])
            self.assertIn('coastal_profile_missing_exclusions', [e['code'] for e in r_ex['errors']])

            # HR-030 regression guard: reversing an escape_path away from Nesingwary safe anchor must fail
            bad_ep = copy.deepcopy(prof)
            ep0 = dict(bad_ep['escape_paths'][0])
            ep0['waypoints_world'] = list(reversed(ep0['waypoints_world']))
            bad_ep['escape_paths'] = (ep0,)
            r_ep = validate_field_session_parity(bad_ep, action_bar=bar, turn_mode='mouse_rmb')
            self.assertFalse(r_ep['ok'])
            self.assertIn('escape_path_away_from_safe_anchor', [e['code'] for e in r_ep['errors']])

    def test_dustwallow_36_38_and_39_41_ooze_parity_and_hr026_theramore(self):
        from wowclient.cli import build_parser
        from wowclient.constants import HASH_ZONE_DUSTWALLOW
        from wowclient.parity_gate import COASTAL_WATER_PROFILES
        from wowclient.town import FLIGHT_MASTER_PROFILES

        expected = {
            'dustwallow-36-38': {
                'route': 'dustwallow_36_38_v1.json',
                'patrol_id': 'f7faf78f23beedb45fa25b9f657d41ac',
                'n_points': 32,
                'target_levels': [36, 40],
                'target_hp': 2600,
                'coastal': False,
                'excluded_sample': ('Brackenwall Enforcer', 'Grimtotem Earthbinder', 'Shardi'),
            },
            'dustwallow-39-41-ooze': {
                'route': 'dustwallow_39_41_ooze_v1.json',
                'patrol_id': 'patrol-1',
                'n_points': 42,
                'target_levels': [38, 43],
                'target_hp': 2800,
                'coastal': True,
                'excluded_sample': ('The Rot', 'Ripscale', 'Hayoc', 'Grimtotem Earthbinder'),
            },
        }
        parser = build_parser()
        for pname, spec in expected.items():
            self.assertIn(pname, FIELD_PROFILES)
            if spec['coastal']:
                self.assertIn(pname, COASTAL_WATER_PROFILES)
            cli_args = parser.parse_args(['field-session', '--profile', pname])
            self.assertEqual(cli_args.profile, pname)

            prof = load_field_profile(pname)
            self.assertEqual(prof['zone_hash'], HASH_ZONE_DUSTWALLOW)
            self.assertEqual(prof['route'], spec['route'])
            self.assertEqual(prof['patrol_id'], spec['patrol_id'])
            self.assertEqual(len(prof['world']), spec['n_points'])
            self.assertEqual(prof['target_levels'], spec['target_levels'])
            self.assertEqual(prof['target_hp'], spec['target_hp'])
            self.assertTrue(prof['wand_finisher_enabled'])
            self.assertTrue(prof['disable_chase'])
            self.assertEqual(prof['safe_anchor_world_xy'], [-3828.88, -4517.51])
            self.assertEqual(len(prof['escape_paths']), 2)
            self.assertGreaterEqual(len(prof['danger_exclusion_boxes_world']), 3)
            for mob in spec['excluded_sample']:
                self.assertIn(mob, prof.get('excluded_mob_names') or ())

            ov = {
                k: (parse_key_spec(v, default=None) if k.endswith('_key') else v)
                for k, v in (prof.get('action_bar_overrides') or {}).items()
            }
            bar = load_live_action_bar_config(**ov)
            gate = validate_field_session_parity(prof, action_bar=bar, turn_mode='mouse_rmb')
            self.assertTrue(gate['ok'], f'{pname} failed parity gate: {gate}')

            # HR-030 guard: reversing escape_path away from Theramore Baldruc must fail
            bad_ep = copy.deepcopy(prof)
            ep0 = dict(bad_ep['escape_paths'][0])
            ep0['waypoints_world'] = list(reversed(ep0['waypoints_world']))
            bad_ep['escape_paths'] = (ep0,)
            r_ep = validate_field_session_parity(bad_ep, action_bar=bar, turn_mode='mouse_rmb')
            self.assertFalse(r_ep['ok'])
            self.assertIn('escape_path_away_from_safe_anchor', [e['code'] for e in r_ep['errors']])

            if spec['coastal']:
                bad_ex = copy.deepcopy(prof)
                bad_ex['boxes'] = ()
                bad_ex['danger_exclusion_boxes_world'] = []
                r_ex = validate_field_session_parity(bad_ex, action_bar=bar, turn_mode='mouse_rmb')
                self.assertFalse(r_ex['ok'])
                self.assertIn('coastal_profile_missing_exclusions', [e['code'] for e in r_ex['errors']])

        # HR-026 guard: Theramore Baldruc has dynamic face_heading (None) and valid taxi_node_id=32
        baldruc = FLIGHT_MASTER_PROFILES['theramore']
        self.assertEqual(baldruc.npc_name, 'Baldruc')
        self.assertEqual(baldruc.taxi_node_id, 32)
        self.assertIsNone(baldruc.face_heading)

        # HR-038 / dustwallow-36-38 live-verified :8817 entry path (`入场路线 1`, 43 pts, water transit)
        from wowclient.field_session import plan_entry_path_transit

        prof36 = load_field_profile('dustwallow-36-38')
        self.assertTrue(prof36.get('entry_path_passive_transit'))
        self.assertTrue(prof36.get('entry_path_allow_water'))
        entry_names = [ep['name'] for ep in (prof36.get('entry_paths') or ())]
        self.assertIn('入场路线 1', entry_names)
        entry1 = next(ep for ep in prof36['entry_paths'] if ep['name'] == '入场路线 1')
        self.assertEqual(len(entry1['waypoints_world']), 43)
        ep_transit = plan_entry_path_transit(
            (-3657.8, -4371.9),
            prof36['entry_paths'],
            prof36['world'],
            zone=prof36['zone_hash'],
        )
        self.assertGreaterEqual(len(ep_transit), 40)


class TestActionBarSlotAuditParityGateCheckH(unittest.TestCase):
    """Check (h) `action_bar_slot_audit` in `validate_live_character_parity`."""

    def test_backwards_compatible_skip_when_no_observed_slots_or_probe_slot(self):
        from wowclient.parity_gate import validate_live_character_parity

        st = {
            'level': 38,
            'max_health': 820,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'extra_buff_telemetry': True,
            'has_unspent_talents': False,
            'known_spells': [168, 7302, 6117, 1459, 1463, 12472],
        }
        res = validate_live_character_parity(
            st,
            profile_name='dustwallow-36-38',
            expected_max_health=820,
            last_mail_level=30,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['warnings'], [])
        self.assertEqual(res['checks']['action_bar_slot_audit']['status'], 'skipped')
        self.assertEqual(res['checks']['action_bar_slot_audit']['reason'], 'no_observed_action_slots')

    def test_check_h_emits_non_blocking_warnings_for_asf_lv38_and_lv40_slot_mismatches(self):
        from wowclient.parity_gate import validate_live_character_parity

        # Asf Lv38 live defects: F7 empty, 6=Conjure Water(6127), F2=Frost Armor(168), 2=Arcane Explosion(1449)
        st38 = {
            'level': 38,
            'max_health': 820,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'extra_buff_telemetry': True,
            'has_unspent_talents': False,
            'consumable_sync_telemetry': True,
            'gem_known_mask': 0b110000,
            'gem_stock_mask': 0,
            'highest_water_rank_idx': 5,
            'highest_food_rank_idx': 5,
            'known_spells': [116, 120, 122, 133, 168, 759, 1459, 1463, 1953, 2136, 6117, 6143, 7302, 12051, 12472],
        }
        obs38 = {
            67: (0, 0),      # F7 empty
            6: (2, 6127),    # 6 wrong Conjure Water spell
            62: (2, 168),    # F2 outdated Frost Armor
            2: (2, 1449),    # 2 Arcane Explosion instead of Mage Armor
            9: (1, 3772),    # 9 outdated Spring Water
            10: (1, 8075),   # 0 up-to-date Sourdough
        }
        res38 = validate_live_character_parity(
            st38,
            profile_name='dustwallow-36-38',
            expected_max_health=820,
            last_mail_level=30,
            observed_action_slots=obs38,
        )
        # MUST NOT hard-block emergency rescue!
        self.assertTrue(res38['ok'], res38)
        self.assertEqual(res38['errors'], [])
        chk = res38['checks']['action_bar_slot_audit']
        self.assertEqual(chk['status'], 'warning')
        self.assertTrue(chk['plan']['zero_typing'])
        warn_codes = [w['code'] for w in res38['warnings']]
        for expected_code in (
            'slot67_missing_conjure_mana_gem',
            'slot6_wrong_spell_instead_of_mana_gem',
            'slot62_outdated_frost_armor_when_ice_armor_known',
            'slot2_missing_mage_armor',
            'slot9_outdated_water',
        ):
            self.assertIn(expected_code, warn_codes)

        # Lv40 with empty slot 5 -> explicit non-blocking warning `slot5_missing_ice_barrier_lv40`
        st40 = dict(st38, level=40, known_spells=st38['known_spells'] + [11426])
        obs40 = {
            67: (2, 3552),
            6: (1, 5513),
            62: (2, 7302),
            2: (2, 6117),
            5: (0, 0),
            9: (1, 8077),
            10: (1, 8075),
        }
        res40 = validate_live_character_parity(
            st40,
            profile_name='tanaris-40-43',
            expected_max_health=820,
            last_mail_level=40,
            observed_action_slots=obs40,
        )
        self.assertTrue(res40['ok'])
        self.assertEqual([w['code'] for w in res40['warnings']], ['slot5_missing_ice_barrier_lv40'])

        # Clean Lv40 bar -> Check (h) status == 'ok' and zero warnings
        obs40_clean = {**obs40, 5: (2, 11426)}
        res40_ok = validate_live_character_parity(
            st40,
            profile_name='tanaris-40-43',
            expected_max_health=820,
            last_mail_level=40,
            observed_action_slots=obs40_clean,
        )
        self.assertTrue(res40_ok['ok'])
        self.assertEqual(res40_ok['warnings'], [])
        self.assertEqual(res40_ok['checks']['action_bar_slot_audit']['status'], 'ok')

    def test_check_h_auto_audits_single_state_action_slot_probe_slot(self):
        from wowclient.parity_gate import validate_live_character_parity

        st_probe67 = {
            'level': 38,
            'max_health': 820,
            'nameplate_cvar_telemetry': True,
            'enemy_nameplates_on': True,
            'extra_buff_telemetry': True,
            'has_unspent_talents': False,
            'consumable_sync_telemetry': True,
            'gem_known_mask': 0b110000,
            'known_spells': [168, 759, 6117, 7302, 1459, 1463, 12472],
            'action_slot_probe_slot': 67,
            'action_slot_probe_kind': 0,
            'action_slot_probe_id': 0,
        }
        res67 = validate_live_character_parity(
            st_probe67,
            profile_name='dustwallow-36-38',
            expected_max_health=820,
            last_mail_level=30,
        )
        self.assertTrue(res67['ok'])
        self.assertEqual([w['code'] for w in res67['warnings']], ['slot67_missing_conjure_mana_gem'])
        self.assertEqual(res67['checks']['action_bar_slot_audit']['checked_slots'], [67])

        st_probe6 = dict(
            st_probe67,
            action_slot_probe_slot=6,
            action_slot_probe_kind=2,
            action_slot_probe_id=6127,
        )
        res6 = validate_live_character_parity(
            st_probe6,
            profile_name='dustwallow-36-38',
            expected_max_health=820,
            last_mail_level=30,
        )
        self.assertTrue(res6['ok'])
        self.assertEqual([w['code'] for w in res6['warnings']], ['slot6_wrong_spell_instead_of_mana_gem'])
        self.assertEqual(res6['checks']['action_bar_slot_audit']['checked_slots'], [6])


class TestCampaignStagesSSOTParityGate(unittest.TestCase):
    def test_production_campaign_stages_v1_passes_hard_gate(self):
        from wowclient.parity_gate import validate_campaign_stages_parity

        res = validate_campaign_stages_parity(raise_on_error=True)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['schema_version'], 1)
        self.assertEqual(res['campaign_id'], 'alliance_human_mage_1_60')
        self.assertGreaterEqual(res['stage_count'], 15)
        self.assertEqual(res['errors'], [])

    def test_campaign_stages_gate_rejects_bad_fk_gaps_overlaps_hr022_and_ssot_copy(self):
        import tempfile
        from wowclient.parity_gate import validate_campaign_stages_parity

        prod_stages_path = Path(__file__).resolve().parent / 'wowclient' / 'campaign_stages_v1.json'
        base_doc = json.loads(prod_stages_path.read_text(encoding='utf-8'))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)

            def _write_and_validate(doc, **kw):
                p = tmp / 'campaign_stages_test.json'
                p.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding='utf-8')
                return validate_campaign_stages_parity(p, **kw)

            # 1. Unknown zone_key -> error
            d_zone = copy.deepcopy(base_doc)
            d_zone['stages'][1]['zone_key'] = 'nonexistent-zone'
            r_zone = _write_and_validate(d_zone)
            self.assertFalse(r_zone['ok'])
            self.assertIn('campaign_stage_unknown_zone_key', [e['code'] for e in r_zone['errors']])

            # 2. Unknown field_profile (missing from field_sessions_v1.json and FIELD_PROFILES) -> error
            d_fp = copy.deepcopy(base_doc)
            d_fp['stages'][1]['field_profile'] = 'bogus-profile-99'
            r_fp = _write_and_validate(d_fp)
            self.assertFalse(r_fp['ok'])
            codes_fp = [e['code'] for e in r_fp['errors']]
            self.assertIn('campaign_stage_unknown_field_session_profile', codes_fp)
            self.assertIn('campaign_stage_unregistered_field_profile', codes_fp)

            # 3. Zone/profile mismatch (assigning westfall profile to elwynn-forest stage) -> error
            d_zm = copy.deepcopy(base_doc)
            d_zm['stages'][1]['field_profile'] = 'westfall-10-15'
            r_zm = _write_and_validate(d_zm)
            self.assertFalse(r_zm['ok'])
            self.assertIn('campaign_stage_zone_profile_mismatch', [e['code'] for e in r_zm['errors']])

            # 4. Level gap (remove Lv27 stage) -> error
            d_gap = copy.deepcopy(base_doc)
            d_gap['stages'] = [s for s in d_gap['stages'] if s['stage_id'] != 'duskwood_27_27']
            r_gap = _write_and_validate(d_gap)
            self.assertFalse(r_gap['ok'])
            self.assertIn('campaign_level_gap', [e['code'] for e in r_gap['errors']])

            # 5. Level overlap (make elwynn_04_10 cover Lv10 too) -> error
            d_ov = copy.deepcopy(base_doc)
            d_ov['stages'][1]['level_max'] = 10
            r_ov = _write_and_validate(d_ov)
            self.assertFalse(r_ov['ok'])
            self.assertIn('campaign_level_overlap', [e['code'] for e in r_ov['errors']])

            # 6. Verified level 1..60 with null field_profile (including Lv1-3 Northshire!) -> error
            d_null = copy.deepcopy(base_doc)
            d_null['stages'][0]['field_profile'] = None
            r_null = _write_and_validate(d_null)
            self.assertFalse(r_null['ok'])
            self.assertIn('campaign_verified_level_missing_profile', [e['code'] for e in r_null['errors']])

            d_null_lv4 = copy.deepcopy(base_doc)
            d_null_lv4['stages'][1]['field_profile'] = None
            r_null_lv4 = _write_and_validate(d_null_lv4)
            self.assertFalse(r_null_lv4['ok'])
            self.assertIn('campaign_verified_level_missing_profile', [e['code'] for e in r_null_lv4['errors']])

            # 7. HR-022 level mismatch (stage levels exceed field_profile target_levels) -> error
            d_hr22 = copy.deepcopy(base_doc)
            # elwynn-fs target_levels is [4, 10]; stretching stage to 12 violates HR-022!
            d_hr22['stages'][1]['level_max'] = 12
            d_hr22['stages'][2]['level_min'] = 13
            r_hr22 = _write_and_validate(d_hr22)
            self.assertFalse(r_hr22['ok'])
            self.assertIn('campaign_stage_hr022_level_mismatch', [e['code'] for e in r_hr22['errors']])

            # 8. HR-033 Iron Law 1 violation: copied target_hp / points inside campaign_stages_v1.json -> error
            d_ssot = copy.deepcopy(base_doc)
            d_ssot['stages'][1]['target_hp'] = 420
            d_ssot['stages'][1]['points'] = [[0.5, 0.5]]
            r_ssot = _write_and_validate(d_ssot)
            self.assertFalse(r_ssot['ok'])
            self.assertIn('campaign_stage_ssot_violation', [e['code'] for e in r_ssot['errors']])

            # 9. Riding milestone marked required=True -> error + raise_on_error raises ValueError
            d_ride = copy.deepcopy(base_doc)
            d_ride['optional_riding_milestones'][0]['required'] = True
            r_ride = _write_and_validate(d_ride)
            self.assertFalse(r_ride['ok'])
            self.assertIn('campaign_riding_milestone_must_be_optional', [e['code'] for e in r_ride['errors']])
            with self.assertRaises(ValueError):
                _write_and_validate(d_ride, raise_on_error=True)

    def test_northshire_1_4_profile_route_schema_hr039_and_zero_null_lv1_to_60(self):
        from wowclient.constants import HASH_ZONE_ELWYNN_FOREST
        from wowclient.field_session import FIELD_PROFILES, load_field_profile
        from wowclient.parity_gate import validate_campaign_stages_parity, validate_field_session_parity
        from wowclient.rotation_composer import resolve_combat_rotation_config

        self.assertIn('elwynn-northshire-1-4', FIELD_PROFILES)
        prof = load_field_profile('elwynn-northshire-1-4')
        self.assertEqual(prof['zone_hash'], HASH_ZONE_ELWYNN_FOREST)
        self.assertEqual(prof['route'], 'elwynn_northshire_1_4_v1.json')
        self.assertEqual(prof['target_levels'], [1, 5])
        self.assertEqual(prof['target_hp'], 120)
        self.assertEqual(prof['pull_delta'], 1)
        self.assertEqual(prof['ambush_delta'], 2)
        self.assertEqual(prof['rest_target_mana_pct'], 92)
        self.assertFalse(prof['wand_finisher_enabled'])
        self.assertEqual(prof['safe_anchor_world_xy'], [-8920.0, -135.0])
        self.assertTrue(prof['validation']['ok'], prof['validation'])
        self.assertEqual(prof['validation']['exclusion_hits'], 0)
        self.assertLessEqual(prof['validation']['max_slope_deg'], 18.0)

        gate = validate_field_session_parity(prof, turn_mode='mouse_rmb')
        self.assertTrue(gate['ok'], gate)

        # Canonical route JSON schema & HR-038 metadata check
        route_path = Path(__file__).resolve().parent / 'wowclient' / 'routes' / 'elwynn_northshire_1_4_v1.json'
        route_doc = json.loads(route_path.read_text(encoding='utf-8'))
        for key in (
            'waypoints_world', 'waypoints_norm', 'perimeter_yd', 'world_bbox',
            'z_range', 'max_abs_slope_deg', 'safe_escape_anchor', 'target_mobs', 'risk_notes',
        ):
            self.assertIn(key, route_doc, f'missing canonical key {key}')
        self.assertEqual(len(route_doc['waypoints_world']), len(route_doc['waypoints_norm']))
        self.assertGreaterEqual(len(route_doc['waypoints_world']), 12)
        self.assertLessEqual(route_doc['max_abs_slope_deg'], 18.0)
        self.assertEqual(route_doc['exclusion_hits'], 0)
        self.assertEqual(route_doc['detour_bad_edge_count'], 0)
        self.assertEqual(route_doc['route_library_map'], 'elwynn')
        self.assertEqual(route_doc['route_library_name'], 'elwynn_northshire_1_4_v1')

        # HR-039 lv1_4 rotation composition: Fireball primary (prefer_frostbolt=False), wand disabled
        composed = resolve_combat_rotation_config(
            level=2,
            zone_profile=prof,
            known_spells={133, 168},  # Fireball R1, Frost Armor R1
        )
        self.assertEqual(composed['resolved_tier'], 'lv1_4')
        self.assertFalse(composed['effective_bar'].prefer_frostbolt)
        self.assertFalse(composed['effective_flags']['prefer_frostbolt'])
        self.assertFalse(composed['effective_wand_cfg'].enabled)

        # 100% Lv1->60 zero-null coverage with zero pending_northshire_route stages
        stages_doc = json.loads(
            (Path(__file__).resolve().parent / 'wowclient' / 'campaign_stages_v1.json').read_text(encoding='utf-8')
        )
        self.assertTrue(all(st.get('field_profile') is not None for st in stages_doc['stages']))
        self.assertFalse(any(st.get('status') == 'pending_northshire_route' for st in stages_doc['stages']))
        ns_stage = next(st for st in stages_doc['stages'] if st['stage_id'] == 'elwynn_northshire_01_04')
        self.assertEqual(ns_stage['field_profile'], 'elwynn-northshire-1-4')
        self.assertEqual(ns_stage['status'], 'verified_offline')
        res = validate_campaign_stages_parity(required_verified_level_range=(1, 60), raise_on_error=True)
        self.assertTrue(res['ok'], res)


class TestPhase4B1Lv47To60RouteHardeningParity(unittest.TestCase):
    """Phase 4B-1 Lv47-60 field route, Winterspring .vmap exclusion, WPL new2 & Tanaris hygiene gates."""

    def test_winterspring_vmap_exclusions_and_clean_profiles_parity(self):
        from wowclient.constants import HASH_ZONE_WINTERSPRING, load_live_action_bar_config
        from wowclient.field_session import load_field_profile
        from wowclient.nav3d import path_exclusion_hits

        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'
        excl_path = routes_dir / 'winterspring_vmap_exclusions.json'
        self.assertTrue(excl_path.is_file(), 'winterspring_vmap_exclusions.json missing')
        excl_doc = json.loads(excl_path.read_text(encoding='utf-8'))
        self.assertEqual(excl_doc['map_id'], 1)
        self.assertEqual(excl_doc['world_box'], [6500, 7900, -5200, -4300])
        self.assertGreaterEqual(len(excl_doc['exclusions']), 1000)
        self.assertTrue(all(str(e['id']).startswith('ws_vmap_') for e in excl_doc['exclusions']))

        bar = load_live_action_bar_config()
        p1_doc = json.loads((routes_dir / 'winterspring_fs_patrol1_draft_v1.json').read_text(encoding='utf-8'))
        p58_doc = json.loads((routes_dir / 'winterspring_fs_patrol58_draft_v1.json').read_text(encoding='utf-8'))

        for prof_name, doc, lib_name in (
            ('winterspring-fs-1', p1_doc, 'winterspring_fs_patrol1_v1'),
            ('winterspring-fs-58', p58_doc, 'winterspring_fs_patrol58_v1'),
        ):
            with self.subTest(profile=prof_name):
                prof = load_field_profile(prof_name)
                self.assertEqual(prof['zone_hash'], HASH_ZONE_WINTERSPRING)
                self.assertEqual(len(prof['exclusions']), len(excl_doc['exclusions']))
                self.assertTrue(all(str(e['id']).startswith('ws_vmap_') for e in prof['exclusions']))
                self.assertTrue(prof['validation']['ok'], prof['validation'])
                self.assertEqual(prof['validation']['exclusion_hits'], 0)
                self.assertLessEqual(prof['validation']['max_slope_deg'], 24.0)
                self.assertGreaterEqual(len(prof['entry_paths']), 1)
                self.assertGreaterEqual(len(prof['escape_paths']), 1)
                self.assertIsNotNone(prof['escape'])
                gate = validate_field_session_parity(prof, action_bar=bar, turn_mode='mouse_rmb')
                self.assertTrue(gate['ok'], gate)
                self.assertEqual(gate['errors'], [])
                self.assertEqual(gate['warnings'], [])
                # Normalized escape_paths + zero .vmap hits on entry & escape rails
                for ep in doc['escape_paths']:
                    self.assertIn('waypoints_world', ep)
                    self.assertNotIn('waypoints', ep)
                    self.assertEqual(path_exclusion_hits(ep['waypoints_world'], 1, excl_doc['exclusions']), [])
                for ep in doc['entry_paths']:
                    self.assertEqual(path_exclusion_hits(ep['waypoints_world'], 1, excl_doc['exclusions']), [])
                self.assertIn('safe_escape_anchor', doc)
                self.assertEqual(doc['offline_audit']['vmap_hit_count'], 0)
                self.assertEqual(doc['offline_audit']['detour_edges_over_24deg'], [])
                self.assertEqual(doc['route_library_map'], 'winterspring')
                self.assertEqual(doc['route_library_name'], lib_name)

        # Patrol 1 escape anchor must be far away (>=250 yd) from patrol 58 mobs/loop
        p1_esc_end = p1_doc['safe_escape_anchor']['world_xyz']
        p58_wp0 = p58_doc['waypoints_world'][0]
        self.assertGreaterEqual(math.hypot(p1_esc_end[0] - p58_wp0[0], p1_esc_end[1] - p58_wp0[1]), 250.0)
        # Patrol 58 entry/escape paths must actually connect to Frostsaber Rock (patrol58), not patrol1
        p58_esc_start = p58_doc['escape_paths'][0]['waypoints_world'][0]
        min_d_p58 = min(math.hypot(p58_esc_start[0] - w[0], p58_esc_start[1] - w[1]) for w in p58_doc['waypoints_world'])
        self.assertLessEqual(min_d_p58, 5.0)

    def test_wpl_54_56_new2_hardened_and_tanaris_zones_hygiene(self):
        from wowclient.constants import load_live_action_bar_config
        from wowclient.field_session import load_field_profile
        from wowclient.nav3d import DEFAULT_MMAPS_DIR, path_exclusion_hits
        from wowclient.zone_registry import load_zone_registry

        routes_dir = Path(__file__).resolve().parent / 'wowclient' / 'routes'
        bar = load_live_action_bar_config()

        # P0-5: wpl-54-56-new2 hardened entry_paths, escape_paths, near-loop safe_escape_anchor & mob_audit
        wpl_doc = json.loads((routes_dir / 'wpl_54_56_new2_v1.json').read_text(encoding='utf-8'))
        self.assertGreaterEqual(len(wpl_doc['entry_paths']), 1)
        self.assertGreaterEqual(len(wpl_doc['escape_paths']), 1)
        self.assertIn('safe_escape_anchor', wpl_doc)
        self.assertIn('mob_audit', wpl_doc)
        self.assertIn('min_obstacle_clearance_yd', wpl_doc)
        self.assertGreater(float(wpl_doc['min_obstacle_clearance_yd']), 0.0)
        anc_xyz = wpl_doc['safe_escape_anchor']['world_xyz']
        wp0 = wpl_doc['waypoints_world'][0]
        self.assertLessEqual(math.hypot(anc_xyz[0] - wp0[0], anc_xyz[1] - wp0[1]), 300.0)
        self.assertEqual(wpl_doc['route_library_map'], 'western-plaguelands')
        self.assertEqual(wpl_doc['route_library_name'], 'wpl_54_56_new2_v1')

        if DEFAULT_MMAPS_DIR.with_name('vmaps').is_dir():
            wpl_prof = load_field_profile('wpl-54-56-new2')
            self.assertTrue(wpl_prof['validation']['ok'], wpl_prof['validation'])
            self.assertEqual(wpl_prof['validation']['exclusion_hits'], 0)
            self.assertGreaterEqual(len(wpl_prof['entry_paths']), 1)
            self.assertGreaterEqual(len(wpl_prof['escape_paths']), 1)
            self.assertIsNotNone(wpl_prof['escape'])
            for ep in wpl_doc['entry_paths'] + wpl_doc['escape_paths']:
                self.assertEqual(path_exclusion_hits(ep['waypoints_world'], 0, wpl_prof['exclusions']), [])
            wpl_gate = validate_field_session_parity(wpl_prof, action_bar=bar, turn_mode='mouse_rmb')
            self.assertTrue(wpl_gate['ok'], wpl_gate)

        # P1-4: tanaris-47-49 clean entry_paths wired without breaking loop_v1
        t47_prof = load_field_profile('tanaris-47-49')
        self.assertTrue(t47_prof['validation']['ok'], t47_prof['validation'])
        self.assertGreaterEqual(len(t47_prof['entry_paths']), 1)
        self.assertEqual(t47_prof['entry_paths'][0]['name'], 'tanaris_47_49_entry_corridor_v1')
        self.assertEqual(path_exclusion_hits(t47_prof['entry_paths'][0]['waypoints_world'], 1, t47_prof['exclusions']), [])
        t47_gate = validate_field_session_parity(t47_prof, action_bar=bar, turn_mode='mouse_rmb')
        self.assertTrue(t47_gate['ok'], t47_gate)

        # P2-1: withheld tanaris_46_50_user_new_v1.json map_id fixed to 1 (Kalimdor)
        t_withheld = json.loads((routes_dir / 'tanaris_46_50_user_new_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(t_withheld['map_id'], 1)

        # P2-2: zones_v2.json winterspring.level_range aligned to [56, 60]
        reg = load_zone_registry(force_reload=True)
        self.assertEqual((reg['winterspring'].level_min, reg['winterspring'].level_max), (56, 60))


if __name__ == '__main__':
    unittest.main()
