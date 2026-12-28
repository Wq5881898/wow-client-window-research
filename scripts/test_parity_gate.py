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
        for name in ('elwynn-fs', 'westfall-10-15', 'westfall-15-19', 'duskwood-18-21'):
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
        bad_prof['action_bar_overrides'] = dict(prof['action_bar_overrides'], fireball_key='1')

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


if __name__ == '__main__':
    unittest.main()
