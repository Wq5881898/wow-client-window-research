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


if __name__ == '__main__':
    unittest.main()
