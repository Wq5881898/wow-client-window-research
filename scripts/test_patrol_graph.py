"""Unit tests for the unified, zero-dependency `wowclient.patrol_graph` module.

Covers all 5 anti-backtrack invariants from doc 352 §4 plus client 3D-safety invariants:
  1. Shuffled IDs & shuffled vertex arrays for open paths and closed loops (`:8820` edges).
  2. Multi-hop forward skip (>2 edges) after combat displacement without pulling backward.
  3. 3D-safety gate (`leg_allowed_fn` / `point_blocked_fn`) blocking unsafe shortcuts.
  4. Strict commit-on-arrival (`is_partial_chunk=True` / mid-leg `select_at_end` non-commit,
     plus skipped intermediate edge accounting).
  5. Anti-ping-pong lap counting & lap-reset gate across multi-hop wrap boundaries.
  6. Anti-backtrack reanchor forbidding `(k -> k-1)` 1-step regressions.
  7. Global 4.0 yd min spacing, bidirectional 44 deg slope validation, and route timeout.
"""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.patrol_graph import (
    DEFAULT_MAX_SLOPE_DEG,
    DEFAULT_MIN_WAYPOINT_SPACING_YD,
    advance_patrol_cursor_forward,
    compute_completed_laps,
    compute_max_uphill_slope,
    compute_route_timeout_s,
    directed_forward_edge_chain,
    dist_2d,
    enforce_min_spacing_3d,
    has_passed_vertex_forward,
    is_hairpin_vertex,
    is_lap_reset_ready,
    order_waypoints_by_edges,
    record_edge_connector_outcome,
    select_forward_reanchor_idx,
    vertex_turn_angle_deg,
)
from wowclient.route_library import (
    order_atlas_waypoints_by_edges,
    order_atlas_waypoints_by_edges_with_loop,
)


def _circle_loop(n=12, radius=100.0):
    """Counter-clockwise cyclic loop of `n` points in 2D yards."""
    pts = []
    for i in range(n):
        ang = 2.0 * math.pi * i / n
        pts.append((radius * math.cos(ang), radius * math.sin(ang)))
    return pts


