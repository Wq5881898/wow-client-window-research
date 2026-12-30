"""Offline unit tests for Dustwallow/Theramore -> Gadgetzan transit pre-warm.

Covers:
  1. Versioned route asset (`theramore_to_gadgetzan_via_dustwallow_v1.json`) schema,
     `:8820` / `:8817` source metadata, 3D slope & exclusion audit, cross-zone
     boundaries, and Great Lift drop-edge detection.
  2. Start-mode auto-detection & 3D lead-in selection (Theramore Inn, Theramore FM,
     `dustwallow-39-41-ooze`, and already-post-lift valley floor).
  3. Zero-chat pure-UI Spirit Healer resurrection (`resurrect_at_spirit_healer_ui`)
     at `WorldSafeLocs` ID 39 (`Thousand Needles, The Great Lift`) including
     10-minute Resurrection Sickness tracking.
  4. Full state machine Branch A: normal Great Lift descent -> seamless post-lift
     continuation -> Gadgetzan Flight Master `Bera Stonehammer` (HR-026).
  5. Full state machine Branch B: Great Lift fall death -> Release Spirit ->
     zero-chat Spirit Healer direct resurrection -> HR-035 Resurrection Sickness
     forward-sprint / Frost Nova + Blink escape (zero fighting) -> skip lift &
     rejoin post-lift `WP 40` -> arrive `Bera Stonehammer` (HR-026).
  6. Backup graveyard recovery (Tanaris Gadgetzan GY `WSL 209` -> `Bera Stonehammer`).
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.constants import HASH_ZONE_DUSTWALLOW, HASH_ZONE_TANARIS
from wowclient.kalimdor_transit import (
    DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH,
    HASH_GOSSIP_TITLE_BUTTON1,
    HASH_SPIRIT_HEALER,
    HASH_STATIC_POPUP_BUTTON1,
    HASH_ZONE_BARRENS,
    HASH_ZONE_THOUSAND_NEEDLES,
    KALIMDOR_TRANSIT_ZONE_BOUNDS,
    RESURRECTION_SICKNESS_DURATION_S,
    SPIRIT_HEALER_GOSSIP_CANDIDATES,
    SPIRIT_HEALER_POPUP_SCREEN_CANDIDATES,
    detect_great_lift_drop_edge,
    handle_transit_combat_or_sickness,
    load_theramore_to_gadgetzan_route,
    resurrect_at_spirit_healer_ui,
    run_dustwallow_to_gadgetzan_transit,
    select_graveyard_recovery_plan,
    select_start_mode_and_plan,
    transit_norm_to_world,
    validate_theramore_to_gadgetzan_route,
    world_to_transit_norm,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.now += max(0.0, float(dt))


class _FakeRuntime:
    """Minimal deterministic runtime stub for offline transit state-machine tests."""

    def __init__(self, initial_state: dict):
        self.running = True
        self.clock = _FakeClock(1000.0)
        self.sleep = self.clock.sleep
        self.state = dict(initial_state)
        self.chat_commands: list[str] = []
        self.keys: list[tuple] = []
        self.clicks: list[str] = []

    def read(self, *, allow_ui_open: bool = False) -> dict:
        return dict(self.state)

    def can_send_input(self) -> bool:
        return True

    def send_key(self, vk, down: bool, **kwargs) -> None:
        self.keys.append((vk, down))

    def move_mouse_rel(self, dx: int, dy: int, **kwargs) -> None:
        pass

    def click_mouse(self, button: str = 'left', **kwargs) -> None:
        self.clicks.append(button)

    def phase(self, name: str) -> None:
        pass


def _make_state(
    wx: float,
    wy: float,
    wz: float,
    *,
    zone_hash: int = HASH_ZONE_DUSTWALLOW,
    dead: bool = False,
    combat: bool = False,
    health: int = 1600,
    max_health: int = 1600,
    corpse_exists: bool = False,
    **extra,
) -> dict:
    px, py = world_to_transit_norm(wx, wy, zone_hash)
    st = {
        'map_id': 1,
        'zone_hash': zone_hash,
        'pos_x': px,
        'pos_y': py,
        'world_x': wx,
        'world_y': wy,
        'world_z': wz,
        'facing': 0.0,
        'dead': dead,
        'combat': combat,
        'health': health,
        'max_health': max_health,
        'corpse_exists': corpse_exists,
        'chat_open': False,
        'game_menu': False,
        'mouse_focus_hash': 0,
    }
    st.update(extra)
    return st


def _zone_for_xyz(wx: float, wy: float) -> int:
    if wx <= -6680.0:
        return HASH_ZONE_TANARIS
    if wx <= -4610.0:
        return HASH_ZONE_THOUSAND_NEEDLES
    if wy >= -2400.0:
        return HASH_ZONE_BARRENS
    return HASH_ZONE_DUSTWALLOW


class TestDustwallowToGadgetzanRouteAsset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.route_data = load_theramore_to_gadgetzan_route(DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH)

    def test_route_json_validates_cleanly_3d_slopes_and_exclusions(self):
        val = validate_theramore_to_gadgetzan_route(self.route_data)
        self.assertTrue(val['ok'], f'Route validation errors: {val["errors"]}')
        self.assertEqual(val['errors'], [])
        self.assertEqual(len(self.route_data.entry_route_1_world), 43)
        self.assertEqual(len(self.route_data.main_route_world), 90)
        self.assertEqual(len(self.route_data.combined_waypoints_world), 138)
        self.assertLessEqual(val['junction_d2d_yd'], 3.5)
        self.assertLessEqual(val['entry_max_slope_deg'], 44.0)
        self.assertLessEqual(val['main_pre_lift_max_slope_deg'], 44.0)
        self.assertLessEqual(val['main_post_lift_max_slope_deg'], 44.0)
        self.assertEqual(val['gadgetzan_approach_exclusion_hits'], 0)
        self.assertEqual(val['primary_gy_rejoin_exclusion_hits'], 0)
        self.assertLessEqual(val['primary_gy_rejoin_max_slope_deg'], 25.0)
        # WP[136] Gadgetzan SE archway center verified against .mmap (2.0 yd pillar clearance, 0 violations)
        self.assertEqual(self.route_data.combined_waypoints_world[136], (-7194.0, -3737.5, 8.86))
        self.assertEqual(self.route_data.gadgetzan_north_gate_to_bera_world[-2], (-7194.0, -3737.5, 8.86))

    def test_great_lift_drop_edge_and_valley_floor_graveyard_metadata(self):
        detected = detect_great_lift_drop_edge(self.route_data.main_route_world)
        self.assertIsNotNone(detected)
        self.assertEqual(detected['top_idx'], 38)
        self.assertEqual(detected['bottom_idx'], 39)
        self.assertLess(detected['drop_dz_yd'], -120.0)
        self.assertGreater(detected['slope_deg'], 70.0)

        gl = self.route_data.great_lift
        self.assertEqual(gl.zone_id, 400)
        self.assertEqual(gl.area_id, 485)
        self.assertEqual(gl.top_waypoint_combined_idx, 81)
        self.assertEqual(gl.bottom_waypoint_combined_idx, 82)
        self.assertEqual(gl.post_lift_rejoin_combined_idx, 83)

        pgy = self.route_data.primary_graveyard
        self.assertEqual(pgy.world_safe_loc_id, 39)
        self.assertEqual(pgy.spirit_healer_guid, 40559)
        self.assertEqual(pgy.spirit_healer_entry, 6491)
        # Graveyard MUST be at the valley floor (Z=-41), strictly rejoining after lift!
        self.assertLess(pgy.ghost_spawn_world_xyz[2], gl.valley_floor_z_threshold)
        self.assertGreater(pgy.rejoin_combined_idx, gl.bottom_waypoint_combined_idx)
        self.assertTrue(pgy.never_backtracks_to_lift)

    def test_destination_aligned_with_gadgetzan_flight_master_bera(self):
        self.assertEqual(self.route_data.destination_npc_name, 'Bera Stonehammer')
        self.assertAlmostEqual(self.route_data.destination_npc_world_xyz[0], -7224.87, places=2)
        self.assertAlmostEqual(self.route_data.destination_npc_world_xyz[1], -3738.21, places=2)
        self.assertAlmostEqual(self.route_data.destination_npc_world_xyz[2], 8.484, places=2)
        end_pt = self.route_data.combined_waypoints_world[-1]
        d_bera = math.hypot(
            end_pt[0] - self.route_data.destination_stand_world_xyz[0],
            end_pt[1] - self.route_data.destination_stand_world_xyz[1],
        )
        self.assertLessEqual(d_bera, 1.0)

    def test_four_zone_coordinate_roundtrip(self):
        samples = [
            (HASH_ZONE_DUSTWALLOW, -3440.1, -3284.6),
            (HASH_ZONE_BARRENS, -4069.2, -2049.2),
            (HASH_ZONE_THOUSAND_NEEDLES, -4694.8, -1856.2),
            (HASH_ZONE_TANARIS, -7226.48, -3737.75),
        ]
        for zh, wx, wy in samples:
            self.assertIn(zh, KALIMDOR_TRANSIT_ZONE_BOUNDS)
            px, py = world_to_transit_norm(wx, wy, zh)
            self.assertTrue(0.0 <= px <= 1.0 and 0.0 <= py <= 1.0, (zh, px, py))
            rw_x, rw_y = transit_norm_to_world(px, py, zh)
            self.assertAlmostEqual(rw_x, wx, places=2)
            self.assertAlmostEqual(rw_y, wy, places=2)

    def test_start_mode_auto_selection_theramore_inn_vs_ooze_vs_post_lift(self):
        # Theramore Inn (Janene walk_out start)
        plan_inn = select_start_mode_and_plan(
            self.route_data,
            start_pos_world=(-3618.8, -4464.1, 13.86),
            start_mode='auto',
        )
        self.assertEqual(plan_inn.start_mode, 'theramore_inn')
        self.assertGreater(len(plan_inn.lead_in_waypoints_world), 10)
        self.assertEqual(plan_inn.spine_start_combined_idx, 0)
        self.assertFalse(plan_inn.skip_great_lift)

        # Dustwallow 39-41 Ooze area
        plan_ooze = select_start_mode_and_plan(
            self.route_data,
            start_pos_world=(-3865.69, -3657.20, 32.51),
            start_mode='auto',
        )
        self.assertEqual(plan_ooze.start_mode, 'dustwallow_ooze')
        self.assertGreater(len(plan_ooze.lead_in_waypoints_world), 10)
        self.assertEqual(plan_ooze.spine_start_combined_idx, self.route_data.ooze_rejoin_combined_idx)
        self.assertFalse(plan_ooze.skip_great_lift)

        # Already on Thousand Needles valley floor -> skips lift!
        plan_valley = select_start_mode_and_plan(
            self.route_data,
            start_pos_world=(-4710.5, -1909.5, -44.7),
            start_mode='auto',
        )
        self.assertEqual(plan_valley.start_mode, 'post_lift')
        self.assertTrue(plan_valley.skip_great_lift)
        self.assertGreaterEqual(plan_valley.spine_start_combined_idx, self.route_data.great_lift.bottom_waypoint_combined_idx)


class TestZeroChatSpiritHealerAndSickness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.route_data = load_theramore_to_gadgetzan_route(DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH)

    def test_zero_chat_spirit_healer_resurrect_gossip_then_popup(self):
        rt = _FakeRuntime(_make_state(
            -4694.8, -1856.2, -48.8,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=0,
            max_health=1600,
            corpse_exists=False,
        ))
        actions: list[str] = []

        def fake_release(runtime):
            actions.append('release_spirit')
            runtime.state = _make_state(
                -4656.0, -1765.0, -41.0,
                zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
                dead=True,
                health=1,
                max_health=1600,
                corpse_exists=True,
            )
            return dict(result='released_to_graveyard', state=dict(runtime.state))

        def fake_walk_step(runtime, wp, st, **kwargs):
            actions.append(f'walk_ghost:{wp[0]:.1f},{wp[1]:.1f}')
            runtime.state.update(world_x=wp[0], world_y=wp[1], world_z=wp[2])
            return dict(ok=True, state=dict(runtime.state))

        def fake_hover_interact(runtime, gy, st):
            actions.append(f'hover_right_click_sh:{gy.spirit_healer_guid}')
            runtime.state['mouse_focus_hash'] = HASH_GOSSIP_TITLE_BUTTON1
            return dict(ok=True, state=dict(runtime.state))

        def fake_click_button(runtime, xy_pt, btn_name, *, allow_ghost=False, **kwargs):
            self.assertTrue(allow_ghost, f'{btn_name} click must pass allow_ghost=True')
            actions.append(f'click:{btn_name}')
            if btn_name == 'GossipTitleButton1':
                runtime.state['mouse_focus_hash'] = HASH_STATIC_POPUP_BUTTON1
                return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
            if btn_name == 'StaticPopup1Button1':
                # Spirit Healer resurrects alive with Resurrection Sickness (25% max_health!)
                runtime.state.update(
                    dead=False,
                    corpse_exists=False,
                    health=400,
                    max_health=400,
                    mouse_focus_hash=0,
                )
                return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
            return dict(ok=False, button_name=btn_name, state=dict(runtime.state))

        res = resurrect_at_spirit_healer_ui(
            rt,
            self.route_data,
            baseline_max_health=1600,
            release_fn=fake_release,
            walk_step_fn=fake_walk_step,
            hover_interact_fn=fake_hover_interact,
            click_button_fn=fake_click_button,
        )
        self.assertTrue(res['ok'])
        self.assertTrue(res['zero_chat'])
        self.assertEqual(rt.chat_commands, [])
        self.assertEqual(res['result'], 'resurrected_at_spirit_healer')
        self.assertEqual(res['graveyard'].world_safe_loc_id, 39)
        self.assertTrue(res['resurrection_sickness_active'])
        self.assertTrue(res['resurrection_sickness_probe']['suspected'])
        self.assertAlmostEqual(
            res['sickness_until_mono'] - rt.clock(),
            RESURRECTION_SICKNESS_DURATION_S,
            delta=5.0,
        )
        self.assertIn('release_spirit', actions)
        self.assertIn('click:GossipTitleButton1', actions)
        self.assertIn('click:StaticPopup1Button1', actions)

    def test_sickness_combat_never_fights_uses_hr035_forward_escape(self):
        rt = _FakeRuntime(_make_state(
            -6860.0, -3758.0, 40.0,
            zone_hash=HASH_ZONE_TANARIS,
            combat=True,
            health=350,
            max_health=400,
        ))
        seen = {}

        def fake_escape(runtime, st, *, forward_heading, sickness_active, flee_only):
            seen['sickness_active'] = sickness_active
            seen['flee_only'] = flee_only
            seen['forward_heading'] = forward_heading
            runtime.state['combat'] = False
            return dict(after=dict(runtime.state), actions=['frost_nova', 'blink', 'forward_sprint'])

        out = handle_transit_combat_or_sickness(
            rt,
            rt.read(),
            forward_heading=1.57,
            sickness_active=False,  # Even if timer flag is False, baseline_max_health detects sickness!
            baseline_max_health=1600,
            escape_fn=fake_escape,
        )
        self.assertTrue(out['engaged'])
        self.assertTrue(out['sickness_active'])
        self.assertFalse(out['fought_mob'])
        self.assertEqual(out['strategy'], 'hr035_sickness_forward_sprint_nova_blink')
        self.assertTrue(seen['sickness_active'])
        self.assertTrue(seen['flee_only'])


class TestFullTransitStateMachine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.route_data = load_theramore_to_gadgetzan_route(DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH)

    def test_branch_a_normal_great_lift_descent_theramore_inn_to_bera(self):
        rt = _FakeRuntime(_make_state(
            -3618.83, -4464.15, 13.86,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            health=1600,
            max_health=1600,
        ))
        unlocked = []

        def fake_walk_step(runtime, wp, st, **kwargs):
            zh = _zone_for_xyz(wp[0], wp[1])
            runtime.state = _make_state(
                wp[0], wp[1], wp[2],
                zone_hash=zh,
                dead=False,
                combat=False,
                health=1600,
                max_health=1600,
            )
            return dict(ok=True, state=dict(runtime.state))

        def fake_unlock(runtime):
            unlocked.append('Bera Stonehammer')
            return dict(ok=True, npc='Bera Stonehammer', taxi_node_id=39)

        res = run_dustwallow_to_gadgetzan_transit(
            rt,
            route_data=self.route_data,
            start_mode='auto',
            walk_step_fn=fake_walk_step,
            unlock_flight_fn=fake_unlock,
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'arrived_gadgetzan_bera')
        self.assertEqual(res['elevator_outcome'], 'normal_descent')
        self.assertEqual(res['deaths'], 0)
        self.assertEqual(res['spirit_healer_revives'], 0)
        self.assertTrue(res['hr026_flight_unlock_ready'])
        self.assertEqual(unlocked, ['Bera Stonehammer'])
        # Confirm strictly monotonic traversal through lift top (81) -> bottom (82) -> end (137)
        visited = res['visited_combined_indices']
        self.assertEqual(visited, sorted(visited))
        self.assertIn(81, visited)
        self.assertIn(82, visited)
        self.assertEqual(visited[-1], 137)

    def test_branch_b_ooze_start_great_lift_fall_death_spirit_healer_sickness_flee_skip_lift_to_bera(self):
        # Start from dustwallow-39-41-ooze hunting ground
        rt = _FakeRuntime(_make_state(
            -3865.69, -3657.20, 32.51,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            health=1600,
            max_health=1600,
        ))
        fell_once = [False]
        ambushed_while_sick = [False]
        escape_log: list[dict] = []
        unlocked: list[str] = []

        lift_bot = self.route_data.great_lift.bottom_world_xyz
        tanaris_pass = self.route_data.main_route_world[81]  # (-6861.66, -3758.41, 39.97)

        def fake_walk_step(runtime, wp, st, **kwargs):
            # Trigger fall death when stepping off Great Lift toward bottom WP 39!
            if (
                not fell_once[0]
                and math.hypot(wp[0] - lift_bot[0], wp[1] - lift_bot[1]) < 2.0
            ):
                fell_once[0] = True
                runtime.state = _make_state(
                    -4685.0, -1855.0, -48.5,
                    zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
                    dead=True,
                    health=0,
                    max_health=1600,
                    corpse_exists=False,
                )
                return dict(ok=False, dead=True, reason='fell_off_great_lift', state=dict(runtime.state))

            # Trigger Tanaris mob ambush while character has Resurrection Sickness!
            if (
                fell_once[0]
                and not ambushed_while_sick[0]
                and math.hypot(wp[0] - tanaris_pass[0], wp[1] - tanaris_pass[1]) < 2.0
            ):
                ambushed_while_sick[0] = True
                runtime.state = _make_state(
                    wp[0], wp[1], wp[2],
                    zone_hash=HASH_ZONE_TANARIS,
                    dead=False,
                    combat=True,
                    health=340,
                    max_health=400,  # 25% max_health = Resurrection Sickness
                )
                return dict(ok=False, combat=True, reason='ambush_while_sick', state=dict(runtime.state))

            zh = _zone_for_xyz(wp[0], wp[1])
            cur_max_hp = int(runtime.state.get('max_health', 1600))
            runtime.state = _make_state(
                wp[0], wp[1], wp[2],
                zone_hash=zh,
                dead=bool(runtime.state.get('dead')),
                combat=False,
                health=1 if runtime.state.get('dead') else cur_max_hp,
                max_health=cur_max_hp,
                corpse_exists=bool(runtime.state.get('corpse_exists')),
            )
            return dict(ok=True, state=dict(runtime.state))

        def fake_release(runtime):
            runtime.state = _make_state(
                -4656.0, -1765.0, -41.0,
                zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
                dead=True,
                health=1,
                max_health=1600,
                corpse_exists=True,
            )
            return dict(result='released_to_graveyard', state=dict(runtime.state))

        def fake_hover_interact(runtime, gy, st):
            runtime.state['mouse_focus_hash'] = HASH_GOSSIP_TITLE_BUTTON1
            return dict(ok=True, state=dict(runtime.state))

        def fake_click_button(runtime, xy_pt, btn_name, *, allow_ghost=False, **kwargs):
            if btn_name == 'GossipTitleButton1':
                runtime.state['mouse_focus_hash'] = HASH_STATIC_POPUP_BUTTON1
                return dict(ok=True, state=dict(runtime.state))
            if btn_name == 'StaticPopup1Button1':
                runtime.state = _make_state(
                    -4645.0, -1775.0, -42.09,
                    zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
                    dead=False,
                    health=400,
                    max_health=400,  # Resurrection Sickness active!
                    corpse_exists=False,
                )
                return dict(ok=True, state=dict(runtime.state))
            return dict(ok=False, state=dict(runtime.state))

        def fake_escape(runtime, st, *, forward_heading, sickness_active, flee_only):
            escape_log.append(dict(sickness_active=sickness_active, flee_only=flee_only))
            # Sprint forward to next waypoint in Tanaris, out of combat!
            nxt = self.route_data.main_route_world[82]
            runtime.state = _make_state(
                nxt[0], nxt[1], nxt[2],
                zone_hash=HASH_ZONE_TANARIS,
                dead=False,
                combat=False,
                health=340,
                max_health=400,
            )
            return dict(after=dict(runtime.state), actions=['frost_nova', 'blink', 'sprint'])

        def fake_unlock(runtime):
            unlocked.append('Bera Stonehammer')
            return dict(ok=True, npc='Bera Stonehammer', taxi_node_id=39)

        res = run_dustwallow_to_gadgetzan_transit(
            rt,
            route_data=self.route_data,
            start_mode='auto',
            walk_step_fn=fake_walk_step,
            release_fn=fake_release,
            hover_interact_fn=fake_hover_interact,
            click_button_fn=fake_click_button,
            escape_fn=fake_escape,
            unlock_flight_fn=fake_unlock,
        )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['result'], 'arrived_gadgetzan_bera')
        self.assertEqual(res['elevator_outcome'], 'fall_death_spirit_healer_rejoin')
        self.assertEqual(res['deaths'], 1)
        self.assertEqual(res['spirit_healer_revives'], 1)
        self.assertTrue(res['resurrection_sickness_active'])
        self.assertEqual(res['sickness_flee_count'], 1)
        self.assertEqual(len(escape_log), 1)
        self.assertTrue(escape_log[0]['sickness_active'])
        self.assertTrue(escape_log[0]['flee_only'])
        self.assertTrue(res['hr026_flight_unlock_ready'])
        self.assertEqual(unlocked, ['Bera Stonehammer'])

        # CRITICAL: After falling at lift (82), character MUST skip lift and rejoin at WP 83 (main[40])
        # and NEVER visit WP 81 or 82 again!
        visited = res['visited_combined_indices']
        self.assertNotIn(82, visited)
        self.assertIn(83, visited)
        self.assertEqual(visited.count(81), 1)
        self.assertEqual(visited, sorted(visited))
        self.assertEqual(visited[-1], 137)

    def test_backup_graveyard_selection_gadgetzan_gy_direct_to_bera(self):
        gy = select_graveyard_recovery_plan(
            self.route_data,
            ghost_pos_world=(-7191.0, -3944.6, 9.23),
            zone_hash=HASH_ZONE_TANARIS,
        )
        self.assertEqual(gy.key, 'tanaris_gadgetzan')
        self.assertEqual(gy.world_safe_loc_id, 209)
        self.assertEqual(gy.spirit_healer_guid, 40554)
        self.assertEqual(gy.rejoin_combined_idx, len(self.route_data.combined_waypoints_world) - 1)

    def test_cli_dustwallow_to_gadgetzan_subcommand_parses(self):
        from wowclient.cli import build_parser, cmd_dustwallow_to_gadgetzan

        parser = build_parser()
        args = parser.parse_args(['dustwallow-to-gadgetzan', '--start-mode', 'dustwallow_ooze', '--max-deaths', '3'])
        self.assertIs(args.func, cmd_dustwallow_to_gadgetzan)
        self.assertEqual(args.start_mode, 'dustwallow_ooze')
        self.assertEqual(args.max_deaths, 3)
        self.assertFalse(args.no_unlock_flight)


class _InstantLease:
    """Deterministic TimedKey drop-in for offline default-path contract tests."""

    class _Expired:
        def __init__(self, ticks_before_expire: int = 1):
            self._rem = int(ticks_before_expire)

        def wait(self, _timeout: float = 0.0) -> bool:
            if self._rem <= 0:
                return True
            self._rem -= 1
            return False

        def is_set(self) -> bool:
            return self._rem <= 0

    def __init__(self, setter, duration: float):
        self._setter = setter
        self.duration = float(duration)
        self.expired = self._Expired(1)

    def __enter__(self):
        self._setter(True)
        return self

    def __exit__(self, *_exc):
        self._setter(False)
        return False


class _StrictClientRuntimeStub:
    """Runtime stub matching exact `ClientRuntime` method signatures (zero `**kwargs` shortcuts)."""

    def __init__(self, initial_state: dict):
        self.running = True
        self.clock = _FakeClock(2000.0)
        self.sleep = self.clock.sleep
        self.state = dict(initial_state)
        self.state.setdefault('protocol', 16)
        self.state.setdefault('sequence', 1)
        self.state.setdefault('game_ms', 10000)
        self.state.setdefault('ui_cursor_x', 682.667)
        self.state.setdefault('ui_cursor_y', 455.111)
        self.state.setdefault('ui_scale', 1.0)
        self.state.setdefault('ui_height', 768.0)
        self.state.setdefault('speed', 0.0)
        self.state.setdefault('casting', False)
        self.state.setdefault('level', 42)
        self.keys: list[tuple] = []
        self.mouse_moves: list[tuple[int, int, bool]] = []
        self.clicks: list[tuple[str, bool, float]] = []
        self.chat_commands: list[str] = []
        self.released_all_keys_count = 0
        self.on_click = None
        self.on_key = None
        self.on_read = None

    @property
    def latest(self):
        return dict(self.state)

    def read(self, *, allow_ui_open=False, retry_decode_s=0.0, use_roi=False):
        self.state['sequence'] = int(self.state.get('sequence', 0)) + 1
        self.state['game_ms'] = int(self.state.get('game_ms', 0)) + 50
        if callable(self.on_read):
            self.on_read(self.state)
        return dict(self.state)

    def can_send_input(self, *, require_fresh=True):
        return bool(self.running)

    def send_key(self, vk, down, *, require_fresh=True):
        self.keys.append((vk, bool(down), bool(require_fresh)))
        if callable(self.on_key):
            self.on_key(vk, bool(down), self.state)

    def move_mouse_rel(self, dx, dy, *, require_fresh=True):
        self.mouse_moves.append((int(dx), int(dy), bool(require_fresh)))
        self.state['ui_cursor_x'] = float(self.state.get('ui_cursor_x', 682.667)) + float(dx)
        self.state['ui_cursor_y'] = float(self.state.get('ui_cursor_y', 455.111)) - float(dy)

    def click_mouse(self, button='left', *, shift=False, hold_s=0.05):
        self.clicks.append((str(button), bool(shift), float(hold_s)))
        if callable(self.on_click):
            self.on_click(str(button), self.state)

    def multiple_attackers(self, state, guid, window_s=6.0):
        return False

    def attacker_count(self, state=None, primary_guid=None, window_s=6.0):
        return 1 if (state or self.state).get('combat') else 0

    def recently_killed_guids(self, window_s=45.0):
        return frozenset()

    def release_all_keys(self):
        self.released_all_keys_count += 1

    def phase(self, name):
        pass


class TestLiveDefaultPathSignatureContracts(unittest.TestCase):
    """Contract tests exercising DEFAULT live branches (NO injected walk/hover/escape/fight fns)."""

    @classmethod
    def setUpClass(cls):
        cls.route_data = load_theramore_to_gadgetzan_route(DEFAULT_KALIMDOR_TRANSIT_ROUTE_PATH)

    def test_strict_stub_matches_real_client_runtime_signatures(self):
        import inspect
        from wowclient.owner import ClientRuntime

        methods = (
            'read',
            'can_send_input',
            'send_key',
            'move_mouse_rel',
            'click_mouse',
            'multiple_attackers',
            'attacker_count',
            'recently_killed_guids',
            'release_all_keys',
            'phase',
        )
        for name in methods:
            real_sig = inspect.signature(getattr(ClientRuntime, name))
            stub_sig = inspect.signature(getattr(_StrictClientRuntimeStub, name))
            self.assertEqual(
                real_sig,
                stub_sig,
                f'_StrictClientRuntimeStub.{name} signature drifted from ClientRuntime.{name}',
            )

    def test_default_walk_world_waypoints_signature_nav3d_water_and_cross_zone(self):
        import inspect
        from unittest import mock
        import wowclient.kalimdor_transit as kt
        from wowclient.constants import VK_SPACE
        from wowclient.nav3d import Detour3DNavigator
        from wowclient.navigation import WalkResult, surface_and_escape_water, walk_to_waypoint

        real_walk_sig = inspect.signature(walk_to_waypoint)
        real_water_sig = inspect.signature(surface_and_escape_water)

        wps = [
            (-3643.99, -4361.10, 8.98),
            (-3620.00, -4320.00, 9.20),
            (-3590.00, -4280.00, 9.50),
            (-3560.00, -4240.00, 9.80),
        ]
        rt = _StrictClientRuntimeStub(_make_state(
            -3645.0, -4365.0, 8.90,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            water_breath_active=True,
            water_breath_telemetry=True,
        ))

        def _on_key(vk, down, st):
            if vk == VK_SPACE and not down:
                st['water_breath_active'] = False

        rt.on_key = _on_key

        walk_calls: list[dict] = []
        water_calls: list[dict] = []

        def checked_walk(*args, **kwargs):
            bound = real_walk_sig.bind(*args, **kwargs)
            bound.apply_defaults()
            walk_calls.append(dict(bound.arguments))
            goal = bound.arguments['goal']
            zh = bound.arguments['zone_hash']
            wx, wy = transit_norm_to_world(goal[0], goal[1], zh)
            rt.state.update(pos_x=goal[0], pos_y=goal[1], world_x=wx, world_y=wy)
            return WalkResult(reached=True, reason='arrived', state=dict(rt.state))

        def checked_water(*args, **kwargs):
            bound = real_water_sig.bind(*args, **kwargs)
            water_calls.append(dict(bound.arguments))
            return surface_and_escape_water(*args, **kwargs)

        with mock.patch.object(kt, 'walk_to_waypoint', side_effect=checked_walk), \
             mock.patch.object(kt, 'surface_and_escape_water', side_effect=checked_water):
            res = kt._walk_world_waypoints(
                rt,
                wps,
                read_fn=rt.read,
                stop_on_dead=True,
                stop_on_combat=True,
                arrival_yd=8.0,
                lease_type=_InstantLease,
            )

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reached'], len(wps))
        self.assertEqual(len(water_calls), 1, 'Expected HR-031 water surfacing on water_breath_active=True')
        self.assertTrue(any(vk == VK_SPACE for vk, _, _ in rt.keys), 'Expected VK_SPACE tap for water surfacing')
        self.assertEqual(len(walk_calls), len(wps))
        first = walk_calls[0]
        self.assertIsInstance(first['state'], dict)
        self.assertTrue(first['detour_strafe'])
        self.assertTrue(first['continuous_run'])
        self.assertTrue(first['steer_while_running'])
        self.assertEqual(first['zone_hash'], HASH_ZONE_DUSTWALLOW)
        self.assertFalse(first['ghost'])
        self.assertIsNotNone(first['stop_if'])
        self.assertEqual(len(first['downstream_goals']), 3)
        if first['nav3d'] is not None:
            self.assertIsInstance(first['nav3d'], Detour3DNavigator)
            self.assertGreater(len(first['nav3d'].exclusions), 0)

        # Ghost mode (stop_on_dead=False) & explicit use_nav3d=False (Great Lift) MUST disable nav3d
        walk_calls.clear()
        rt_ghost = _StrictClientRuntimeStub(_make_state(
            -4656.0, -1765.0, -41.0,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            corpse_exists=True,
            health=1,
        ))
        with mock.patch.object(kt, 'walk_to_waypoint', side_effect=checked_walk):
            gres = kt._walk_world_waypoints(
                rt_ghost,
                [(-4645.0, -1775.0, -41.0)],
                read_fn=rt_ghost.read,
                stop_on_dead=False,
                stop_on_combat=False,
                use_nav3d=False,
                lease_type=_InstantLease,
            )
        self.assertTrue(gres['ok'])
        self.assertTrue(walk_calls[0]['ghost'])
        self.assertIsNone(walk_calls[0]['nav3d'])

        # Cross-zone boundary re-projection (Dustwallow -> Barrens)
        walk_calls.clear()
        rt_xzone = _StrictClientRuntimeStub(_make_state(
            -4050.0, -2450.0, 35.0,
            zone_hash=HASH_ZONE_DUSTWALLOW,
        ))
        hop_done = [False]

        def xzone_walk(*args, **kwargs):
            bound = real_walk_sig.bind(*args, **kwargs)
            walk_calls.append(dict(bound.arguments))
            if not hop_done[0]:
                hop_done[0] = True
                px, py = world_to_transit_norm(-4069.2, -2049.2, HASH_ZONE_BARRENS)
                rt_xzone.state.update(
                    zone_hash=HASH_ZONE_BARRENS,
                    pos_x=px,
                    pos_y=py,
                    world_x=-4069.2,
                    world_y=-2049.2,
                )
                self.assertTrue(bound.arguments['stop_if'](rt_xzone.state))
                return WalkResult(reached=True, reason='stop_condition', state=dict(rt_xzone.state))
            goal = bound.arguments['goal']
            rt_xzone.state.update(pos_x=goal[0], pos_y=goal[1])
            return WalkResult(reached=True, reason='arrived', state=dict(rt_xzone.state))

        with mock.patch.object(kt, 'walk_to_waypoint', side_effect=xzone_walk):
            xres = kt._walk_world_waypoints(
                rt_xzone,
                [(-4069.2, -2049.2, 35.0)],
                read_fn=rt_xzone.read,
                lease_type=_InstantLease,
            )
        self.assertTrue(xres['ok'], xres)
        self.assertEqual(len(walk_calls), 2)
        self.assertEqual(walk_calls[0]['zone_hash'], HASH_ZONE_DUSTWALLOW)
        self.assertEqual(walk_calls[1]['zone_hash'], HASH_ZONE_BARRENS)

    def test_default_resurrect_at_spirit_healer_ui_signature_contract(self):
        import inspect
        from unittest import mock
        import wowclient.kalimdor_transit as kt
        from wowclient.cursor import aim_and_click, screen_to_raw_ui
        from wowclient.navigation import WalkResult, turn_to, walk_to_waypoint
        from wowclient.recovery import release_spirit_servo
        from wowclient.town import click_named_button

        real_release_sig = inspect.signature(release_spirit_servo)
        real_walk_sig = inspect.signature(walk_to_waypoint)
        real_turn_sig = inspect.signature(turn_to)
        real_aim_click_sig = inspect.signature(aim_and_click)
        real_click_btn_sig = inspect.signature(click_named_button)

        raw_sh_x, raw_sh_y = screen_to_raw_ui(*kt.SPIRIT_HEALER_SCAN_POINTS[0])
        rt = _StrictClientRuntimeStub(_make_state(
            -4694.8, -1856.2, -48.8,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=0,
            max_health=1600,
            corpse_exists=False,
            ui_cursor_x=raw_sh_x,
            ui_cursor_y=raw_sh_y,
        ))
        stage = ['unreleased']

        def _on_click(button, st):
            if button == 'right' and stage[0] == 'at_sh':
                stage[0] = 'gossip_open'
                st['mouse_focus_hash'] = HASH_GOSSIP_TITLE_BUTTON1

        rt.on_click = _on_click

        def checked_release(*args, **kwargs):
            real_release_sig.bind(*args, **kwargs)
            stage[0] = 'ghost_gy'
            px, py = world_to_transit_norm(-4656.0, -1765.0, HASH_ZONE_THOUSAND_NEEDLES)
            rt.state.update(
                pos_x=px,
                pos_y=py,
                world_x=-4656.0,
                world_y=-1765.0,
                world_z=-41.0,
                dead=True,
                health=1,
                corpse_exists=True,
            )
            return dict(result='released_to_graveyard', state=dict(rt.state))

        def checked_walk(*args, **kwargs):
            bound = real_walk_sig.bind(*args, **kwargs)
            self.assertTrue(bound.arguments['ghost'])
            self.assertIsNone(bound.arguments['nav3d'])
            stage[0] = 'at_sh'
            goal = bound.arguments['goal']
            wx, wy = transit_norm_to_world(goal[0], goal[1], bound.arguments['zone_hash'])
            rt.state.update(
                pos_x=goal[0],
                pos_y=goal[1],
                world_x=wx,
                world_y=wy,
                world_z=-41.0,
                cursor_name_hash=HASH_SPIRIT_HEALER,
                mouseover_exists=True,
            )
            return WalkResult(reached=True, reason='arrived', state=dict(rt.state))

        def checked_turn(*args, **kwargs):
            bound = real_turn_sig.bind(*args, **kwargs)
            rt.state['facing'] = float(bound.arguments['goal_facing'])
            return (rt.state['facing'], dict(rt.state))

        def checked_aim_and_click(*args, **kwargs):
            real_aim_click_sig.bind(*args, **kwargs)
            return aim_and_click(*args, **kwargs)

        def checked_click_button(*args, **kwargs):
            bound = real_click_btn_sig.bind(*args, **kwargs)
            btn_name = bound.arguments['button_name']
            self.assertTrue(bound.arguments['allow_ghost'])
            if btn_name == 'GossipTitleButton1':
                stage[0] = 'popup_open'
                rt.state['mouse_focus_hash'] = HASH_STATIC_POPUP_BUTTON1
                return dict(ok=True, button_name=btn_name, state=dict(rt.state))
            if btn_name == 'StaticPopup1Button1':
                stage[0] = 'alive'
                rt.state.update(dead=False, corpse_exists=False, health=400, max_health=400, mouse_focus_hash=0)
                return dict(ok=True, button_name=btn_name, state=dict(rt.state))
            return dict(ok=False, button_name=btn_name, state=dict(rt.state))

        with mock.patch.object(kt, 'walk_to_waypoint', side_effect=checked_walk), \
             mock.patch.object(kt, 'turn_to', side_effect=checked_turn), \
             mock.patch.object(kt, 'aim_and_click', side_effect=checked_aim_and_click):
            res = resurrect_at_spirit_healer_ui(
                rt,
                self.route_data,
                baseline_max_health=1600,
                release_fn=checked_release,
                walk_step_fn=None,
                hover_interact_fn=None,
                click_button_fn=checked_click_button,
                lease_type=_InstantLease,
            )

        self.assertTrue(res['ok'], res)
        self.assertTrue(res['zero_chat'])
        self.assertEqual(res['result'], 'resurrected_at_spirit_healer')
        self.assertTrue(res['resurrection_sickness_active'])
        self.assertTrue(any(btn == 'right' for btn, _, _ in rt.clicks), 'Expected right-click on Spirit Healer')

    def test_default_handle_transit_combat_or_sickness_escape_and_fight_contracts(self):
        import inspect
        from unittest import mock
        from client_ambush_response import AmbushResponse
        import wowclient.kalimdor_transit as kt
        from wowclient.combat import handle_ambush

        real_ambush_sig = inspect.signature(handle_ambush)
        recorded: list[dict] = []

        def checked_handle_ambush(*args, **kwargs):
            bound = real_ambush_sig.bind(*args, **kwargs)
            bound.apply_defaults()
            a = dict(bound.arguments)
            self.assertIsInstance(a['ambush_state'], AmbushResponse)
            self.assertTrue(callable(a['multiple']))
            # Verify `multiple(state, guid)` accepts real 2-arg call without TypeError
            self.assertIsInstance(a['multiple'](a['state'], '0xF1300001'), bool)
            recorded.append(a)
            st = dict(a['state'])
            st['combat'] = False
            if not a['force_retreat']:
                return dict(state=st, actions=['fight'], fight=object(), origin=a['origin'])
            return dict(state=st, actions=['retreat'], retreat=dict(after=st), origin=a['origin'])

        # 1) Sickness -> force_retreat=True (HR-035 escape, never fights)
        rt_sick = _StrictClientRuntimeStub(_make_state(
            -6860.0, -3758.0, 40.0,
            zone_hash=HASH_ZONE_TANARIS,
            combat=True,
            health=350,
            max_health=400,
        ))
        with mock.patch.object(kt, 'handle_ambush', side_effect=checked_handle_ambush):
            out_sick = handle_transit_combat_or_sickness(
                rt_sick,
                rt_sick.read(),
                forward_heading=1.57,
                sickness_active=False,
                baseline_max_health=1600,
                escape_fn=None,
                fight_fn=None,
                lease_type=_InstantLease,
            )
        self.assertTrue(out_sick['engaged'])
        self.assertTrue(out_sick['sickness_active'])
        self.assertFalse(out_sick['fought_mob'])
        self.assertEqual(out_sick['strategy'], 'hr035_sickness_forward_sprint_nova_blink')
        self.assertTrue(recorded[-1]['force_retreat'])
        self.assertTrue(recorded[-1]['transit_forward_escape'])

        # 2) High-level mob (+4 levels) -> force_retreat=True (HR-035 escape)
        rt_hi = _StrictClientRuntimeStub(_make_state(
            -6860.0, -3758.0, 40.0,
            zone_hash=HASH_ZONE_TANARIS,
            combat=True,
            health=1500,
            max_health=1600,
            level=42,
            target_exists=True,
            target_dead=False,
            target_level=46,
            target_class=0,
        ))
        with mock.patch.object(kt, 'handle_ambush', side_effect=checked_handle_ambush):
            out_hi = handle_transit_combat_or_sickness(
                rt_hi,
                rt_hi.read(),
                forward_heading=1.57,
                sickness_active=False,
                baseline_max_health=1600,
                escape_fn=None,
                fight_fn=None,
                lease_type=_InstantLease,
            )
        self.assertFalse(out_hi['fought_mob'])
        self.assertEqual(out_hi['strategy'], 'hr035_high_level_forward_escape')
        self.assertTrue(recorded[-1]['force_retreat'])

        # 3) Healthy & <=+2 level road mob -> counterattack allowed (force_retreat=False, max_level_delta=2)
        rt_ok = _StrictClientRuntimeStub(_make_state(
            -3800.0, -3200.0, 35.0,
            zone_hash=HASH_ZONE_DUSTWALLOW,
            combat=True,
            health=1550,
            max_health=1600,
            level=42,
            target_exists=True,
            target_dead=False,
            target_level=43,
            target_class=0,
        ))
        with mock.patch.object(kt, 'handle_ambush', side_effect=checked_handle_ambush):
            out_ok = handle_transit_combat_or_sickness(
                rt_ok,
                rt_ok.read(),
                forward_heading=2.0,
                sickness_active=False,
                baseline_max_health=1600,
                escape_fn=None,
                fight_fn=None,
                lease_type=_InstantLease,
            )
        self.assertTrue(out_ok['engaged'])
        self.assertFalse(out_ok['sickness_active'])
        self.assertTrue(out_ok['fought_mob'])
        self.assertEqual(out_ok['strategy'], 'transit_counterattack_le2')
        self.assertFalse(recorded[-1]['force_retreat'])
        self.assertEqual(recorded[-1]['max_level_delta'], 2)
        self.assertTrue(recorded[-1]['transit_forward_escape'])

        # 4) Unpatched real `handle_ambush` end-to-end execution check (0 TypeError / AttributeError!)
        rt_real = _StrictClientRuntimeStub(_make_state(
            -6860.0, -3758.0, 40.0,
            zone_hash=HASH_ZONE_TANARIS,
            combat=True,
            health=350,
            max_health=400,
            facing=1.57,
            power=1800,
            max_power=3200,
        ))
        reads_seen = [0]

        def _drop_combat_after_escape(st):
            reads_seen[0] += 1
            if reads_seen[0] >= 3:
                st['combat'] = False

        rt_real.on_read = _drop_combat_after_escape
        out_real = handle_transit_combat_or_sickness(
            rt_real,
            rt_real.read(),
            forward_heading=1.57,
            sickness_active=True,
            baseline_max_health=1600,
            escape_fn=None,
            fight_fn=None,
            lease_type=_InstantLease,
        )
        self.assertTrue(out_real['engaged'])
        self.assertFalse(out_real['fought_mob'])
        self.assertFalse(out_real['state'].get('combat'))
        self.assertGreaterEqual(rt_real.released_all_keys_count, 1)

    def test_theramore_mage_tower_west_street_auto_start_3d_lead_in_valid(self):
        import json
        from wowclient.nav3d import DEFAULT_EXCLUSIONS_PATH, compute_max_uphill_slope, path_exclusion_hits

        exclusions = json.loads(Path(DEFAULT_EXCLUSIONS_PATH).read_text(encoding='utf-8')).get('exclusions', [])
        for start_xyz in ((-3711.9, -4406.7, 13.0), (-3711.9, -4406.7, 17.35), (-3711.9, -4406.7)):
            plan = select_start_mode_and_plan(
                self.route_data,
                start_pos_world=start_xyz,
                start_mode='auto',
            )
            self.assertEqual(plan.start_mode, 'theramore_city')
            self.assertEqual(plan.spine_start_combined_idx, 0)
            self.assertFalse(plan.skip_great_lift)
            self.assertGreaterEqual(len(plan.lead_in_waypoints_world), 5)
            # Must end cleanly at entry_route_1[0]
            end_pt = plan.lead_in_waypoints_world[-1]
            entry0 = self.route_data.entry_route_1_world[0]
            self.assertLessEqual(math.hypot(end_pt[0] - entry0[0], end_pt[1] - entry0[1]), 1.0)
            # Must route through Theramore West Gate archway (-3663.57, -4393.95) & never clip city wall
            near_west_gate = any(
                math.hypot(p[0] - (-3663.57), p[1] - (-4393.95)) <= 12.0
                for p in plan.lead_in_waypoints_world
            )
            self.assertTrue(near_west_gate, f'Lead-in missed Theramore West Gate: {plan.lead_in_waypoints_world}')
            max_slope, bad_edges = compute_max_uphill_slope(plan.lead_in_waypoints_world)
            self.assertEqual(bad_edges, [], f'Bad slope edges ({max_slope} deg) for {start_xyz}')
            ex_hits = path_exclusion_hits(plan.lead_in_waypoints_world, 1, exclusions)
            self.assertEqual(ex_hits, [], f'Exclusion hits for {start_xyz}: {ex_hits}')

    def test_cli_cmd_dustwallow_to_gadgetzan_signature_matches_transit_runner(self):
        import inspect
        from wowclient.town import get_flight_master_profile, unlock_flight_master

        gad_fm = get_flight_master_profile('gadgetzan')
        self.assertEqual(gad_fm.npc_name, 'Bera Stonehammer')
        inspect.signature(unlock_flight_master).bind(
            object(),
            spec=gad_fm,
            close_after=True,
            audit_taxi=True,
        )
        inspect.signature(run_dustwallow_to_gadgetzan_transit).bind(
            object(),
            start_mode='auto',
            max_deaths=4,
            unlock_flight_fn=lambda _r: {},
        )

    def test_spirit_healer_ghost_at_9_3_yd_walks_close_to_sh_world_xyz(self):
        """Fix (a): when ghost stands >4.5 yd (e.g. 9.3 yd) from `gy.spirit_healer_world_xyz`,
        `resurrect_at_spirit_healer_ui` must walk all the way to `gy.spirit_healer_world_xyz`
        with `arrival_yd=3.2` and `use_nav3d=False`; when <=4.5 yd it skips walking."""
        from unittest import mock
        import wowclient.kalimdor_transit as kt

        pgy = self.route_data.primary_graveyard
        sh_x, sh_y, sh_z = pgy.spirit_healer_world_xyz

        # 1) Ghost at 9.3 yd away from Spirit Healer body (already released)
        rt_far = _FakeRuntime(_make_state(
            sh_x + 9.3, sh_y, sh_z,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=1,
            max_health=1600,
            corpse_exists=True,
        ))
        walked_wps: list[tuple[float, float, float]] = []
        walk_wrapper_calls: list[dict] = []
        orig_walk = kt._walk_world_waypoints

        def spy_walk(runtime, waypoints, **kwargs):
            walk_wrapper_calls.append({'waypoints': tuple(waypoints), 'kwargs': dict(kwargs)})
            return orig_walk(runtime, waypoints, **kwargs)

        def fake_walk_step(runtime, wp, st, **kwargs):
            walked_wps.append(tuple(wp))
            runtime.state = _make_state(
                wp[0], wp[1], wp[2],
                zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
                dead=True,
                health=1,
                max_health=1600,
                corpse_exists=True,
            )
            return dict(ok=True, state=dict(runtime.state))

        def fake_hover(runtime, gy, st):
            # Must already be within 4.5 yd of Spirit Healer body before interacting
            self.assertLessEqual(
                math.hypot(st['world_x'] - sh_x, st['world_y'] - sh_y),
                4.5,
            )
            runtime.state['mouse_focus_hash'] = HASH_GOSSIP_TITLE_BUTTON1
            return dict(ok=True, state=dict(runtime.state))

        def fake_click(runtime, xy_pt, btn_name, *, allow_ghost=False, **kwargs):
            if btn_name == 'GossipTitleButton1':
                runtime.state['mouse_focus_hash'] = HASH_STATIC_POPUP_BUTTON1
                return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
            if btn_name == 'StaticPopup1Button1':
                runtime.state.update(dead=False, corpse_exists=False, health=400, max_health=400)
                return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
            return dict(ok=False, button_name=btn_name, state=dict(runtime.state))

        with mock.patch.object(kt, '_walk_world_waypoints', side_effect=spy_walk):
            res_far = resurrect_at_spirit_healer_ui(
                rt_far,
                self.route_data,
                baseline_max_health=1600,
                walk_step_fn=fake_walk_step,
                hover_interact_fn=fake_hover,
                click_button_fn=fake_click,
            )

        self.assertTrue(res_far['ok'], res_far)
        self.assertEqual(len(walk_wrapper_calls), 1)
        self.assertEqual(walk_wrapper_calls[0]['waypoints'][-1], pgy.spirit_healer_world_xyz)
        self.assertAlmostEqual(walk_wrapper_calls[0]['kwargs']['arrival_yd'], 3.2)
        self.assertFalse(walk_wrapper_calls[0]['kwargs']['use_nav3d'])
        self.assertEqual(walked_wps[-1], pgy.spirit_healer_world_xyz)

        # 2) Ghost already within <= 4.5 yd (3.0 yd) -> skips walking to Spirit Healer
        rt_close = _FakeRuntime(_make_state(
            sh_x + 3.0, sh_y, sh_z,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=1,
            max_health=1600,
            corpse_exists=True,
        ))
        walked_close: list = []
        res_close = resurrect_at_spirit_healer_ui(
            rt_close,
            self.route_data,
            baseline_max_health=1600,
            walk_step_fn=lambda r, wp, st, **kw: walked_close.append(wp) or dict(ok=True, state=dict(r.state)),
            hover_interact_fn=fake_hover,
            click_button_fn=fake_click,
        )
        self.assertTrue(res_close['ok'], res_close)
        self.assertIsNone(res_close['walk_to_sh'])
        self.assertEqual(walked_close, [])

    def test_spirit_healer_two_stage_static_popup_already_focused_and_candidates(self):
        """Fix (b): WoW 3.3.5a Lv11+ two sequential `StaticPopup1Button1` confirmations,
        skip hover+gossip when `mouse_focus_hash == HASH_STATIC_POPUP_BUTTON1`, candidate
        coordinate coverage (`x=874, y=264..376` & gossip `y=236..332`), and 3-round cap."""
        # 1) Candidate table coverage assertions
        popup_x874_ys = [y for x, y in SPIRIT_HEALER_POPUP_SCREEN_CANDIDATES if x == 874]
        self.assertGreaterEqual(len(popup_x874_ys), 8)
        self.assertEqual(SPIRIT_HEALER_POPUP_SCREEN_CANDIDATES[0][0], 874)
        self.assertLessEqual(min(popup_x874_ys), 264)
        self.assertGreaterEqual(max(popup_x874_ys), 376)

        gossip_ys = [xy_pt[1] for xy_pt, btn in SPIRIT_HEALER_GOSSIP_CANDIDATES if btn == 'GossipTitleButton1']
        self.assertEqual(len(gossip_ys), len(SPIRIT_HEALER_GOSSIP_CANDIDATES))
        self.assertLessEqual(min(gossip_ys), 236)
        self.assertGreaterEqual(max(gossip_ys), 332)

        pgy = self.route_data.primary_graveyard
        sh_x, sh_y, sh_z = pgy.spirit_healer_world_xyz

        # 2) Two sequential StaticPopup1Button1 confirmations (Popup 1 keeps dead=True, Popup 2 revives)
        rt_two = _FakeRuntime(_make_state(
            sh_x + 2.0, sh_y, sh_z,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=1,
            max_health=1600,
            corpse_exists=True,
        ))
        popup_clicks: list[tuple[tuple[int, int], str]] = []
        gossip_clicks: list[tuple[int, int]] = []

        def fake_hover(runtime, gy, st):
            runtime.state['mouse_focus_hash'] = HASH_GOSSIP_TITLE_BUTTON1
            return dict(ok=True, state=dict(runtime.state))

        def fake_click_two_stage(runtime, xy_pt, btn_name, *, coord_space='screen', allow_ghost=False, **kwargs):
            self.assertTrue(allow_ghost)
            if btn_name == 'GossipTitleButton1':
                if xy_pt == (101, 318):
                    gossip_clicks.append(xy_pt)
                    runtime.state['mouse_focus_hash'] = HASH_STATIC_POPUP_BUTTON1
                    return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
                return dict(ok=False, button_name=btn_name, state=dict(runtime.state))
            if btn_name == 'StaticPopup1Button1':
                # Only match left-of-center x=874 candidate (realistic 2-button XP_LOSS popup)
                if xy_pt == (874, 344):
                    popup_clicks.append((xy_pt, coord_space))
                    if len(popup_clicks) == 1:
                        # Popup 1 accepted -> still dead, Popup 2 now open
                        runtime.state['dead'] = True
                        runtime.state['mouse_focus_hash'] = HASH_STATIC_POPUP_BUTTON1
                    else:
                        # Popup 2 accepted -> resurrected with Resurrection Sickness
                        runtime.state.update(
                            dead=False,
                            corpse_exists=False,
                            health=400,
                            max_health=400,
                            mouse_focus_hash=0,
                        )
                    return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
                return dict(ok=False, button_name=btn_name, state=dict(runtime.state))
            return dict(ok=False, button_name=btn_name, state=dict(runtime.state))

        res_two = resurrect_at_spirit_healer_ui(
            rt_two,
            self.route_data,
            baseline_max_health=1600,
            hover_interact_fn=fake_hover,
            click_button_fn=fake_click_two_stage,
        )
        self.assertTrue(res_two['ok'], res_two)
        self.assertEqual(res_two['result'], 'resurrected_at_spirit_healer')
        self.assertTrue(res_two['resurrection_sickness_active'])
        self.assertEqual(gossip_clicks, [(101, 318)])
        self.assertEqual(len(popup_clicks), 2)
        self.assertEqual(popup_clicks, [((874, 344), 'screen'), ((874, 344), 'screen')])

        # 3) Already-focused StaticPopup1Button1 skips hover_interact_fn and GossipTitleButton1
        rt_focused = _FakeRuntime(_make_state(
            sh_x + 2.0, sh_y, sh_z,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=1,
            max_health=1600,
            corpse_exists=True,
            mouse_focus_hash=HASH_STATIC_POPUP_BUTTON1,
        ))
        hover_called = [0]
        btn_seen: list[str] = []

        def forbid_hover(runtime, gy, st):
            hover_called[0] += 1
            return dict(ok=True, state=dict(runtime.state))

        def click_focused(runtime, xy_pt, btn_name, *, allow_ghost=False, **kwargs):
            btn_seen.append(btn_name)
            if btn_name == 'StaticPopup1Button1' and xy_pt == (874, 296):
                if btn_seen.count('StaticPopup1Button1') >= 2:
                    runtime.state.update(dead=False, corpse_exists=False, health=400, max_health=400, mouse_focus_hash=0)
                return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
            return dict(ok=False, button_name=btn_name, state=dict(runtime.state))

        res_focused = resurrect_at_spirit_healer_ui(
            rt_focused,
            self.route_data,
            baseline_max_health=1600,
            hover_interact_fn=forbid_hover,
            click_button_fn=click_focused,
        )
        self.assertTrue(res_focused['ok'], res_focused)
        self.assertEqual(hover_called[0], 0)
        self.assertEqual(res_focused['interact']['reason'], 'popup_already_focused')
        self.assertNotIn('GossipTitleButton1', btn_seen)
        self.assertEqual(btn_seen.count('StaticPopup1Button1'), 2)

        # 4) Caps StaticPopup1Button1 attempts at 3 rounds when player stays dead
        rt_cap = _FakeRuntime(_make_state(
            sh_x + 2.0, sh_y, sh_z,
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
            dead=True,
            health=1,
            max_health=1600,
            corpse_exists=True,
            mouse_focus_hash=HASH_STATIC_POPUP_BUTTON1,
        ))
        popup_ok_rounds = [0]

        def click_never_revives(runtime, xy_pt, btn_name, **kwargs):
            if btn_name == 'StaticPopup1Button1' and xy_pt == (874, 296):
                popup_ok_rounds[0] += 1
                return dict(ok=True, button_name=btn_name, state=dict(runtime.state))
            return dict(ok=False, button_name=btn_name, state=dict(runtime.state))

        res_cap = resurrect_at_spirit_healer_ui(
            rt_cap,
            self.route_data,
            baseline_max_health=1600,
            wait_alive_s=0.4,
            hover_interact_fn=forbid_hover,
            click_button_fn=click_never_revives,
        )
        self.assertFalse(res_cap['ok'])
        self.assertEqual(res_cap['result'], 'spirit_healer_confirm_timeout')
        self.assertEqual(popup_ok_rounds[0], 3)

    def test_walk_world_waypoints_dynamic_timeout_for_1015_yd_shimmering_flats_leg(self):
        """Fix (c): `_walk_world_waypoints` scales `timeout = max(timeout_s, leg_dist_yd / 4.5 + 25.0)`
        so Shimmering Flats `WP[119->120]` (~1,015 yd) passes `timeout >= 250s` while short legs
        preserve the `timeout_s` floor."""
        import inspect
        from unittest import mock
        import wowclient.kalimdor_transit as kt
        from wowclient.navigation import WalkResult, walk_to_waypoint

        real_walk_sig = inspect.signature(walk_to_waypoint)
        wp119 = self.route_data.combined_waypoints_world[119]
        wp120 = self.route_data.combined_waypoints_world[120]
        leg_dist = math.hypot(wp120[0] - wp119[0], wp120[1] - wp119[1])
        self.assertGreaterEqual(leg_dist, 1010.0)

        rt = _StrictClientRuntimeStub(_make_state(
            wp119[0], wp119[1], wp119[2],
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
        ))
        walk_calls: list[dict] = []

        def checked_walk(*args, **kwargs):
            bound = real_walk_sig.bind(*args, **kwargs)
            bound.apply_defaults()
            walk_calls.append(dict(bound.arguments))
            goal = bound.arguments['goal']
            zh = bound.arguments['zone_hash']
            wx, wy = transit_norm_to_world(goal[0], goal[1], zh)
            rt.state.update(pos_x=goal[0], pos_y=goal[1], world_x=wx, world_y=wy)
            return WalkResult(reached=True, reason='arrived', state=dict(rt.state))

        with mock.patch.object(kt, 'walk_to_waypoint', side_effect=checked_walk):
            res_long = kt._walk_world_waypoints(
                rt,
                [wp120],
                read_fn=rt.read,
                timeout_s=45.0,
                use_nav3d=False,
                lease_type=_InstantLease,
            )

        self.assertTrue(res_long['ok'], res_long)
        self.assertEqual(len(walk_calls), 1)
        expected_long_timeout = leg_dist / 4.5 + 25.0
        self.assertGreaterEqual(walk_calls[0]['timeout'], 250.0)
        self.assertAlmostEqual(walk_calls[0]['timeout'], expected_long_timeout, delta=0.5)

        # Short 20 yd leg must preserve the 45.0s floor
        walk_calls.clear()
        rt_short = _StrictClientRuntimeStub(_make_state(
            wp119[0], wp119[1], wp119[2],
            zone_hash=HASH_ZONE_THOUSAND_NEEDLES,
        ))
        short_wp = (wp119[0] - 20.0, wp119[1], wp119[2])
        with mock.patch.object(kt, 'walk_to_waypoint', side_effect=checked_walk):
            res_short = kt._walk_world_waypoints(
                rt_short,
                [short_wp],
                read_fn=rt_short.read,
                timeout_s=45.0,
                use_nav3d=False,
                lease_type=_InstantLease,
            )
        self.assertTrue(res_short['ok'], res_short)
        self.assertEqual(len(walk_calls), 1)
        self.assertAlmostEqual(walk_calls[0]['timeout'], 45.0, places=3)


if __name__ == '__main__':
    unittest.main()
