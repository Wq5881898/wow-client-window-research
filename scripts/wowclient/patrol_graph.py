"""Unified, zero-dependency directed-graph patrol, anti-backtrack, and 3D-safe geometry core.

Designed as a **single portable standard-library module** (zero Windows/GUI/Lua/probe
dependencies) that both the WoW client driver (`scripts/wowclient/`) and external
navigation/pure-network stacks can share verbatim as the canonical reference.

Core guarantees (unifying client 3D safety + doc 352 anti-backtrack invariants):
  1. **Topology-First Graph Ordering (`order_waypoints_by_edges`, `directed_forward_edge_chain`)**:
     Never relies on JSON array order or vertex/edge ID ordering. Strictly follows directed
     `edges` (`u -> v` or `end -> next start` within `tol`) for BOTH open paths and closed
     patrol loops, rejecting broken/branching/orphan/ambiguous graphs explicitly.
  2. **3D-Safe Multi-Hop Forward Closer-Next Skip (`advance_patrol_cursor_forward`)**:
     After combat/kite displacement, uses a `while` loop to skip multiple farther leading
     waypoints ONLY along the forward loop direction AND ONLY when every skipped shortcut
     passes the caller's 3D safety gate (`leg_allowed_fn`: `.mmap` bidirectional slope
     <= 44 deg + `.vmap` collision + exclusion boxes + dynamic hazards). Bounded to at most
     `len(corners) - 2` hops so it can never wrap backward or trigger single-edge ping-pong.
  3. **Strict Commit-On-Arrival & Anti-Ping-Pong Lap Counting (`record_edge_connector_outcome`,
     `is_lap_reset_ready`, `compute_completed_laps`)**:
     Mid-leg combat/chunk interruptions never falsely mark unreached edges completed; skipped
     intermediate edges are accounted for consistently so laps are never missed or double-counted.
  4. **Anti-Backtrack Reanchor (`select_forward_reanchor_idx`)**:
     After retreat/out-of-bounds recovery, selects the nearest safe waypoint inside the
     forward window from `current_idx`, excluding the immediate backward vertex `(k - 1) % N`
     when `N >= 4` (eliminating `(k -> k-1)` 1-step regressions).
  5. **Global Minimum Waypoint Spacing & Slope Validation (`enforce_min_spacing_3d`,
     `compute_max_uphill_slope`, `compute_route_timeout_s`)**:
     Drops raw Detour micro-vertices `< 4.0 yd`, checks bidirectional 3D slope (`<= 44 deg`),
     and computes distance-proportional overland timeouts (`max(120, yd/7*2 + 60)`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

DEFAULT_MIN_WAYPOINT_SPACING_YD = 4.0
DEFAULT_MAX_SLOPE_DEG = 44.0
DEFAULT_EDGE_ADJACENCY_TOL_YD = 2.5
DEFAULT_SKIP_MARGIN_YD = 0.5
DEFAULT_REACH_TOL_YD = 6.0
DEFAULT_HAIRPIN_TURN_DEG = 100.0


@dataclass(frozen=True)
class ForwardAdvanceResult:
    """Result of advancing a cyclic patrol cursor with 3D-safe multi-hop closer-next skip."""

    new_idx: int
    arrived_count: int
    skipped_count: int
    skipped_indices: tuple[int, ...] = ()

    @property
    def total_advances(self) -> int:
        return int(self.arrived_count) + int(self.skipped_count)


def dist_2d(a: Sequence[float], b: Sequence[float]) -> float:
    """Euclidean 2D distance between two `(x, y, ...)` points."""
    return math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))


def _point_to_segment_dist_2d(pt: Sequence[float], a: Sequence[float], b: Sequence[float]) -> float:
    dx = float(b[0]) - float(a[0])
    dy = float(b[1]) - float(a[1])
    seg_len2 = dx * dx + dy * dy
    if seg_len2 <= 1e-12:
        return dist_2d(pt, a)
    t = max(0.0, min(1.0, ((float(pt[0]) - float(a[0])) * dx + (float(pt[1]) - float(a[1])) * dy) / seg_len2))
    return math.hypot(float(pt[0]) - (float(a[0]) + t * dx), float(pt[1]) - (float(a[1]) + t * dy))


def vertex_turn_angle_deg(
    prev_pt: Sequence[float],
    cur_pt: Sequence[float],
    next_pt: Sequence[float],
) -> float:
    """Return the 2D deflection angle in `[0, 180]` degrees at `cur_pt` (`0` = straight, `180` = U-turn)."""
    ux = float(cur_pt[0]) - float(prev_pt[0])
    uy = float(cur_pt[1]) - float(prev_pt[1])
    vx = float(next_pt[0]) - float(cur_pt[0])
    vy = float(next_pt[1]) - float(cur_pt[1])
    n_u = math.hypot(ux, uy)
    n_v = math.hypot(vx, vy)
    if n_u <= 1e-9 or n_v <= 1e-9:
        return 0.0
    cos_val = max(-1.0, min(1.0, (ux * vx + uy * vy) / (n_u * n_v)))
    return math.degrees(math.acos(cos_val))


def is_hairpin_vertex(
    prev_pt: Sequence[float],
    cur_pt: Sequence[float],
    next_pt: Sequence[float],
    *,
    max_turn_deg: float = DEFAULT_HAIRPIN_TURN_DEG,
) -> bool:
    """Return True if `prev_pt -> cur_pt -> next_pt` is a sharp hairpin / U-turn spur.

    Deliberate U-turn / cul-de-sac mob-pocket tips (e.g. `176.9 deg` turn in WPL Sorrow Hill)
    have `next_pt` geometrically closer to `prev_pt` than `cur_pt` is, so unconditional
    closer-next skipping would short-circuit across the neck and skip the entire pocket!
    """
    return vertex_turn_angle_deg(prev_pt, cur_pt, next_pt) > float(max_turn_deg)


def has_passed_vertex_forward(
    cur_pos: Sequence[float],
    prev_pt: Sequence[float],
    cur_pt: Sequence[float],
    next_pt: Sequence[float] | None = None,
    *,
    hairpin_turn_deg: float = DEFAULT_HAIRPIN_TURN_DEG,
) -> bool:
    """Return True iff `cur_pos` has genuinely progressed past `cur_pt` (not still approaching it).

    Guards against short-circuiting a corner from its incoming leg:
      1. If `prev_pt -> cur_pt -> next_pt` is a hairpin (`turn_angle > hairpin_turn_deg`),
         ALWAYS returns False — deliberate U-turn spur tips must never be clipped.
      2. Returns True if `cur_pos` projects past `cur_pt` along incoming vector `cur_pt - prev_pt`
         (`dot(cur_pos - cur_pt, cur_pt - prev_pt) >= 0`), OR (on non-hairpin bends where
         `next_pt` is supplied) `cur_pos` is already strictly on the outgoing leg
         (`dot(cur_pos - cur_pt, next_pt - cur_pt) > 0` and closer to `cur_pt -> next_pt`
         than to `prev_pt -> cur_pt`).
    """
    if next_pt is not None and is_hairpin_vertex(prev_pt, cur_pt, next_pt, max_turn_deg=hairpin_turn_deg):
        return False
    ux = float(cur_pt[0]) - float(prev_pt[0])
    uy = float(cur_pt[1]) - float(prev_pt[1])
    wx = float(cur_pos[0]) - float(cur_pt[0])
    wy = float(cur_pos[1]) - float(cur_pt[1])
    if (wx * ux + wy * uy) >= 0.0:
        return True
    if next_pt is not None:
        vx = float(next_pt[0]) - float(cur_pt[0])
        vy = float(next_pt[1]) - float(cur_pt[1])
        if (wx * vx + wy * vy) > 0.0:
            d_in = _point_to_segment_dist_2d(cur_pos, prev_pt, cur_pt)
            d_out = _point_to_segment_dist_2d(cur_pos, cur_pt, next_pt)
            if d_out + 1e-9 < d_in:
                return True
    return False


def enforce_min_spacing_3d(
    points: Sequence[Sequence[float]],
    min_spacing_yd: float = DEFAULT_MIN_WAYPOINT_SPACING_YD,
) -> list:
    """Drop interior waypoints closer than `min_spacing_yd` (default 4.0 yd) to the previous kept point.

    Prevents raw Detour polygon micro-vertices (e.g. 0.06..1.99 yd) from being overshot at
    ~7 yd/s run speed and causing 180-degree turn-back oscillations.
    Always preserves the start and goal points.
    """
    pts = list(points)
    if len(pts) <= 2 or min_spacing_yd <= 0.0:
        return pts
    kept = [pts[0]]
    min_s = float(min_spacing_yd)
    for pt in pts[1:-1]:
        if math.hypot(float(pt[0]) - float(kept[-1][0]), float(pt[1]) - float(kept[-1][1])) >= min_s:
            kept.append(pt)
    if (
        len(kept) >= 2
        and math.hypot(float(pts[-1][0]) - float(kept[-1][0]), float(pts[-1][1]) - float(kept[-1][1])) < min_s
    ):
        kept.pop()
    kept.append(pts[-1])
    return kept


def compute_max_uphill_slope(
    waypoints_xyz: Sequence[Sequence[float]],
    *,
    max_slope_deg: float = DEFAULT_MAX_SLOPE_DEG,
    min_horiz_yd: float = 0.5,
    bidirectional: bool = True,
) -> tuple[float, list[tuple[int, float, Any, Any]]]:
    """Return `(max_slope_deg_observed, bad_edges)` over consecutive 3D edges.

    Each entry in `bad_edges` is `(edge_idx, slope_deg, p_start, p_end)`.
    When `bidirectional=True` (default), checks BOTH uphill (`dz > 0`) AND downhill
    (`dz < 0`) steep cliffs so routes never climb an unclimbable slope OR drop down
    a >44-50 deg cliff into an inescapable pit.
    """
    max_ang = 0.0
    bad = []
    for i, (p, q) in enumerate(zip(waypoints_xyz, waypoints_xyz[1:])):
        d2 = math.hypot(float(q[0]) - float(p[0]), float(q[1]) - float(p[1]))
        dz = float(q[2]) - float(p[2])
        eff_dz = abs(dz) if bidirectional else dz
        if eff_dz > 0.0 and (d2 >= min_horiz_yd or eff_dz >= min_horiz_yd):
            ang = math.degrees(math.atan2(eff_dz, d2))
            if ang > max_ang:
                max_ang = ang
            if ang > max_slope_deg:
                bad.append((i, round(ang, 1), p, q))
    return round(max_ang, 1), bad


def compute_route_timeout_s(
    world_pts: Iterable[Sequence[float]],
    run_speed_yd_s: float = 7.0,
    multiplier: float = 2.0,
    margin_s: float = 60.0,
    min_timeout_s: float = 120.0,
) -> float:
    """Compute overland route timeout: `max(min_timeout_s, (total_yd / run_speed) * multiplier + margin_s)`."""
    pts = list(world_pts or ())
    total_yd = 0.0
    for a, b in zip(pts, pts[1:]):
        total_yd += math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))
    return max(
        float(min_timeout_s),
        (total_yd / max(1.0, float(run_speed_yd_s))) * float(multiplier) + float(margin_s),
    )


def order_waypoints_by_edges(
    waypoints: Sequence[Any],
    edges: Sequence[Sequence[int]],
    *,
    allow_cycle: bool = True,
    start_node: int | None = None,
) -> tuple[list[Any], bool]:
    """Order `waypoints` strictly by directed `edges: [[u, v], ...]` without trusting array order.

    Supports:
      - Open simple directed paths (1 unique start node with `in_deg == 0`, 1 end node with `out_deg == 0`).
      - Closed simple directed cycles (all nodes have `in_deg == 1, out_deg == 1`), when `allow_cycle=True`.

    Returns `(ordered_waypoints, is_closed)`.
    Raises `ValueError` on missing edges, out-of-range/boolean indices, self-loops,
    duplicates, branching (`out_deg > 1`), merging (`in_deg > 1`), disconnected components,
    orphan vertices, lasso/partial cycles, or a full cycle when `allow_cycle=False`.
    """
    pts = list(waypoints or ())
    n = len(pts)
    if n == 0:
        raise ValueError('Atlas route missing non-empty waypoints list')
    if n == 1:
        if edges:
            raise ValueError('Single-waypoint atlas route cannot contain edges')
        return [pts[0]], False

    if not isinstance(edges, (list, tuple)) or not edges:
        raise ValueError(f'Atlas route with {n} waypoints is missing required edges')

    out_adj: dict[int, int] = {}
    in_deg = [0] * n
    seen_edges: set[tuple[int, int]] = set()
    for idx, edge in enumerate(edges):
        if not isinstance(edge, (list, tuple)) or len(edge) != 2:
            raise ValueError(f'Atlas edge #{idx} must be a 2-element [u, v] pair, got {edge!r}')
        u_raw, v_raw = edge[0], edge[1]
        if isinstance(u_raw, bool) or isinstance(v_raw, bool):
            raise ValueError(f'Atlas edge #{idx} contains boolean index: {edge!r}')
        try:
            u, v = int(u_raw), int(v_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'Atlas edge #{idx} contains non-integer index: {edge!r}') from exc
        if u < 0 or u >= n or v < 0 or v >= n:
            raise ValueError(f'Atlas edge #{idx} [{u}, {v}] out of range for {n} waypoints')
        if u == v:
            raise ValueError(f'Atlas edge #{idx} [{u}, {v}] is a self-loop cycle')
        if (u, v) in seen_edges:
            raise ValueError(f'Atlas edge #{idx} [{u}, {v}] is duplicated')
        seen_edges.add((u, v))
        if u in out_adj:
            raise ValueError(f'Atlas route edges branch at node {u} (out-degree > 1)')
        out_adj[u] = v
        in_deg[v] += 1
        if in_deg[v] > 1:
            raise ValueError(f'Atlas route edges merge/cycle at node {v} (in-degree > 1)')

    starts = [i for i in range(n) if in_deg[i] == 0]
    if len(starts) == 0:
        if not allow_cycle:
            raise ValueError('Atlas route edges contain a cycle (no start node with in-degree 0)')
        if start_node is not None:
            if not isinstance(start_node, int) or isinstance(start_node, bool) or not (0 <= start_node < n):
                raise ValueError(f'Invalid start_node {start_node!r} for {n} waypoints')
            cur_start = start_node
        else:
            cur_start = 0
        order: list[int] = []
        visited: set[int] = set()
        cur: int | None = cur_start
        while cur is not None and cur not in visited:
            visited.add(cur)
            order.append(cur)
            cur = out_adj.get(cur)
        if len(order) != n or cur != cur_start:
            raise ValueError(
                f'Atlas route cycle is disconnected or malformed: traversed {len(order)}/{n} waypoints'
            )
        return [pts[i] for i in order], True

    if len(starts) > 1:
        raise ValueError(
            f'Atlas route edges are disconnected or leave orphan waypoints (start nodes: {starts})'
        )

    order = []
    visited = set()
    cur = starts[0]
    while cur is not None:
        if cur in visited:
            raise ValueError(f'Atlas route edges contain a cycle revisiting node {cur}')
        visited.add(cur)
        order.append(cur)
        cur = out_adj.get(cur)

    if len(order) != n:
        raise ValueError(
            f'Atlas route edges are disconnected or cyclic: traversed {len(order)}/{n} waypoints'
        )
    return [pts[i] for i in order], False


def compute_completed_laps(
    advances: int,
    loop_len: int,
    *,
    single_point_done: bool = False,
) -> int:
    """Compute cumulative completed laps from total forward edge `advances`.

    Matches cyclic patrol convention: reaching the start corner (advance #1) begins Lap 1;
    completing `loop_len` forward edges (`advances == loop_len + 1`) finishes Lap 1, and
    multi-hop skips across the wrap boundary (`advances` jumping from `loop_len` to
    `loop_len + 2`) never miss or double-count a lap.
    """
    n = int(loop_len)
    adv = int(advances)
    if n <= 0:
        return 0
    if n == 1:
        if single_point_done and adv >= 1:
            return max(1, adv)
        return max(0, adv - 1)
    if adv <= 1:
        return 0
    return (adv - 1) // n


def is_lap_reset_ready(completed_edges: set[Any] | Sequence[Any], total_loop_edges: int) -> bool:
    """Doc 352 §2.3 anti-ping-pong lap reset gate for edge-set trackers."""
    n = int(total_loop_edges)
    if n <= 0:
        return False
    done_cnt = len(completed_edges)
    if n > 3:
        return done_cnt >= max(1, n - 2)
    return done_cnt > 0


def advance_patrol_cursor_forward(
    cur_pos: Sequence[float],
    corners: Sequence[Sequence[float]],
    corner_idx: int,
    *,
    dist_fn: Callable[[Sequence[float], Sequence[float]], float] = dist_2d,
    arrival_radius: float = 0.0,
    margin: float = 0.0,
    leg_allowed_fn: Callable[[Sequence[float], Sequence[float]], bool] | None = None,
    point_blocked_fn: Callable[[Sequence[float]], bool] | None = None,
    max_skip_hops: int | None = None,
    hairpin_turn_deg: float = DEFAULT_HAIRPIN_TURN_DEG,
) -> ForwardAdvanceResult:
    """Advance cyclic patrol cursor `corner_idx` forward with 3D-safe, hairpin-safe multi-hop skip.

    Combines doc 352 §2.2 (`while` multi-hop closer-next skip) with client 3D + hairpin safety:
      1. Strict commit-on-arrival: if `cur_pos` is within `arrival_radius` of `corners[idx]`,
         commits arrival and steps `idx = (idx + 1) % n`.
      2. Hairpin + Passed-Vertex Guard: NEVER skips across a sharp U-turn / cul-de-sac tip
         (`turn_angle > hairpin_turn_deg`, default `100 deg`), and only skips `corners[idx]`
         when `cur_pos` has genuinely progressed past `corners[idx]` (`has_passed_vertex_forward`),
         preventing premature turn-backs on V-shaped mob pockets.
      3. 3D-Safe Multi-Hop Skip: while `corners[nxt]` is strictly closer
         (`dist(cur_pos, nxt) + margin < dist(cur_pos, idx)`) AND safe
         (`not point_blocked_fn(nxt)` and `leg_allowed_fn(cur_pos, nxt)`), skips `idx` and
         advances forward.
      4. Anti-wrap / Anti-ping-pong bound: skips at most `min(max_skip_hops, n - 2)` edges
         so a single jump can NEVER wrap backward to `(corner_idx - 1) % n` or falsely
         complete a full lap.
    """
    n = len(corners)
    if n == 0:
        return ForwardAdvanceResult(0, 0, 0, ())
    idx = int(corner_idx) % n
    arrived = 0
    skipped_list: list[int] = []

    if arrival_radius > 0.0 and dist_fn(cur_pos, corners[idx]) <= arrival_radius:
        idx = (idx + 1) % n
        arrived += 1

    if n <= 2:
        return ForwardAdvanceResult(idx, arrived, 0, ())

    hard_cap = max(0, n - 2)
    hop_limit = hard_cap if max_skip_hops is None else max(0, min(int(max_skip_hops), hard_cap))

    while len(skipped_list) < hop_limit:
        prv = (idx - 1) % n
        nxt = (idx + 1) % n
        if not has_passed_vertex_forward(
            cur_pos,
            corners[prv],
            corners[idx],
            corners[nxt],
            hairpin_turn_deg=hairpin_turn_deg,
        ):
            break
        d_cur = dist_fn(cur_pos, corners[idx])
        d_nxt = dist_fn(cur_pos, corners[nxt])
        if d_nxt + margin >= d_cur:
            break
        if point_blocked_fn is not None and point_blocked_fn(corners[nxt]):
            break
        if leg_allowed_fn is not None and not leg_allowed_fn(cur_pos, corners[nxt]):
            break
        skipped_list.append(idx)
        idx = nxt

    # If the closer forward corner we skipped to is itself already within `arrival_radius`
    # (and we still have budget inside `n - 2`), commit arrival on it too.
    if (
        skipped_list
        and arrival_radius > 0.0
        and (arrived + len(skipped_list)) < hard_cap
        and dist_fn(cur_pos, corners[idx]) <= arrival_radius
    ):
        idx = (idx + 1) % n
        arrived += 1

    return ForwardAdvanceResult(
        new_idx=idx,
        arrived_count=arrived,
        skipped_count=len(skipped_list),
        skipped_indices=tuple(skipped_list),
    )


def select_forward_reanchor_idx(
    cur_pos: Sequence[float],
    route: Sequence[Sequence[float]],
    current_idx: int | None,
    *,
    dist_fn: Callable[[Sequence[float], Sequence[float]], float] = dist_2d,
    leg_allowed_fn: Callable[[Sequence[float], Sequence[float]], bool] | None = None,
    max_forward_steps: int | None = None,
) -> int:
    """Select the nearest forward waypoint on a cyclic `route`, forbidding `(k -> k-1)` backtrack.

    Used on `retreat_reattach_required` (fallback when `last_corner_idx` is absent) and
    `outside_patrol_bounds` recovery:
      - Searches strictly in the forward window `[current_idx, ..., (current_idx + W) % N]`,
        where `W <= N - 2` (so `(current_idx - 1) % N` is NEVER chosen when `N >= 4`).
      - When `leg_allowed_fn` is provided, prefers the closest forward waypoint with a
        3D-safe direct leg; otherwise picks the closest forward waypoint for 3D Detour rejoin.
      - Falls back to global nearest only when `current_idx is None` or `len(route) <= 2`.
    """
    n = len(route)
    if n == 0:
        return 0
    if current_idx is None or n <= 2:
        return min(range(n), key=lambda i: dist_fn(cur_pos, route[i]))

    base = int(current_idx) % n
    max_allowed = max(1, n - 2) if n >= 4 else (n - 1)
    default_window = max(1, min(max_allowed, (n + 1) // 2))
    window = default_window if max_forward_steps is None else max(0, min(int(max_forward_steps), max_allowed))
    candidates = [(base + step) % n for step in range(0, window + 1)]

    if leg_allowed_fn is not None:
        safe_candidates = [i for i in candidates if leg_allowed_fn(cur_pos, route[i])]
        if safe_candidates:
            return min(safe_candidates, key=lambda i: dist_fn(cur_pos, route[i]))

    return min(candidates, key=lambda i: dist_fn(cur_pos, route[i]))


def directed_forward_edge_chain(
    here: Sequence[float],
    edges: Sequence[dict[str, Any]],
    attempted: set[Any],
    last_edge_id: Any,
    *,
    tol: float = DEFAULT_EDGE_ADJACENCY_TOL_YD,
    margin: float = DEFAULT_SKIP_MARGIN_YD,
    leg_allowed_fn: Callable[[Sequence[float], Sequence[float]], bool] | None = None,
    hairpin_turn_deg: float = DEFAULT_HAIRPIN_TURN_DEG,
) -> list[tuple[Any, Any]]:
    """Doc 352 §3 directed edge-graph forward chain with 3D-safe + hairpin-safe multi-hop skip.

    Directly compatible with pure-network's edge-dict format `{'id': ..., 'path': [u, ..., v]}`,
    extended with:
      - `leg_allowed_fn(here, next_end)` so multi-hop skipping never cuts through cliffs/walls/hazards;
      - `has_passed_vertex_forward(here, e0.start, e0.end, e1.end)` so sharp U-turn / hairpin
        cul-de-sac spurs (`turn_angle > hairpin_turn_deg`) are NEVER short-circuited before visiting
        their tip!
    """
    by_id = {str(e['id']): e for e in edges if e.get('path')}
    cur = by_id.get(str(last_edge_id))
    if cur is None:
        return []
    attempted_str = {str(x) for x in attempted}
    chain: list[tuple[Any, Any, Any]] = []
    seen_ids = {str(last_edge_id)}
    seen_pts: set[tuple[float, ...]] = set()
    cur_end = cur['path'][-1]
    if str(last_edge_id) not in attempted_str and dist_2d(here, cur_end) > 2.0:
        chain.append((cur['id'], cur['path'][0], cur_end))
        seen_pts.add(tuple(float(v) for v in cur_end))
    for _ in range(len(edges)):
        nxt = min(
            (
                e for e in edges
                if str(e['id']) not in seen_ids
                and e.get('path')
                and dist_2d(cur_end, e['path'][0]) <= tol
            ),
            key=lambda e: dist_2d(cur_end, e['path'][0]),
            default=None,
        )
        if nxt is None:
            break
        seen_ids.add(str(nxt['id']))
        cur_end = nxt['path'][-1]
        pt_key = tuple(float(v) for v in cur_end)
        if str(nxt['id']) not in attempted_str and pt_key not in seen_pts:
            chain.append((nxt['id'], nxt['path'][0], cur_end))
            seen_pts.add(pt_key)
    while (
        len(chain) >= 2
        and has_passed_vertex_forward(
            here,
            chain[0][1],
            chain[0][2],
            chain[1][2],
            hairpin_turn_deg=hairpin_turn_deg,
        )
        and dist_2d(here, chain[1][2]) + margin < dist_2d(here, chain[0][2])
        and (leg_allowed_fn is None or leg_allowed_fn(here, chain[1][2]))
    ):
        chain = chain[1:]
    return [(eid, end_pt) for eid, _start_pt, end_pt in chain]


def record_edge_connector_outcome(
    node: Sequence[float],
    arrived: Any,
    actual: Sequence[float],
    edges: Sequence[dict[str, Any]],
    attempted: set[Any],
    completed_edges: set[Any],
    fwd_chain: Sequence[tuple[Any, Any]],
    *,
    is_partial_chunk: bool = False,
    reach_tol: float = DEFAULT_REACH_TOL_YD,
    end_tol: float = 0.5,
) -> list[Any] | None:
    """Doc 352 §3 strict commit-on-arrival helper for edge-set patrol connectors.

    Returns list of matched completed edge IDs (caller updates `last_edge_id = matched[-1]`),
    or `None` if arrival was not genuinely achieved (partial chunk / mid-leg combat interrupt).
    """
    actually_reached = (arrived is True and not is_partial_chunk) or (dist_2d(actual, node) <= reach_tol)
    if not actually_reached:
        return None
    matched_ids = [
        e['id']
        for e in edges
        if e.get('id') is not None and e.get('path') and dist_2d(e['path'][-1], node) <= end_tol
    ]
    matched_set = set(matched_ids)
    for fid, _ in fwd_chain:
        if fid in matched_set:
            break
        if fid is not None:
            attempted.add(fid)
    for mid in matched_ids:
        attempted.add(mid)
        completed_edges.add(mid)
    return matched_ids