class TestPatrolGraphUnified(unittest.TestCase):
    def test_1_shuffled_closed_loop_and_open_path_topology(self):
        # Reproduce exact :8820 enlarged 巡逻路线2 pattern:
        # 20 vertices where nodes 18, 19, 17, 16 were inserted out-of-order in a closed loop.
        n = 20
        logical_order = list(range(16)) + [18, 19, 17, 16]
        wps = [{'xyz': [float(i * 10), float(i), 50.0]} for i in range(n)]
        closed_edges = [[logical_order[i], logical_order[(i + 1) % n]] for i in range(n)]

        # Direct `order_waypoints_by_edges` with allow_cycle=True
        ordered, is_closed = order_waypoints_by_edges(wps, closed_edges, allow_cycle=True)
        self.assertTrue(is_closed)
        self.assertEqual([int(p['xyz'][0] // 10) for p in ordered], logical_order)

        # `order_atlas_waypoints_by_edges` default rejects cycle (overland transit safety),
        # while `allow_cycle=True` OR payload `loop=True` succeeds cleanly!
        with self.assertRaises(ValueError):
            order_atlas_waypoints_by_edges({'waypoints': wps, 'edges': closed_edges})

        ordered_cycle = order_atlas_waypoints_by_edges(
            {'waypoints': wps, 'edges': closed_edges},
            allow_cycle=True,
        )
        self.assertEqual([int(p[0] // 10) for p in ordered_cycle], logical_order)

        ordered_loop_flag, closed_flag = order_atlas_waypoints_by_edges_with_loop(
            {'waypoints': wps, 'edges': closed_edges, 'loop': True},
            allow_cycle=False,
        )
        self.assertTrue(closed_flag)
        self.assertEqual([int(p[0] // 10) for p in ordered_loop_flag], logical_order)

        # Open path with out-of-order inserted vertices
        open_edges = [[logical_order[i], logical_order[i + 1]] for i in range(n - 1)]
        ordered_open, is_closed_open = order_atlas_waypoints_by_edges_with_loop(
            {'waypoints': wps, 'edges': open_edges},
            allow_cycle=True,
        )
        self.assertFalse(is_closed_open)
        self.assertEqual([int(p[0] // 10) for p in ordered_open], logical_order)

    def test_2_combat_displacement_skips_multiple_farther_corners_forward(self):
        # Straight-ish forward segment of an 8-point loop:
        # C0=(0,0), C1=(20,0), C2=(40,0), C3=(60,0), C4=(80,0), then return arc C5..C7.
        corners = [
            (0.0, 0.0), (20.0, 0.0), (40.0, 0.0), (60.0, 0.0),
            (80.0, 0.0), (80.0, 60.0), (40.0, 60.0), (0.0, 60.0),
        ]
        # Cursor was heading to C1 (idx=1), but combat/kiting pushed player all the way to (58, 2)
        # right next to C3 (idx=3) — >2 edges past C1!
        res = advance_patrol_cursor_forward(
            (58.0, 2.0),
            corners,
            corner_idx=1,
            dist_fn=dist_2d,
            arrival_radius=4.0,
            margin=0.5,
            max_skip_hops=4,
        )
        # Should skip C1 (1) and C2 (2), land on C3 (3), and since dist((58,2), (60,0)) = 2.83 <= 4.0,
        # also commit arrival on C3 -> advance to C4 (idx=4)!
        self.assertEqual(res.skipped_indices, (1, 2))
        self.assertEqual(res.skipped_count, 2)
        self.assertEqual(res.arrived_count, 1)
        self.assertEqual(res.new_idx, 4)
        self.assertEqual(res.total_advances, 3)

    def test_3_3d_safety_gate_blocks_unsafe_shortcut_across_cliff_or_hazard(self):
        corners = [
            (0.0, 0.0), (20.0, 0.0), (40.0, 0.0), (60.0, 0.0),
            (80.0, 0.0), (80.0, 60.0), (40.0, 60.0), (0.0, 60.0),
        ]
        # Player is at (55, 5): C3=(60,0) is closest, C2=(40,0) is closer than C1=(20,0),
        # BUT suppose a cliff/vmap wall blocks direct leg to C3=(60,0)!
        res = advance_patrol_cursor_forward(
            (55.0, 5.0),
            corners,
            corner_idx=1,
            dist_fn=dist_2d,
            arrival_radius=4.0,
            margin=0.5,
            leg_allowed_fn=lambda _a, b: b != (60.0, 0.0),
            max_skip_hops=4,
        )
        # Must skip C1 -> C2 (safe), and STOP at C2 instead of cutting across the blocked C3 leg!
        self.assertEqual(res.skipped_indices, (1,))
        self.assertEqual(res.new_idx, 2)

        # Also verify `point_blocked_fn` (e.g. dynamic hazard circle on C2) stops skip cleanly.
        res_hz = advance_patrol_cursor_forward(
            (55.0, 5.0),
            corners,
            corner_idx=1,
            dist_fn=dist_2d,
            arrival_radius=4.0,
            margin=0.5,
            point_blocked_fn=lambda b: b == (40.0, 0.0),
            max_skip_hops=4,
        )
        self.assertEqual(res_hz.skipped_indices, ())
        self.assertEqual(res_hz.new_idx, 1)

    def test_4_edge_connector_strict_commit_on_arrival_and_skipped_edge_tracking(self):
        # Shuffled edge IDs & shuffled array order (doc 352 §4 items 1, 2, 3, 4)
        edges = [
            {'id': 'e_c', 'path': [(40.0, 0.0), (60.0, 0.0)]},
            {'id': 'e_a', 'path': [(0.0, 0.0), (20.0, 0.0)]},
            {'id': 'e_d', 'path': [(60.0, 0.0), (80.0, 0.0)]},
            {'id': 'e_b', 'path': [(20.0, 0.0), (40.0, 0.0)]},
            {'id': 'e_wrap', 'path': [(80.0, 0.0), (0.0, 0.0)]},
        ]
        attempted = {'e_a'}
        completed = {'e_a'}

        # Combat pushed player to (58, 1), past e_b (end 40,0) right up to e_c (end 60,0)
        chain = directed_forward_edge_chain(
            (58.0, 1.0), edges, attempted, last_edge_id='e_a', tol=2.5, margin=0.5
        )
        # Should skip e_b and target e_c first!
        self.assertEqual(chain[0][0], 'e_c')

        # 3D safety gate on directed_forward_edge_chain: if shortcut to e_c is blocked, keep e_b!
        chain_safe = directed_forward_edge_chain(
            (58.0, 1.0),
            edges,
            attempted,
            last_edge_id='e_a',
            tol=2.5,
            margin=0.5,
            leg_allowed_fn=lambda _here, pt: pt != (60.0, 0.0),
        )
        self.assertEqual(chain_safe[0][0], 'e_b')

        # Partial chunk (`is_partial_chunk=True`) or mid-leg combat (`arrived='select_at_end'`)
        # far from target (30 yd away) MUST NOT commit completion!
        full_chain = [('e_b', (40.0, 0.0)), ('e_c', (60.0, 0.0)), ('e_d', (80.0, 0.0))]
        self.assertIsNone(
            record_edge_connector_outcome(
                (60.0, 0.0), True, (30.0, 0.0), edges, attempted, completed, full_chain,
                is_partial_chunk=True, reach_tol=6.0,
            )
        )
        self.assertIsNone(
            record_edge_connector_outcome(
                (60.0, 0.0), 'select_at_end', (30.0, 0.0), edges, attempted, completed, full_chain,
                is_partial_chunk=False, reach_tol=6.0,
            )
        )
        self.assertNotIn('e_c', completed)
        self.assertNotIn('e_b', attempted)

        # Genuine arrival at e_c -> commits e_c AND marks skipped e_b as attempted!
        matched = record_edge_connector_outcome(
            (60.0, 0.0), True, (59.5, 0.2), edges, attempted, completed, full_chain,
            is_partial_chunk=False, reach_tol=6.0,
        )
        self.assertEqual(matched, ['e_c'])
        self.assertIn('e_c', completed)
        self.assertIn('e_c', attempted)
        self.assertIn('e_b', attempted)

        # Re-querying forward chain from new last_edge_id='e_c' NEVER re-selects e_b!
        chain_next = directed_forward_edge_chain((59.5, 0.2), edges, attempted, last_edge_id='e_c')
        self.assertNotIn('e_b', [eid for eid, _ in chain_next])
        self.assertEqual(chain_next[0][0], 'e_d')

    def test_5_anti_ping_pong_lap_reset_and_wrap_counting(self):
        # Doc 352 §2.3: 10-edge loop must NOT reset after 1..7 completed edges; resets at >= 8 (N-2).
        self.assertFalse(is_lap_reset_ready({'e0'}, 10))
        self.assertFalse(is_lap_reset_ready({f'e{i}' for i in range(7)}, 10))
        self.assertTrue(is_lap_reset_ready({f'e{i}' for i in range(8)}, 10))

        # Floor-div lap accounting across a multi-hop skip over wrap boundary (N=4):
        # advances=0 -> 0, advances=1 (reached start) -> 0, advances=4 -> 0,
        # multi-hop jump advances=4 -> 6 (skipping corner 0 + corner 1) -> MUST detect 1 lap!
        self.assertEqual(compute_completed_laps(0, 4), 0)
        self.assertEqual(compute_completed_laps(1, 4), 0)
        self.assertEqual(compute_completed_laps(4, 4), 0)
        self.assertEqual(compute_completed_laps(5, 4), 1)
        self.assertEqual(compute_completed_laps(6, 4), 1)
        self.assertEqual(compute_completed_laps(9, 4), 2)

    def test_6_anti_backtrack_reanchor_forbids_k_minus_1(self):
        route = _circle_loop(12, radius=100.0)
        # Suppose cursor was at idx=5, and player got pushed slightly closer to idx=4 (k-1)
        # than to idx=5 (k):
        p4 = route[4]
        p5 = route[5]
        # Place player 1 yd from p4 (much closer to k-1 than to k!)
        near_k_minus_1 = (p4[0] + 0.5, p4[1] + 0.5)
        self.assertLess(dist_2d(near_k_minus_1, p4), dist_2d(near_k_minus_1, p5))

        chosen = select_forward_reanchor_idx(
            near_k_minus_1,
            route,
            current_idx=5,
            dist_fn=dist_2d,
        )
        # MUST NOT backtrack to idx=4 (k-1)! Must stay at idx=5 (or advance forward).
        self.assertNotEqual(chosen, 4)
        self.assertEqual(chosen, 5)

        # If player was displaced far forward near idx=7, chooses idx=7 (within forward window).
        p7 = route[7]
        near_7 = (p7[0] + 1.0, p7[1] - 1.0)
        self.assertEqual(
            select_forward_reanchor_idx(near_7, route, current_idx=5, dist_fn=dist_2d),
            7,
        )

    def test_7_shared_geometry_spacing_slope_and_timeout(self):
        # 4.0 yd min spacing drops dense micro-vertices while preserving start & goal
        raw = [
            (0.0, 0.0, 10.0),
            (1.2, 0.0, 10.0),
            (2.8, 0.0, 10.0),
            (5.0, 0.0, 10.0),
            (6.1, 0.0, 10.0),
            (10.0, 0.0, 10.0),
            (11.5, 0.0, 10.0),  # too close to goal (12.0) -> dropped
            (12.0, 0.0, 10.0),
        ]
        spaced = enforce_min_spacing_3d(raw, min_spacing_yd=DEFAULT_MIN_WAYPOINT_SPACING_YD)
        self.assertEqual(spaced[0], raw[0])
        self.assertEqual(spaced[-1], raw[-1])
        self.assertEqual(spaced, [(0.0, 0.0, 10.0), (5.0, 0.0, 10.0), (12.0, 0.0, 10.0)])

        # Bidirectional slope detects steep downhill cliffs as well as uphill cliffs
        cliff_down = [(0.0, 0.0, 100.0), (5.0, 0.0, 90.0)]  # atan2(10, 5) = 63.4 deg
        max_deg, bad = compute_max_uphill_slope(cliff_down, max_slope_deg=DEFAULT_MAX_SLOPE_DEG, bidirectional=True)
        self.assertGreater(max_deg, 60.0)
        self.assertEqual(len(bad), 1)

        # Distance-proportional overland timeout
        self.assertEqual(compute_route_timeout_s([(0, 0, 0), (50, 0, 0)]), 120.0)
        self.assertAlmostEqual(
            compute_route_timeout_s([(0, 0, 0), (700, 0, 0)]),
            (700.0 / 7.0) * 2.0 + 60.0,
            places=6,
        )

    def test_8_hairpin_spur_is_never_clipped_by_closer_next_skip(self):
        """Regression for 2027-01-02 live WPL Sorrow Hill WP#2 -> WP#3 (176.9 deg) -> WP#4:
        When approaching a deliberate V-shaped U-turn spur, WP#4 (return leg) is closer to
        WP#2 (10.0 yd) than WP#3 (tip, 20.4 yd). Both `advance_patrol_cursor_forward` AND
        `directed_forward_edge_chain` MUST NEVER short-circuit WP#3!
        """
        wp1 = (1155.56, -1778.47)
        wp2 = (1165.57, -1779.34)
        wp3_tip = (1183.34, -1769.41)  # 176.9 deg hairpin tip
        wp4_ret = (1174.03, -1773.97)  # 10.0 yd from wp2, 10.4 yd from wp3
        wp5 = (1100.0, -1810.0)
        corners = [wp1, wp2, wp3_tip, wp4_ret, wp5]

        self.assertGreater(vertex_turn_angle_deg(wp2, wp3_tip, wp4_ret), 170.0)
        self.assertTrue(is_hairpin_vertex(wp2, wp3_tip, wp4_ret))
        self.assertFalse(has_passed_vertex_forward(wp2, wp2, wp3_tip, wp4_ret))
        self.assertLess(dist_2d(wp2, wp4_ret), dist_2d(wp2, wp3_tip))

        # 1. Cyclic corner cursor arriving at wp2 -> MUST target wp3_tip (idx=2), NEVER skip to wp4_ret (idx=3)!
        res = advance_patrol_cursor_forward(
            wp2,
            corners,
            corner_idx=1,
            dist_fn=dist_2d,
            arrival_radius=4.0,
            margin=0.5,
            max_skip_hops=4,
        )
        self.assertEqual(res.arrived_count, 1)
        self.assertEqual(res.skipped_count, 0)
        self.assertEqual(res.new_idx, 2)

        # Even if combat occurred right at wp2 (with cursor already on wp3_tip), MUST STILL visit wp3_tip!
        res_mid = advance_patrol_cursor_forward(
            wp2,
            corners,
            corner_idx=2,
            dist_fn=dist_2d,
            arrival_radius=4.0,
            margin=0.5,
            max_skip_hops=4,
        )
        self.assertEqual(res_mid.skipped_count, 0)
        self.assertEqual(res_mid.new_idx, 2)

        # 2. Pure-network edge-dict `directed_forward_edge_chain` MUST ALSO preserve the hairpin tip!
        edges = [
            {'id': 'e_in', 'path': [wp1, wp2]},
            {'id': 'e_spur', 'path': [wp2, wp3_tip]},
            {'id': 'e_back', 'path': [wp3_tip, wp4_ret]},
            {'id': 'e_exit', 'path': [wp4_ret, wp5]},
        ]
        chain = directed_forward_edge_chain(
            wp2, edges, attempted={'e_in'}, last_edge_id='e_in', tol=2.5, margin=0.5
        )
        self.assertEqual(chain[0][0], 'e_spur', 'Hairpin tip edge MUST NOT be skipped by closer-next rule!')

        # 3. Contrast: on a smooth 90 deg bend where combat genuinely pushed player onto the outgoing leg,
        # skipping the already-passed bend corner still works cleanly!
        bend = [(0.0, 0.0), (40.0, 0.0), (40.0, 40.0), (0.0, 40.0)]
        res_bend = advance_patrol_cursor_forward(
            (38.0, 35.0), bend, corner_idx=1, dist_fn=dist_2d, arrival_radius=4.0, margin=0.5, max_skip_hops=2
        )
        self.assertEqual(res_bend.skipped_indices, (1,))
        self.assertEqual(res_bend.new_idx, 2)


if __name__ == '__main__':
    unittest.main()
