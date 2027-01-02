"""Runtime 3D Detour NavMesh path planner & slope-aware unstuck engine for WoW 3.3.5a.

Uses AzerothCore's offline `.mmap` 3D navigation mesh via `agent_wow_nav.exe` (purely
offline geometric queries — zero runtime memory reading) to replace blind 2D wall-feeling
with real 3D pathfinding and slope-filtered re-planning:

  1. Slope Validation (`compute_max_uphill_slope`):
     AzerothCore `.mmap` marks 52-59 deg cliffs as walkable polygons, but the WoW 3.3.5a
     client slips on uphill slopes above ~50 deg. Every planned 3D Detour path is checked
     edge-by-edge against `max_slope_deg` (default 44.0 deg).
  2. Automatic Lateral Slope Bypass (`plan_path_world`):
     When the direct Detour path crosses an unclimbable slope (`> max_slope_deg`),
     automatically searches perpendicular bypass corridors around the steep ridge and
     picks the shortest 3D Detour path with `max_slope <= max_slope_deg`.
  3. Live Stall Re-planning (`replan_unstuck_norm`):
     Called directly by `walk_to_waypoint` on obstacle stall to compute a real 3D Detour
     bypass from the live `(pos_x, pos_y)` around walls, trees, stairs, or cliffs, and
     caches verified bypasses to `.cache/nav3d_learned_bypasses.json`.
"""
import heapq
import json
import math
import subprocess
import time
from pathlib import Path

from .constants import (
    ZONE_WORLD_MAP_BOUNDS,
    world_to_zone_norm,
    zone_map_id,
    zone_norm_to_world,
)
from .patrol_graph import (
    DEFAULT_MAX_SLOPE_DEG,
    DEFAULT_MIN_WAYPOINT_SPACING_YD,
    compute_max_uphill_slope,
    enforce_min_spacing_3d,
)

DEFAULT_NAV_EXE = Path(
    r'C:\APP\opencode\project\wow pure network\.cache\agent-wow-nav-build\Release\agent_wow_nav.exe'
)
DEFAULT_MMAPS_DIR = Path(
    r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\mmaps'
)
DEFAULT_BYPASS_CACHE = Path(__file__).resolve().parents[2] / '.cache' / 'nav3d_learned_bypasses.json'
DEFAULT_BYPASS_SEED = Path(__file__).resolve().parent / 'routes' / 'nav3d_learned_bypasses_seed.json'
DEFAULT_EXCLUSIONS_PATH = Path(__file__).resolve().parent / 'routes' / 'nav3d_exclusions.json'


def _point_line_dist_2d(pt, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    seg_len2 = dx * dx + dy * dy
    if seg_len2 <= 1e-9:
        return math.hypot(pt[0] - a[0], pt[1] - a[1])
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / seg_len2))
    return math.hypot(pt[0] - (a[0] + t * dx), pt[1] - (a[1] + t * dy))


def rdp_simplify_3d(points, epsilon_yd=2.0):
    """Ramer-Douglas-Peucker simplification in world XY yards while preserving Z."""
    if len(points) <= 2:
        return list(points)
    max_d = -1.0
    max_idx = 0
    for i in range(1, len(points) - 1):
        d = _point_line_dist_2d(points[i], points[0], points[-1])
        if d > max_d:
            max_d = d
            max_idx = i
    if max_d > epsilon_yd:
        left = rdp_simplify_3d(points[:max_idx + 1], epsilon_yd)
        right = rdp_simplify_3d(points[max_idx:], epsilon_yd)
        return left[:-1] + right
    return [points[0], points[-1]]


def path_exclusion_hits(waypoints_xyz, map_id, exclusions):
    """Return list of `(edge_idx, excl_id, pt)` where any interior segment enters a forbidden zone."""
    if not exclusions or not waypoints_xyz:
        return []
    # Fast 2D bounding-box pre-filter so large zone-wide .vmap exclusion tables stay < 0.3ms
    min_x = min(p[0] for p in waypoints_xyz)
    max_x = max(p[0] for p in waypoints_xyz)
    min_y = min(p[1] for p in waypoints_xyz)
    max_y = max(p[1] for p in waypoints_xyz)
    active = []
    for e in exclusions:
        if int(e.get('map_id', -1)) != int(map_id):
            continue
        r = float(e.get('radius_yd', 0.0))
        ex, ey = float(e['wx']), float(e['wy'])
        if ex + r < min_x or ex - r > max_x or ey + r < min_y or ey - r > max_y:
            continue
        active.append((ex, ey, r, e.get('id', 'exclusion')))
    if not active:
        return []
    hits = []
    for i, (p, q) in enumerate(zip(waypoints_xyz, waypoints_xyz[1:])):
        dx, dy = q[0] - p[0], q[1] - p[1]
        length2 = dx * dx + dy * dy
        for ex, ey, r, eid in active:
            dot = (ex - p[0]) * dx + (ey - p[1]) * dy
            if (i == 0 and length2 and dot <= 0
                    and math.hypot(p[0] - ex, p[1] - ey) <= r
                    and math.hypot(q[0] - ex, q[1] - ey) > r):
                continue  # first edge exits monotonically, without crossing deeper
            t = max(0.0, min(1.0, dot / length2)) if length2 else 0.0
            sx, sy = p[0] + dx * t, p[1] + dy * t
            if math.hypot(sx - ex, sy - ey) <= r:
                hits.append((i, eid, (round(sx, 1), round(sy, 1))))
    return hits


def _normalize_boxes_world(forbidden_boxes_world):
    """Normalize world XY exclusion boxes to `((x0, x1, y0, y1), ...)` with `x0 <= x1, y0 <= y1`."""
    if not forbidden_boxes_world:
        return ()
    out = []
    for raw in forbidden_boxes_world:
        if raw is None or len(raw) != 4:
            continue
        x0, x1, y0, y1 = map(float, raw)
        if not all(map(math.isfinite, (x0, x1, y0, y1))):
            continue
        out.append((min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)))
    return tuple(out)


def _point_in_boxes_world(wx, wy, boxes_world, *, margin_yd=0.0):
    if not boxes_world:
        return False
    m = float(margin_yd)
    for x0, x1, y0, y1 in boxes_world:
        if (x0 - m) <= wx <= (x1 + m) and (y0 - m) <= wy <= (y1 + m):
            return True
    return False


def _segment_hits_boxes_world(a, b, boxes_world):
    """Return True if 2D world segment `a -> b` intersects any `(x0, x1, y0, y1)` box."""
    if not boxes_world:
        return False
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    for x0, x1, y0, y1 in boxes_world:
        low, high = 0.0, 1.0
        for start, end, lo, hi in ((ax, bx, x0, x1), (ay, by, y0, y1)):
            delta = end - start
            if not delta:
                if not lo <= start <= hi:
                    break
                continue
            t0, t1 = sorted(((lo - start) / delta, (hi - start) / delta))
            low, high = max(low, t0), min(high, t1)
            if low > high:
                break
        else:
            return True
    return False


def path_forbidden_box_hits(waypoints_xyz, forbidden_boxes_world):
    """Return list of `(edge_idx, box_idx)` where any polyline segment intersects a forbidden world box."""
    boxes_world = _normalize_boxes_world(forbidden_boxes_world)
    if not boxes_world or not waypoints_xyz:
        return []
    hits = []
    if len(waypoints_xyz) == 1:
        p = waypoints_xyz[0]
        for b_idx, box in enumerate(boxes_world):
            if _point_in_boxes_world(float(p[0]), float(p[1]), (box,)):
                hits.append((0, b_idx))
        return hits
    for i, (p, q) in enumerate(zip(waypoints_xyz, waypoints_xyz[1:])):
        for b_idx, box in enumerate(boxes_world):
            if _segment_hits_boxes_world(p, q, (box,)):
                hits.append((i, b_idx))
    return hits


def path_length_2d(waypoints_xyz):
    return sum(
        math.hypot(q[0] - p[0], q[1] - p[1])
        for p, q in zip(waypoints_xyz, waypoints_xyz[1:])
    )


def validate_execution_path(points, map_id, exclusions, slope_limit):
    if len(points) < 2 or any(len(p) != 3 or not all(map(math.isfinite, p)) for p in points):
        return dict(ok=False, slope_ok=False, max_slope_deg=999.0,
                    bad_edge_count=0, exclusion_hits=0, length_yd=0.0)
    slope, bad = compute_max_uphill_slope(points, max_slope_deg=slope_limit,
                                         min_horiz_yd=0.0, bidirectional=True)
    hits = path_exclusion_hits(points, map_id, exclusions)
    safe = not bad and not hits
    return dict(ok=safe, slope_ok=safe, max_slope_deg=slope, bad_edge_count=len(bad),
                exclusion_hits=len(hits), length_yd=round(path_length_2d(points), 1))


def _execution_path(raw, *, map_id, exclusions, slope_limit, epsilon_yd, min_spacing_yd=DEFAULT_MIN_WAYPOINT_SPACING_YD, bypass_used=None):
    points = list(raw)
    check = validate_execution_path(points, map_id, exclusions, slope_limit)
    if check['ok']:
        simplified = rdp_simplify_3d(points, epsilon_yd=epsilon_yd)
        simplified = enforce_min_spacing_3d(simplified, min_spacing_yd=min_spacing_yd)
        simplified_check = validate_execution_path(simplified, map_id, exclusions, slope_limit)
        if simplified_check['ok']:
            points, check = simplified, simplified_check
    return dict(check, waypoints_world=points if check['ok'] else [], bypass_used=bypass_used)


class Detour3DNavigator:
    """Offline-mmap 3D Detour path planner and live stall re-planner."""

    def __init__(
        self,
        *,
        nav_exe=DEFAULT_NAV_EXE,
        mmaps_dir=DEFAULT_MMAPS_DIR,
        max_slope_deg=DEFAULT_MAX_SLOPE_DEG,
        bypass_cache_path=DEFAULT_BYPASS_CACHE,
        seed_bypass_path=DEFAULT_BYPASS_SEED,
        exclusions_path=DEFAULT_EXCLUSIONS_PATH,
        exclusions=None,
        query_fn=None,
    ):
        self.nav_exe = Path(nav_exe)
        self.mmaps_dir = Path(mmaps_dir)
        self.max_slope_deg = float(max_slope_deg)
        self.bypass_cache_path = Path(bypass_cache_path) if bypass_cache_path else None
        self.seed_bypass_path = Path(seed_bypass_path) if seed_bypass_path else None
        self.exclusions_path = Path(exclusions_path) if exclusions_path else None
        self._query_fn = query_fn
        self._z_cache = {}
        self._z_thorough_miss = set()
        self._learned = self._load_cache()
        self.exclusions = list(exclusions) if exclusions is not None else self._load_exclusions()

    def _load_exclusions(self):
        if self.exclusions_path and self.exclusions_path.is_file():
            try:
                data = json.loads(self.exclusions_path.read_text(encoding='utf-8'))
                if isinstance(data, dict) and isinstance(data.get('exclusions'), list):
                    return list(data['exclusions'])
            except Exception:
                pass
        return []

    def available(self):
        if self._query_fn is not None:
            return True
        return self.nav_exe.is_file() and self.mmaps_dir.is_dir()

    def _load_cache(self):
        merged = {}
        for path in (self.seed_bypass_path, self.bypass_cache_path):
            if path and path.is_file():
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    if isinstance(data, dict):
                        merged.update(data)
                except Exception:
                    pass
        return merged

    def _save_cache(self):
        if not self.bypass_cache_path:
            return
        try:
            self.bypass_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.bypass_cache_path.write_text(
                json.dumps(self._learned, ensure_ascii=False, indent=2),
                encoding='utf-8',
            )
        except Exception:
            pass

    def query_raw(self, p1, p2, *, map_id=0, timeout=4.0):
        """Query raw 3D Detour polyline between `p1=(x,y,z)` and `p2=(x,y,z)`. Returns list[(x,y,z)] or None."""
        if self._query_fn is not None:
            return self._query_fn(p1, p2, map_id)
        if not self.available():
            return None
        cmd = [
            str(self.nav_exe), str(self.mmaps_dir), str(int(map_id)),
            f'{p1[0]:.2f}', f'{p1[1]:.2f}', f'{p1[2]:.2f}',
            f'{p2[0]:.2f}', f'{p2[1]:.2f}', f'{p2[2]:.2f}',
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except Exception:
            return None
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            data = json.loads(res.stdout.strip())
        except Exception:
            return None
        if data.get('status') != 'PASS' or not data.get('waypoints'):
            return None
        return [tuple(round(float(v), 2) for v in wp) for wp in data['waypoints']]

    DEFAULT_Z_HINTS = (
        35.0, 20.0, 10.0, 45.0, 65.0, 120.0, 250.0, 450.0,
        550.0, 600.0, 625.0, 650.0, 675.0, 700.0, 725.0, 750.0, 800.0,
    )
    THOROUGH_Z_HINTS = (35.0, 20.0, 10.0, 45.0, 65.0, 80.0, 5.0, 60.0, 0.0, 100.0)

    def estimate_ground_z(self, wx, wy, *, map_id=0, z_hints=DEFAULT_Z_HINTS, thorough=False):
        """Snap `(wx, wy)` to its real `.mmap` terrain Z (cached on 5-yd grid).

        Fast (`thorough=False`) misses are never cached as `None` so subsequent
        `thorough=True` (or better-hinted) queries are never poisoned.
        """
        key = (int(map_id), int(round(wx / 5.0)), int(round(wy / 5.0)))
        cached = self._z_cache.get(key)
        if cached is not None:
            return cached
        raw_hints = tuple(z_hints) + self.THOROUGH_Z_HINTS if thorough else tuple(z_hints)
        hints = tuple(dict.fromkeys(float(h) for h in raw_hints))
        if thorough and key in self._z_thorough_miss and all(h in self.THOROUGH_Z_HINTS for h in hints):
            return None
        offsets = ((4.0, 4.0), (-4.0, 4.0), (4.0, -4.0), (-4.0, -4.0)) if thorough else ((4.0, 4.0),)
        for dx, dy in offsets:
            for zh in hints:
                wps = self.query_raw((wx, wy, zh), (wx + dx, wy + dy, zh), map_id=map_id)
                if wps:
                    z_val = float(wps[0][2])
                    self._z_cache[key] = z_val
                    self._z_thorough_miss.discard(key)
                    return z_val
        if thorough:
            self._z_thorough_miss.add(key)
        return None

    def _probe_alt_ground_z(self, wx, wy, *, map_id=0, ref_z=None, avoid_z=None):
        """Probe an alternate ground layer at `(wx, wy)` when `estimate_ground_z` snapped to a
        disconnected upper layer (e.g. a giant tree canopy polygon in `.mmap`).

        Bypasses `_z_cache` for reading and returns the first walkable Z at least 2.5 yd away
        from `avoid_z` (preferring layers closer to `ref_z`, or lower than `avoid_z`), or None.
        """
        if self._query_fn is None and not self.available():
            return None
        avoid_f = float(avoid_z) if (avoid_z is not None and math.isfinite(float(avoid_z))) else None
        ref_f = float(ref_z) if (ref_z is not None and math.isfinite(float(ref_z))) else None
        raw_hints = []
        if ref_f is not None:
            raw_hints.extend((ref_f, ref_f - 10.0))
        raw_hints.extend((10.0, 20.0, 0.0))
        hints = []
        for h in raw_hints:
            hf = float(h)
            if avoid_f is not None and abs(hf - avoid_f) < 4.0:
                continue
            if any(abs(hf - prev) < 3.0 for prev in hints):
                continue
            hints.append(hf)
        if not hints:
            return None
        best_z = None
        for dx, dy in ((4.0, 4.0), (-4.0, -4.0)):
            for zh in hints:
                wps = self.query_raw((wx, wy, zh), (wx + dx, wy + dy, zh), map_id=map_id)
                if not wps:
                    continue
                z_val = float(wps[0][2])
                if avoid_f is not None and abs(z_val - avoid_f) < 2.5:
                    continue
                if ref_f is not None:
                    if avoid_f is None or abs(z_val - ref_f) < abs(avoid_f - ref_f):
                        return z_val
                elif avoid_f is None or z_val < avoid_f:
                    return z_val
                if best_z is None:
                    best_z = z_val
        return best_z

    def _detour_around_exclusions(self, raw_path, *, map_id, slope_limit, exclusions=None, deadline=None):
        """Locally push segments that clip .vmap trees/obstacles or dynamic hazard circles.

        Iteratively takes the first exclusion hit on `raw_path`, tries single-point tangent
        anchors (and 2-point shoulder arcs for large circles such as 35-45 yd mob hazards)
        outside that circle on both sides, picks the shortest/cleanest .mmap stitch, and
        repeats up to 20 times so a transit smoothly weaves around multiple obstacles.
        """
        eff_exclusions = self.exclusions if exclusions is None else list(exclusions)
        if not raw_path or len(raw_path) < 2 or not eff_exclusions:
            return None
        excl_by_id = {
            e.get('id', f'exclusion_{idx}'): e
            for idx, e in enumerate(eff_exclusions)
            if int(e.get('map_id', -1)) == int(map_id)
        }
        cur = list(raw_path)
        for _step in range(20):
            if deadline is not None and time.monotonic() >= deadline:
                return cur
            ehits = path_exclusion_hits(cur, map_id, eff_exclusions)
            if not ehits:
                return cur
            edge_idx, eid, hit_pt = ehits[0]
            e = excl_by_id.get(eid)
            if e is None:
                return cur
            ex, ey, er = float(e['wx']), float(e['wy']), float(e.get('radius_yd', 8.0))
            p = cur[edge_idx]
            q = cur[edge_idx + 1]
            dx, dy = q[0] - p[0], q[1] - p[1]
            dlen = math.hypot(dx, dy)
            if dlen < 1e-3:
                return cur
            ux, uy = dx / dlen, dy / dlen
            px, py = -uy, ux
            # Re-anchor vertices before/after the colliding edge cleanly outside the circle
            i_prev = edge_idx
            while i_prev > 0 and math.hypot(cur[i_prev][0] - ex, cur[i_prev][1] - ey) < er + 10.0:
                i_prev -= 1
            i_next = edge_idx + 1
            while i_next < len(cur) - 1 and math.hypot(cur[i_next][0] - ex, cur[i_next][1] - ey) < er + 10.0:
                i_next += 1
            a = cur[i_prev]
            b = cur[i_next]

            def _point_clear(pt_x, pt_y):
                return not any(
                    math.hypot(pt_x - float(o['wx']), pt_y - float(o['wy'])) <= float(o.get('radius_yd', 0.0)) + 1.0
                    for o in excl_by_id.values()
                )

            def _try_stitch(anchor_xy_list):
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                pts_3d = []
                for ax, ay in anchor_xy_list:
                    if not _point_clear(ax, ay):
                        return None
                    az = self.estimate_ground_z(
                        ax, ay, map_id=map_id, z_hints=(a[2],) + self.DEFAULT_Z_HINTS
                    )
                    if az is None:
                        return None
                    pts_3d.append((ax, ay, az))
                sub = None
                prev_pt = a
                for mid_pt in pts_3d:
                    seg = self.query_raw(prev_pt, mid_pt, map_id=map_id)
                    if not seg:
                        return None
                    sub = seg if sub is None else (sub + seg[1:])
                    prev_pt = seg[-1]
                tail = self.query_raw(prev_pt, b, map_id=map_id)
                if not tail or sub is None:
                    return None
                sub = sub + tail[1:]
                ms_sub, _ = compute_max_uphill_slope(sub, max_slope_deg=slope_limit)
                eh_sub = path_exclusion_hits(sub, map_id, eff_exclusions)
                score = (len(eh_sub), 0 if ms_sub <= slope_limit else 1, ms_sub, path_length_2d(sub))
                return (score, sub)

            best_stitch = None
            for extra in (4.0, 8.5, 14.0):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                clear_r = er + extra
                for sign in (1.0, -1.0):
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    mx = ex + px * clear_r * sign
                    my = ey + py * clear_r * sign
                    cand = _try_stitch([(mx, my)])
                    if cand is not None and (best_stitch is None or cand[0] < best_stitch[0]):
                        best_stitch = cand
                    # For large exclusion circles (e.g. 35-45 yd mob aggro zones), a single midpoint
                    # chord often clips the circle; try a tight 2-point shoulder arc around the rim.
                    if er >= 15.0 and (best_stitch is None or best_stitch[0][0] > 0 or best_stitch[0][1] > 0):
                        shoulder = er * 0.65
                        m1 = (ex - ux * shoulder + px * clear_r * sign, ey - uy * shoulder + py * clear_r * sign)
                        m2 = (ex + ux * shoulder + px * clear_r * sign, ey + uy * shoulder + py * clear_r * sign)
                        cand2 = _try_stitch([m1, m2])
                        if cand2 is not None and (best_stitch is None or cand2[0] < best_stitch[0]):
                            best_stitch = cand2
                if best_stitch is not None and best_stitch[0][0] == 0 and best_stitch[0][1] == 0:
                    break
            if best_stitch is None:
                break
            new_cur = cur[:i_prev] + best_stitch[1] + cur[i_next + 1:]
            if len(path_exclusion_hits(new_cur, map_id, eff_exclusions)) >= len(ehits):
                break
            cur = new_cur
        return cur

    def plan_path_world(
        self,
        start_xyz,
        goal_xyz,
        *,
        map_id=0,
        max_slope_deg=None,
        epsilon_yd=2.0,
        allow_lateral_bypass=True,
        lateral_offsets=(90.0, 180.0, 300.0),
        extra_exclusions=None,
        exclusions_override=None,
        query_timeout=None,
        time_budget_s=None,
        _depth=0,
        _max_depth=1,
    ):
        """Plan a slope-validated 3D Detour path from `start_xyz` to `goal_xyz`.

        `extra_exclusions` optionally appends temporary dynamic exclusion circles
        (e.g. active blocking-mob hazard zones) without mutating `self.exclusions`.
        `exclusions_override` optionally replaces `self.exclusions` for this single
        call (e.g. stepping outward from an exclusion circle `start_xyz` already sits in).
        `time_budget_s` enforces a hard wall-clock budget across all subprocess calls
        (default: 4.0s for short `<120 yd` rejoins, 12.0s for long overland routes) so
        a difficult 3D replan can never freeze the main loop for 30+ seconds.

        Returns dict with keys: `ok`, `waypoints_world`, `max_slope_deg`, `length_yd`,
        `bypass_used`, `slope_ok`, `bad_edge_count`.
        """
        slope_limit = self.max_slope_deg if max_slope_deg is None else float(max_slope_deg)
        base_exclusions = self.exclusions if exclusions_override is None else list(exclusions_override)
        eff_exclusions = (
            list(base_exclusions) + list(extra_exclusions)
            if extra_exclusions
            else base_exclusions
        )
        dx = goal_xyz[0] - start_xyz[0]
        dy = goal_xyz[1] - start_xyz[1]
        dist_sg = math.hypot(dx, dy)
        eff_budget_s = (
            float(time_budget_s)
            if time_budget_s is not None
            else (4.0 if dist_sg < 120.0 else 12.0)
        )
        plan_deadline = time.monotonic() + max(0.5, eff_budget_s)
        eff_lateral_offsets = lateral_offsets
        if lateral_offsets == (90.0, 180.0, 300.0):
            if dist_sg < 80.0:
                eff_lateral_offsets = (15.0, 30.0, 55.0)
            elif extra_exclusions:
                eff_lateral_offsets = (55.0, 90.0, 140.0, 220.0)
        def finalize(raw, bypass_used=None):
            return _execution_path(raw, map_id=map_id, exclusions=eff_exclusions,
                                   slope_limit=slope_limit, epsilon_yd=epsilon_yd,
                                   bypass_used=bypass_used)

        q_kwargs = dict(map_id=map_id)
        if query_timeout is not None:
            q_kwargs['timeout'] = float(query_timeout)
        direct = self.query_raw(start_xyz, goal_xyz, **q_kwargs)
        best = None
        if direct:
            ms, bad = compute_max_uphill_slope(direct, max_slope_deg=slope_limit)
            ehits = path_exclusion_hits(direct, map_id, eff_exclusions)
            best = dict(
                ok=True,
                raw=direct,
                max_slope_deg=ms,
                bad_edge_count=len(bad),
                exclusion_hits=len(ehits),
                length_yd=round(path_length_2d(direct), 1),
                bypass_used=None,
                slope_ok=(ms <= slope_limit and len(ehits) == 0),
            )
            if best['slope_ok'] or not allow_lateral_bypass:
                result = finalize(direct)
                if result['ok'] or not allow_lateral_bypass:
                    return result

            # If direct path is low-slope and only clips .vmap trees/obstacles or dynamic hazards, weave smoothly around them first
            if best['exclusion_hits'] > 0 and best['max_slope_deg'] <= slope_limit and time.monotonic() < plan_deadline:
                woven = self._detour_around_exclusions(
                    direct, map_id=map_id, slope_limit=slope_limit, exclusions=eff_exclusions, deadline=plan_deadline
                )
                if woven:
                    ms_w, bad_w = compute_max_uphill_slope(woven, max_slope_deg=slope_limit)
                    eh_w = path_exclusion_hits(woven, map_id, eff_exclusions)
                    cand_w = dict(
                        ok=True,
                        raw=woven,
                        max_slope_deg=ms_w,
                        bad_edge_count=len(bad_w),
                        exclusion_hits=len(eh_w),
                        length_yd=round(path_length_2d(woven), 1),
                        bypass_used='tree_weave',
                        slope_ok=(ms_w <= slope_limit and len(eh_w) == 0),
                    )
                    if cand_w['slope_ok']:
                        result = finalize(woven, 'tree_weave')
                        if result['ok']:
                            return result
                    if (cand_w['exclusion_hits'], cand_w['max_slope_deg'], cand_w['length_yd']) < (best['exclusion_hits'], best['max_slope_deg'], best['length_yd']):
                        best = cand_w

        # Direct path either failed, crossed a steep cliff (> slope_limit up OR down),
        # or entered a forbidden tree/pit/bridge/dynamic-hazard exclusion zone:
        # search perpendicular bypass corridors around the first violation (or midpoint).
        if allow_lateral_bypass and dist_sg >= 12.0 and time.monotonic() < plan_deadline:
            ux, uy = dx / dist_sg, dy / dist_sg
            px, py = -uy, ux  # perpendicular unit vector
            mid_pivot = (
                (start_xyz[0] + goal_xyz[0]) * 0.5,
                (start_xyz[1] + goal_xyz[1]) * 0.5,
            )
            pivots = [mid_pivot]
            if direct:
                _, bad = compute_max_uphill_slope(direct, max_slope_deg=slope_limit)
                ehits = path_exclusion_hits(direct, map_id, eff_exclusions)
                if ehits:
                    ep = ehits[0][2]
                    if math.hypot(ep[0] - mid_pivot[0], ep[1] - mid_pivot[1]) > 25.0:
                        pivots.insert(0, ep)
                if bad:
                    bad_p = (bad[0][2][0], bad[0][2][1])
                    if math.hypot(bad_p[0] - mid_pivot[0], bad_p[1] - mid_pivot[1]) > 40.0:
                        pivots.insert(0, bad_p)

            best_ok_cand = None
            for pivot in pivots:
                if time.monotonic() >= plan_deadline:
                    break
                for offset in eff_lateral_offsets:
                    if time.monotonic() >= plan_deadline:
                        break
                    for sign in (1.0, -1.0):
                        if time.monotonic() >= plan_deadline:
                            break
                        mx = pivot[0] + px * offset * sign
                        my = pivot[1] + py * offset * sign
                        mz = self.estimate_ground_z(
                            mx, my, map_id=map_id,
                            z_hints=(start_xyz[2], goal_xyz[2]) + self.DEFAULT_Z_HINTS,
                        )
                        if mz is None:
                            continue
                        seg1 = self.query_raw(start_xyz, (mx, my, mz), map_id=map_id)
                        if not seg1:
                            continue
                        ms1, _ = compute_max_uphill_slope(seg1, max_slope_deg=slope_limit)
                        if ms1 > slope_limit and best_ok_cand is not None:
                            continue
                        seg2 = self.query_raw(seg1[-1], goal_xyz, map_id=map_id)
                        if not seg2:
                            continue
                        combined = seg1 + seg2[1:]
                        ms_c, bad_c = compute_max_uphill_slope(combined, max_slope_deg=slope_limit)
                        eh_c = path_exclusion_hits(combined, map_id, eff_exclusions)
                        cand = dict(
                            ok=True,
                            raw=combined,
                            max_slope_deg=ms_c,
                            bad_edge_count=len(bad_c),
                            exclusion_hits=len(eh_c),
                            length_yd=round(path_length_2d(combined), 1),
                            bypass_used=(round(mx, 1), round(my, 1), round(mz, 1)),
                            slope_ok=(ms_c <= slope_limit and len(eh_c) == 0),
                        )
                        if cand['slope_ok']:
                            if best_ok_cand is None or cand['length_yd'] < best_ok_cand['length_yd']:
                                best_ok_cand = cand
                        elif best is None or (cand['exclusion_hits'], cand['max_slope_deg'], cand['length_yd']) < (best.get('exclusion_hits', 0), best['max_slope_deg'], best['length_yd']):
                            best = cand
                    if best_ok_cand is not None:
                        best = best_ok_cand
                        break
                if best_ok_cand is not None:
                    break

        if best is None:
            return dict(
                ok=False,
                waypoints_world=[],
                max_slope_deg=999.0,
                bad_edge_count=0,
                length_yd=0.0,
                bypass_used=None,
                slope_ok=False,
            )
        # If 1-level bypass reduced the steep edges to a single sub-segment, recursively refine it once
        # only when sufficient wall-clock budget remains (`>= 1.0s`).
        rem_for_rec = plan_deadline - time.monotonic()
        if (
            not best['slope_ok']
            and allow_lateral_bypass
            and _depth < _max_depth
            and rem_for_rec >= 1.0
            and isinstance(best.get('bypass_used'), (tuple, list))
            and len(best['bypass_used']) == 3
        ):
            bx, by, bz = best['bypass_used']
            p1 = self.plan_path_world(
                start_xyz, (bx, by, bz),
                map_id=map_id, max_slope_deg=slope_limit, epsilon_yd=epsilon_yd,
                allow_lateral_bypass=True, lateral_offsets=eff_lateral_offsets,
                extra_exclusions=extra_exclusions,
                time_budget_s=max(0.5, rem_for_rec * 0.5),
                _depth=_depth + 1, _max_depth=_max_depth,
            )
            rem_p2 = plan_deadline - time.monotonic()
            p2 = (
                self.plan_path_world(
                    (bx, by, bz), goal_xyz,
                    map_id=map_id, max_slope_deg=slope_limit, epsilon_yd=epsilon_yd,
                    allow_lateral_bypass=True, lateral_offsets=eff_lateral_offsets,
                    extra_exclusions=extra_exclusions,
                    time_budget_s=max(0.5, rem_p2),
                    _depth=_depth + 1, _max_depth=_max_depth,
                )
                if rem_p2 >= 0.5
                else dict(ok=False)
            )
            if p1.get('ok') and p2.get('ok'):
                merged = p1['waypoints_world'] + p2['waypoints_world'][1:]
                ms_m = max(p1['max_slope_deg'], p2['max_slope_deg'])
                eh_m = path_exclusion_hits(merged, map_id, eff_exclusions)
                if (len(eh_m), ms_m) < (best.get('exclusion_hits', 0), best['max_slope_deg']):
                    result = finalize(merged, best['bypass_used'])
                    if result['ok']:
                        return result
        # Final weave pass on whichever corridor won (direct or lateral bypass) so remaining exclusion clips are cleared
        if allow_lateral_bypass and best.get('exclusion_hits', 0) > 0 and best.get('raw') and time.monotonic() < plan_deadline:
            woven = self._detour_around_exclusions(
                best['raw'], map_id=map_id, slope_limit=slope_limit, exclusions=eff_exclusions, deadline=plan_deadline
            )
            if woven:
                ms_w, bad_w = compute_max_uphill_slope(woven, max_slope_deg=slope_limit)
                eh_w = path_exclusion_hits(woven, map_id, eff_exclusions)
                if (len(eh_w), ms_w) < (best.get('exclusion_hits', 0), best['max_slope_deg']):
                    best = dict(
                        ok=True,
                        raw=woven,
                        max_slope_deg=ms_w,
                        bad_edge_count=len(bad_w),
                        exclusion_hits=len(eh_w),
                        length_yd=round(path_length_2d(woven), 1),
                        bypass_used=best.get('bypass_used') or 'tree_weave',
                        slope_ok=(ms_w <= slope_limit and len(eh_w) == 0),
                    )
        return finalize(best['raw'], best['bypass_used'])

    def plan_path_norm(
        self,
        start_norm,
        goal_norm,
        zone_hash,
        *,
        max_slope_deg=None,
        epsilon_yd=2.0,
        allow_lateral_bypass=True,
        extra_exclusions=None,
        exclusions_override=None,
        time_budget_s=None,
    ):
        """Plan a slope-validated 3D Detour route in normalized zone coordinates."""
        if zone_hash not in ZONE_WORLD_MAP_BOUNDS:
            return dict(ok=False, reason='unsupported_zone', waypoints_norm=[], waypoints_world=[])
        mid = zone_map_id(zone_hash)
        sx, sy = zone_norm_to_world(start_norm[0], start_norm[1], zone_hash)
        gx, gy = zone_norm_to_world(goal_norm[0], goal_norm[1], zone_hash)
        dist_sg = math.hypot(gx - sx, gy - sy)
        eff_norm_budget = (
            float(time_budget_s)
            if time_budget_s is not None
            else (4.0 if dist_sg < 120.0 else 12.0)
        )
        norm_deadline = time.monotonic() + max(0.5, eff_norm_budget)
        sz = self.estimate_ground_z(sx, sy, map_id=mid, thorough=True)
        gz = self.estimate_ground_z(
            gx, gy, map_id=mid,
            z_hints=((sz,) + self.DEFAULT_Z_HINTS) if sz is not None else self.DEFAULT_Z_HINTS,
            thorough=True,
        )
        if sz is None or gz is None:
            return dict(ok=False, reason='ground_z_unavailable', waypoints_norm=[], waypoints_world=[])
        res = self.plan_path_world(
            (sx, sy, sz),
            (gx, gy, gz),
            map_id=mid,
            max_slope_deg=max_slope_deg,
            epsilon_yd=epsilon_yd,
            allow_lateral_bypass=allow_lateral_bypass,
            extra_exclusions=extra_exclusions,
            exclusions_override=exclusions_override,
            time_budget_s=max(0.5, norm_deadline - time.monotonic()),
        )
        if not res.get('ok') and (norm_deadline - time.monotonic()) >= 0.8:
            # Guard against multi-layer .mmap canopy/root traps (e.g. giant tree canopy polygon
            # above ground) where DEFAULT_Z_HINTS snapped an endpoint to a disconnected upper
            # layer. Retry using an alternate ground layer guided by the opposite endpoint's Z
            # and repair `_z_cache` only when the alternate path succeeds.
            alt_sz = self._probe_alt_ground_z(sx, sy, map_id=mid, ref_z=gz, avoid_z=sz)
            if alt_sz is not None and (norm_deadline - time.monotonic()) >= 0.5:
                alt_res = self.plan_path_world(
                    (sx, sy, alt_sz),
                    (gx, gy, gz),
                    map_id=mid,
                    max_slope_deg=max_slope_deg,
                    epsilon_yd=epsilon_yd,
                    allow_lateral_bypass=allow_lateral_bypass,
                    extra_exclusions=extra_exclusions,
                    exclusions_override=exclusions_override,
                    time_budget_s=max(0.5, norm_deadline - time.monotonic()),
                )
                if alt_res.get('ok'):
                    self._z_cache[(int(mid), int(round(sx / 5.0)), int(round(sy / 5.0)))] = alt_sz
                    res = alt_res
            if not res.get('ok') and (norm_deadline - time.monotonic()) >= 0.8:
                alt_gz = self._probe_alt_ground_z(gx, gy, map_id=mid, ref_z=sz, avoid_z=gz)
                if alt_gz is not None and (norm_deadline - time.monotonic()) >= 0.5:
                    alt_res = self.plan_path_world(
                        (sx, sy, sz),
                        (gx, gy, alt_gz),
                        map_id=mid,
                        max_slope_deg=max_slope_deg,
                        epsilon_yd=epsilon_yd,
                        allow_lateral_bypass=allow_lateral_bypass,
                        extra_exclusions=extra_exclusions,
                        exclusions_override=exclusions_override,
                        time_budget_s=max(0.5, norm_deadline - time.monotonic()),
                    )
                    if alt_res.get('ok'):
                        self._z_cache[(int(mid), int(round(gx / 5.0)), int(round(gy / 5.0)))] = alt_gz
                        res = alt_res
        res['waypoints_norm'] = [
            world_to_zone_norm(wx, wy, zone_hash)
            for wx, wy, _wz in res.get('waypoints_world', ())
        ]
        res['reason'] = ('ok' if res.get('ok') else
                         'unsafe_path' if res.get('bad_edge_count') or res.get('exclusion_hits') else 'no_path')
        return res

    def replan_unstuck_norm(
        self,
        cur_norm,
        goal_norm,
        zone_hash,
        *,
        max_slope_deg=None,
        epsilon_yd=2.0,
        escape_radii=(22.0, 45.0),
        extra_exclusions=None,
    ):
        """Live 3D stall recovery: find a walkable low-slope 3D Detour bypass from `cur_norm` to `goal_norm`.

        Checks cached learned bypasses first (within 15 yd of a previously solved stall) when no
        temporary `extra_exclusions` are active, then tries direct slope-validated 3D Detour, and
        if `cur_norm` is wedged in a cliff/tree pocket, probes 8 radial escape anchors around
        `cur_norm` to find an open `< max_slope` exit.
        """
        if zone_hash not in ZONE_WORLD_MAP_BOUNDS or not self.available():
            return dict(ok=False, reason='nav3d_unavailable', waypoints_norm=[])
        slope_limit = self.max_slope_deg if max_slope_deg is None else float(max_slope_deg)
        mid = zone_map_id(zone_hash)
        sx, sy = zone_norm_to_world(cur_norm[0], cur_norm[1], zone_hash)
        gx, gy = zone_norm_to_world(goal_norm[0], goal_norm[1], zone_hash)

        cache_key = f'{int(zone_hash)}:{int(round(sx / 15.0))},{int(round(sy / 15.0))}->{int(round(gx / 25.0))},{int(round(gy / 25.0))}'
        if not extra_exclusions:
            cached = self._learned.get(cache_key)
            if cached and cached.get('start_norm') == list(cur_norm) and cached.get('goal_norm') == list(goal_norm):
                points = cached.get('waypoints_world', ())
                check = validate_execution_path(points, mid, self.exclusions, slope_limit)
                if check['ok']:
                    return dict(check, reason='cached_3d_bypass', waypoints_norm=[
                        world_to_zone_norm(wx, wy, zone_hash) for wx, wy, _ in points[1:]])

        res = self.plan_path_norm(
            cur_norm,
            goal_norm,
            zone_hash,
            max_slope_deg=slope_limit,
            epsilon_yd=epsilon_yd,
            allow_lateral_bypass=True,
            extra_exclusions=extra_exclusions,
        )
        if res.get('ok') and res.get('slope_ok') and len(res.get('waypoints_norm', ())) >= 2:
            out_wps = res['waypoints_norm'][1:]
            if not extra_exclusions:
                self._learned[cache_key] = {
                    'waypoints_world': res['waypoints_world'],
                    'start_norm': list(cur_norm), 'goal_norm': list(goal_norm),
                }
                self._save_cache()
            return dict(
                ok=True,
                reason='detour3d_replan',
                waypoints_norm=out_wps,
                max_slope_deg=res['max_slope_deg'],
                slope_ok=True,
            )

        # Wedged right against a steep slope or obstacle: probe 8 radial open points around `cur`
        sz = self.estimate_ground_z(sx, sy, map_id=mid, thorough=True)
        gz = self.estimate_ground_z(
            gx, gy, map_id=mid,
            z_hints=((sz,) + self.DEFAULT_Z_HINTS) if sz is not None else self.DEFAULT_Z_HINTS,
            thorough=True,
        )
        if sz is None or gz is None:
            return dict(ok=False, reason='ground_z_unavailable', waypoints_norm=[])
        eff_exclusions = (
            list(self.exclusions) + list(extra_exclusions)
            if extra_exclusions
            else self.exclusions
        )
        best_escape = None
        for rad in escape_radii:
            for k in range(8):
                ang = k * (math.tau / 8.0)
                ex = sx + math.cos(ang) * rad
                ey = sy + math.sin(ang) * rad
                ez = self.estimate_ground_z(
                    ex, ey, map_id=mid, z_hints=(sz,) + self.DEFAULT_Z_HINTS
                )
                if ez is None:
                    continue
                seg_out = self.query_raw((sx, sy, sz), (ex, ey, ez), map_id=mid)
                if not seg_out:
                    continue
                ms_out, _ = compute_max_uphill_slope(seg_out, max_slope_deg=slope_limit)
                if ms_out > slope_limit or path_exclusion_hits(seg_out, mid, eff_exclusions):
                    continue
                tail = self.plan_path_world(
                    seg_out[-1],
                    (gx, gy, gz),
                    map_id=mid,
                    max_slope_deg=slope_limit,
                    epsilon_yd=epsilon_yd,
                    allow_lateral_bypass=True,
                    extra_exclusions=extra_exclusions,
                )
                if tail.get('ok') and tail.get('slope_ok'):
                    candidate = _execution_path(seg_out + tail['waypoints_world'][1:],
                                                map_id=mid, exclusions=eff_exclusions,
                                                slope_limit=slope_limit, epsilon_yd=epsilon_yd)
                    if not candidate['ok']:
                        continue
                    total_len = candidate['length_yd']
                    if best_escape is None or total_len < best_escape[0]:
                        best_escape = (total_len, candidate['max_slope_deg'], candidate['waypoints_world'])
            if best_escape is not None:
                break

        if best_escape is not None:
            out_wps = [
                world_to_zone_norm(wx, wy, zone_hash)
                for wx, wy, _wz in best_escape[2][1:]
            ]
            if not extra_exclusions:
                self._learned[cache_key] = {
                    'waypoints_world': best_escape[2],
                    'start_norm': list(cur_norm), 'goal_norm': list(goal_norm),
                }
                self._save_cache()
            return dict(
                ok=True,
                reason='detour3d_radial_escape',
                waypoints_norm=out_wps,
                max_slope_deg=best_escape[1],
                slope_ok=True,
            )

        return dict(ok=False, reason='no_low_slope_3d_path', waypoints_norm=[])

    def plan_multihop_rejoin_world(
        self,
        start_xyz,
        goal_candidates_world,
        *,
        map_id=0,
        max_slope_deg=None,
        epsilon_yd=2.0,
        extra_exclusions=None,
        forbidden_boxes_world=None,
        step_yd=25.0,
        max_hops=8,
        max_expansions=60,
        time_budget_s=8.0,
        finish_radius_yd=45.0,
        endpoint_snap_tol_yd=2.5,
    ):
        """Universal map-agnostic 3D multi-hop safe rejoin planner (bounded Lazy Weighted A*).

        Finds a slope-validated, exclusion-free, forbidden-box-free 3D Detour path from an
        arbitrary off-route world coordinate `start_xyz` (2D `(x, y)` or 3D `(x, y, z)`) to
        any valid candidate in `goal_candidates_world`.

        Every short hop (20-40 yd) is strictly verified via
        `plan_path_world(..., allow_lateral_bypass=False)` against bidirectional slope
        `<= max_slope_deg`, `exclusion_hits == 0`, and `box_hits == 0`.
        """
        t_start = time.monotonic()
        deadline = t_start + max(0.05, float(time_budget_s))
        slope_limit = self.max_slope_deg if max_slope_deg is None else float(max_slope_deg)
        max_hops_i = max(1, int(max_hops))
        max_exp_i = max(1, int(max_expansions))
        step_main = max(10.0, min(40.0, float(step_yd)))
        finish_r = max(float(finish_radius_yd), step_main * 1.5)
        snap_tol = max(0.5, float(endpoint_snap_tol_yd))
        boxes_world = _normalize_boxes_world(forbidden_boxes_world)

        def _fail(reason, *, expansions=0):
            return dict(
                ok=False,
                slope_ok=False,
                waypoints_world=[],
                max_slope_deg=999.0,
                bad_edge_count=0,
                exclusion_hits=0,
                box_hits=0,
                length_yd=0.0,
                bypass_used=None,
                reason=reason,
                hops=0,
                expansions=expansions,
                elapsed_s=round(time.monotonic() - t_start, 3),
                goal_index=None,
                goal_world=None,
            )

        if not self.available():
            return _fail('nav3d_unavailable')

        if not isinstance(start_xyz, (tuple, list)) or len(start_xyz) < 2:
            return _fail('invalid_start')
        sx, sy = float(start_xyz[0]), float(start_xyz[1])
        if not (math.isfinite(sx) and math.isfinite(sy)):
            return _fail('invalid_start')
        if len(start_xyz) >= 3 and start_xyz[2] is not None and math.isfinite(float(start_xyz[2])):
            sz = float(start_xyz[2])
        else:
            goal_ref_z = None
            best_gd = None
            for raw_g in (goal_candidates_world or ()):
                if isinstance(raw_g, (tuple, list)) and len(raw_g) >= 3 and raw_g[2] is not None:
                    try:
                        gx0, gy0, gz0 = float(raw_g[0]), float(raw_g[1]), float(raw_g[2])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(gx0) and math.isfinite(gy0) and math.isfinite(gz0):
                        gd = math.hypot(gx0 - sx, gy0 - sy)
                        if best_gd is None or gd < best_gd:
                            best_gd = gd
                            goal_ref_z = gz0
            z_hints_start = (
                ((goal_ref_z,) + self.DEFAULT_Z_HINTS)
                if goal_ref_z is not None
                else self.DEFAULT_Z_HINTS
            )
            sz = self.estimate_ground_z(sx, sy, map_id=map_id, z_hints=z_hints_start, thorough=True)
            if sz is None or not math.isfinite(sz):
                return _fail('ground_z_unavailable')
            if goal_ref_z is not None and abs(sz - goal_ref_z) >= 10.0:
                alt_sz = self._probe_alt_ground_z(sx, sy, map_id=map_id, ref_z=goal_ref_z, avoid_z=sz)
                if alt_sz is not None and abs(alt_sz - goal_ref_z) < abs(sz - goal_ref_z):
                    self._z_cache[(int(map_id), int(round(sx / 5.0)), int(round(sy / 5.0)))] = alt_sz
                    sz = alt_sz
        start_pt = (sx, sy, sz)

        if _point_in_boxes_world(sx, sy, boxes_world):
            return _fail('start_in_forbidden_box')

        eff_exclusions = (
            list(self.exclusions) + list(extra_exclusions)
            if extra_exclusions
            else list(self.exclusions)
        )
        map_exclusions = [
            e for e in eff_exclusions
            if int(e.get('map_id', -1)) == int(map_id)
        ]
        excl_circles = [
            (float(e['wx']), float(e['wy']), float(e.get('radius_yd', 0.0)))
            for e in map_exclusions
        ]

        goals = []
        for orig_idx, raw_g in enumerate(goal_candidates_world or ()):
            if not isinstance(raw_g, (tuple, list)) or len(raw_g) < 2:
                continue
            gx, gy = float(raw_g[0]), float(raw_g[1])
            if not (math.isfinite(gx) and math.isfinite(gy)):
                continue
            gz = (
                float(raw_g[2])
                if len(raw_g) >= 3 and raw_g[2] is not None and math.isfinite(float(raw_g[2]))
                else None
            )
            if _point_in_boxes_world(gx, gy, boxes_world):
                continue
            if any(math.hypot(gx - ox, gy - oy) <= 1.0 for _, ox, oy, _ in goals):
                continue
            goals.append((orig_idx, gx, gy, gz))
        if not goals:
            return _fail('no_valid_goals')

        def _point_blocked_2d(wx, wy, *, margin_yd=0.5):
            if _point_in_boxes_world(wx, wy, boxes_world, margin_yd=margin_yd):
                return True
            for ex, ey, er in excl_circles:
                rr = er + margin_yd
                dx = wx - ex
                dy = wy - ey
                if dx * dx + dy * dy <= rr * rr:
                    return True
            return False

        def _segment_blocked_2d(ax, ay, bx, by):
            if _segment_hits_boxes_world((ax, ay), (bx, by), boxes_world):
                return True
            if map_exclusions and path_exclusion_hits([(ax, ay, 0.0), (bx, by, 0.0)], map_id, map_exclusions):
                return True
            return False

        def _heuristic(wx, wy):
            return min(math.hypot(gx - wx, gy - wy) for _, gx, gy, _ in goals)

        min_goal_dist = min(math.hypot(gx - sx, gy - sy) for _, gx, gy, _ in goals)
        is_long_range = min_goal_dist > max(160.0, step_main * max_hops_i * 0.85)
        if is_long_range:
            eff_step_main = min(110.0, max(step_main, float(math.ceil((min_goal_dist * 1.35) / max_hops_i))))
            eff_max_hops = max(max_hops_i, min(14, int(math.ceil((min_goal_dist * 1.6) / eff_step_main))))
            eff_finish_r = max(finish_r, eff_step_main * 1.5)
        else:
            eff_step_main = step_main
            eff_max_hops = max_hops_i
            eff_finish_r = finish_r

        cell_yd = max(8.0, eff_step_main * 0.55)

        def _cell_key(wx, wy):
            return (int(round(wx / cell_yd)), int(round(wy / cell_yd)))

        expansions = 0
        budget_reason = 'multihop_no_path'
        goal_z_resolved = {}

        def _eval_hop(cur_xyz, dst_x, dst_y, dst_z, *, is_goal=False):
            nonlocal expansions, budget_reason
            if time.monotonic() >= deadline:
                budget_reason = 'multihop_time_budget_exceeded'
                return None
            if expansions >= max_exp_i:
                budget_reason = 'multihop_max_expansions'
                return None
            if dst_z is not None:
                z_hint = dst_z
            else:
                z_key = (int(map_id), int(round(dst_x / 5.0)), int(round(dst_y / 5.0)))
                z_hint = self._z_cache.get(z_key)
                if z_hint is None:
                    z_hint = cur_xyz[2]
            rem_t = max(0.5, min(4.0, deadline - time.monotonic()))
            expansions += 1
            leg = self.plan_path_world(
                cur_xyz,
                (dst_x, dst_y, z_hint),
                map_id=map_id,
                max_slope_deg=slope_limit,
                epsilon_yd=epsilon_yd,
                allow_lateral_bypass=False,
                extra_exclusions=extra_exclusions,
                query_timeout=rem_t,
            )
            if (
                is_goal
                and not leg.get('ok')
                and dst_z is None
                and leg.get('bad_edge_count', 0) == 0
                and leg.get('exclusion_hits', 0) == 0
                and (dst_x, dst_y) not in goal_z_resolved
                and expansions < max_exp_i
                and time.monotonic() < deadline
            ):
                est_z = self.estimate_ground_z(
                    dst_x, dst_y, map_id=map_id, z_hints=(cur_xyz[2],) + self.DEFAULT_Z_HINTS
                )
                goal_z_resolved[(dst_x, dst_y)] = est_z
                if est_z is not None and abs(est_z - z_hint) > 1.0:
                    rem_t = max(0.5, min(4.0, deadline - time.monotonic()))
                    expansions += 1
                    leg = self.plan_path_world(
                        cur_xyz,
                        (dst_x, dst_y, est_z),
                        map_id=map_id,
                        max_slope_deg=slope_limit,
                        epsilon_yd=epsilon_yd,
                        allow_lateral_bypass=False,
                        extra_exclusions=extra_exclusions,
                        query_timeout=rem_t,
                    )
            if (
                leg.get('ok') is not True
                or leg.get('slope_ok') is not True
                or leg.get('exclusion_hits', 0) != 0
            ):
                return None
            wps = leg.get('waypoints_world') or ()
            if len(wps) < 2:
                return None
            if math.hypot(wps[0][0] - cur_xyz[0], wps[0][1] - cur_xyz[1]) > snap_tol:
                return None
            end_tol = snap_tol if is_goal else max(snap_tol, min(12.0, eff_step_main * 0.16))
            if math.hypot(wps[-1][0] - dst_x, wps[-1][1] - dst_y) > end_tol:
                return None
            if not is_goal:
                min_prog = max(4.0, eff_step_main * 0.25)
                if math.hypot(wps[-1][0] - cur_xyz[0], wps[-1][1] - cur_xyz[1]) < min_prog:
                    return None
                if _point_in_boxes_world(wps[-1][0], wps[-1][1], boxes_world):
                    return None
            if path_forbidden_box_hits(wps, boxes_world):
                return None
            return leg

        # Node storage: (xyz, parent_id, hop_wps, g_cost, hops)
        nodes = [(start_pt, -1, [start_pt], 0.0, 0)]
        best_g = {_cell_key(sx, sy): 0.0}

        def _finalize_path(node_id, close_wps, orig_idx, gx, gy, *, bypass_label='multihop_rejoin', hops_override=None):
            chain = []
            cur_id = node_id
            while cur_id > 0:
                chain.append(nodes[cur_id][2])
                cur_id = nodes[cur_id][1]
            chain.reverse()
            raw = []
            for seg in chain + [close_wps]:
                for pt in seg:
                    if not raw or math.hypot(pt[0] - raw[-1][0], pt[1] - raw[-1][1]) > 1e-3 or abs(pt[2] - raw[-1][2]) > 1e-3:
                        raw.append(tuple(pt))
            raw_check = validate_execution_path(raw, map_id, eff_exclusions, slope_limit)
            if not raw_check['ok'] or path_forbidden_box_hits(raw, boxes_world):
                return None
            if math.hypot(raw[0][0] - sx, raw[0][1] - sy) > snap_tol:
                return None
            if math.hypot(raw[-1][0] - gx, raw[-1][1] - gy) > snap_tol:
                return None
            final_pts, final_check = raw, raw_check
            simplified = rdp_simplify_3d(raw, epsilon_yd=epsilon_yd)
            simplified = enforce_min_spacing_3d(simplified, min_spacing_yd=DEFAULT_MIN_WAYPOINT_SPACING_YD)
            simp_check = validate_execution_path(simplified, map_id, eff_exclusions, slope_limit)
            if simp_check['ok'] and not path_forbidden_box_hits(simplified, boxes_world):
                final_pts, final_check = simplified, simp_check
            hops_total = (nodes[node_id][4] + 1) if hops_override is None else int(hops_override)
            return dict(
                final_check,
                waypoints_world=final_pts,
                bypass_used=bypass_label,
                reason='ok',
                hops=hops_total,
                expansions=expansions,
                elapsed_s=round(time.monotonic() - t_start, 3),
                goal_index=orig_idx,
                goal_world=tuple(final_pts[-1]),
                box_hits=0,
            )

        def _try_close_to_goals(node_id, *, max_radius=None):
            node_xyz = nodes[node_id][0]
            close_r = eff_finish_r if max_radius is None else float(max_radius)
            close_list = []
            for orig_idx, gx, gy, gz in goals:
                d = math.hypot(gx - node_xyz[0], gy - node_xyz[1])
                if d <= close_r:
                    close_list.append((d, orig_idx, gx, gy, gz))
            close_list.sort(key=lambda item: item[0])
            for _d, orig_idx, gx, gy, gz in close_list:
                if time.monotonic() >= deadline or expansions >= max_exp_i:
                    break
                if _segment_blocked_2d(node_xyz[0], node_xyz[1], gx, gy):
                    continue
                eff_gz = gz if gz is not None else goal_z_resolved.get((gx, gy))
                leg = _eval_hop(node_xyz, gx, gy, eff_gz, is_goal=True)
                if leg is None:
                    continue
                solved = _finalize_path(node_id, leg['waypoints_world'], orig_idx, gx, gy)
                if solved is not None:
                    return solved
            return None

        # Step 0: if start is already within finish radius of any goal, try direct close first.
        direct_res = _try_close_to_goals(0, max_radius=finish_r)
        if direct_res is not None:
            return direct_res

        # Step 0b: Long-range off-route rejoin (> 160 yd & beyond local hop reach): try direct /
        # 1-level lateral-bypass 3D Detour on candidate goals with strict HR-031 box & exclusion
        # verification before falling back to macro-step A* (which handles forbidden-box detours).
        if is_long_range:
            lr_frac = 0.65 if boxes_world else 0.75
            stage1_deadline = min(deadline, t_start + max(2.5, (deadline - t_start) * lr_frac))
            sorted_goals = sorted(
                ((math.hypot(gx - sx, gy - sy), orig_idx, gx, gy, gz) for orig_idx, gx, gy, gz in goals),
                key=lambda item: item[0],
            )
            failed_lr_xy = []
            best_lr = None
            extra_probes_after_hit = 0
            for d_g, orig_idx, gx, gy, gz in sorted_goals:
                if time.monotonic() >= stage1_deadline or expansions >= max_exp_i:
                    break
                if best_lr is not None and extra_probes_after_hit >= 2:
                    break
                if any(math.hypot(gx - fx, gy - fy) <= 8.0 for fx, fy in failed_lr_xy):
                    continue
                eff_gz = gz if gz is not None else goal_z_resolved.get((gx, gy))
                if eff_gz is None:
                    eff_gz = self.estimate_ground_z(
                        gx, gy, map_id=map_id, z_hints=(sz,) + self.DEFAULT_Z_HINTS, thorough=True
                    )
                    goal_z_resolved[(gx, gy)] = eff_gz
                if eff_gz is None:
                    failed_lr_xy.append((gx, gy))
                    continue
                rem_t = max(0.5, min(4.0, stage1_deadline - time.monotonic()))
                expansions += 1
                leg = self.plan_path_world(
                    start_pt,
                    (gx, gy, eff_gz),
                    map_id=map_id,
                    max_slope_deg=slope_limit,
                    epsilon_yd=epsilon_yd,
                    allow_lateral_bypass=True,
                    extra_exclusions=extra_exclusions,
                    query_timeout=rem_t,
                    _max_depth=0,
                )
                if (
                    not leg.get('ok')
                    and gz is None
                    and time.monotonic() < stage1_deadline
                    and expansions < max_exp_i
                ):
                    alt_gz = self._probe_alt_ground_z(gx, gy, map_id=map_id, ref_z=sz, avoid_z=eff_gz)
                    if alt_gz is not None:
                        rem_t = max(0.5, min(4.0, stage1_deadline - time.monotonic()))
                        expansions += 1
                        alt_leg = self.plan_path_world(
                            start_pt,
                            (gx, gy, alt_gz),
                            map_id=map_id,
                            max_slope_deg=slope_limit,
                            epsilon_yd=epsilon_yd,
                            allow_lateral_bypass=True,
                            extra_exclusions=extra_exclusions,
                            query_timeout=rem_t,
                            _max_depth=0,
                        )
                        if alt_leg.get('ok'):
                            goal_z_resolved[(gx, gy)] = alt_gz
                            leg = alt_leg
                wps_lr = leg.get('waypoints_world') or ()
                solved_lr = None
                if (
                    leg.get('ok') is True
                    and leg.get('slope_ok') is True
                    and leg.get('exclusion_hits', 0) == 0
                    and len(wps_lr) >= 2
                    and not path_forbidden_box_hits(wps_lr, boxes_world)
                ):
                    solved_lr = _finalize_path(
                        0,
                        wps_lr,
                        orig_idx,
                        gx,
                        gy,
                        bypass_label=(leg.get('bypass_used') or 'multihop_rejoin_long_range'),
                        hops_override=(2 if leg.get('bypass_used') else 1),
                    )
                if solved_lr is None:
                    failed_lr_xy.append((gx, gy))
                    continue
                len_yd = float(solved_lr.get('length_yd', path_length_2d(solved_lr['waypoints_world'])))
                if best_lr is None or len_yd < best_lr[0]:
                    best_lr = (len_yd, solved_lr)
                if len_yd <= max(d_g * 1.65, d_g + 100.0):
                    return best_lr[1]
                extra_probes_after_hit += 1
            if best_lr is not None:
                return best_lr[1]

        heap = []
        seq = 0

        def _push_neighbors(node_id):
            nonlocal seq
            node_xyz, _pid, _wps, g_cost, hops = nodes[node_id]
            if hops >= eff_max_hops:
                return
            nx, ny = node_xyz[0], node_xyz[1]
            _, nearest_gx, nearest_gy, _ = min(
                goals, key=lambda g: math.hypot(g[1] - nx, g[2] - ny)
            )
            base_ang = math.atan2(nearest_gy - ny, nearest_gx - nx)
            rings = [
                (eff_step_main, tuple(k * (math.tau / 12.0) for k in range(12)), 0.0),
            ]
            if eff_step_main >= 18.0:
                short_step = max(10.0, round(eff_step_main * 0.65, 2))
                rings.append((
                    short_step,
                    (0.0, math.radians(30.0), math.radians(-30.0),
                     math.radians(60.0), math.radians(-60.0),
                     math.radians(90.0), math.radians(-90.0)),
                    2.0,
                ))
            for radius, offsets, vpen in rings:
                for off in offsets:
                    ang = base_ang + off
                    cx = nx + math.cos(ang) * radius
                    cy = ny + math.sin(ang) * radius
                    if _point_blocked_2d(cx, cy, margin_yd=0.5):
                        continue
                    if _segment_blocked_2d(nx, ny, cx, cy):
                        continue
                    g_est = g_cost + radius
                    ck = _cell_key(cx, cy)
                    prev_g = best_g.get(ck)
                    if prev_g is not None and g_est >= prev_g - 2.0:
                        continue
                    f_val = (g_est + vpen) + 1.25 * _heuristic(cx, cy)
                    seq += 1
                    heapq.heappush(heap, (f_val, hops + 1, seq, g_est, node_id, cx, cy))

        _push_neighbors(0)

        while heap:
            if time.monotonic() >= deadline:
                budget_reason = 'multihop_time_budget_exceeded'
                break
            if expansions >= max_exp_i:
                budget_reason = 'multihop_max_expansions'
                break
            _f, next_hops, _seq, g_est, parent_id, cx, cy = heapq.heappop(heap)
            if next_hops > eff_max_hops:
                continue
            ck_cand = _cell_key(cx, cy)
            prev_cand_g = best_g.get(ck_cand)
            if prev_cand_g is not None and g_est >= prev_cand_g - 2.0:
                continue
            parent_xyz, _, _, parent_g, _ = nodes[parent_id]
            leg = _eval_hop(parent_xyz, cx, cy, None, is_goal=False)
            if leg is None:
                continue
            wps = leg['waypoints_world']
            end_xyz = tuple(wps[-1])
            g_new = parent_g + float(leg['length_yd'])
            ck_end = _cell_key(end_xyz[0], end_xyz[1])
            prev_end_g = best_g.get(ck_end)
            if prev_end_g is not None and g_new >= prev_end_g - 2.0:
                continue
            best_g[ck_end] = g_new
            if ck_cand != ck_end and (prev_cand_g is None or g_new < prev_cand_g):
                best_g[ck_cand] = g_new
            node_id = len(nodes)
            nodes.append((end_xyz, parent_id, wps, g_new, next_hops))
            solved = _try_close_to_goals(node_id)
            if solved is not None:
                return solved
            if next_hops < eff_max_hops:
                _push_neighbors(node_id)

        return _fail(budget_reason, expansions=expansions)

    def probe_lateral_safety_norm(
        self,
        origin_norm,
        cand_norm,
        zone_hash,
        *,
        max_drop_yd=2.5,
        max_slope_deg=44.0,
    ):
        """Verify a short lateral detour/strafe step stays on continuous walkable 3D terrain.

        Protects against unrailed bridges (e.g. Stormwind Valley of Heroes Bridge above moat),
        cliffs, piers, and ramps where 2D `in_bounds` is True but stepping sideways drops into
        water or empty space. Probes multi-layer Z heights so elevated bridges above a moat do
        not pass merely because the moat floor exists 30 yd below.
        """
        if zone_hash not in ZONE_WORLD_MAP_BOUNDS or not self.available():
            return dict(safe=True, reason='nav3d_unavailable')
        mid = zone_map_id(zone_hash)
        ox, oy = zone_norm_to_world(origin_norm[0], origin_norm[1], zone_hash)
        cx, cy = zone_norm_to_world(cand_norm[0], cand_norm[1], zone_hash)
        target_dist = math.hypot(cx - ox, cy - oy)
        if target_dist < 0.25:
            return dict(safe=True, reason='negligible_step')

        # Probe origin ground Z quickly (cached 5-yd grid) plus an elevated bridge layer (+28 yd)
        # so multi-layer overpasses (e.g. Valley of Heroes Bridge z=95 above moat z=65) never pass
        # merely because the moat floor exists 30 yd below.
        base_z = self.estimate_ground_z(ox, oy, map_id=mid)
        probe_zs = (float(base_z) + 28.0, float(base_z)) if base_z is not None else (100.0, 40.0)
        layer_zs = []
        for zh in probe_zs:
            wps = self.query_raw((ox, oy, zh), (cx, cy, zh), map_id=mid)
            if not wps or len(wps) < 2:
                continue
            z0 = float(wps[0][2])
            if all(abs(z0 - prev_z) > 3.0 for prev_z, _ in layer_zs):
                layer_zs.append((z0, wps))

        if not layer_zs:
            return dict(safe=False, reason='no_navmesh_surface', target_dist=round(target_dist, 2))

        # On multi-layer structures (bridge over water/moat), check the TOP surface (highest Z),
        # because the player walks on the bridge deck, NOT the moat bottom 30 yd below.
        layer_zs.sort(key=lambda item: item[0], reverse=True)
        top_z, top_wps = layer_zs[0]
        end_x, end_y, end_z = float(top_wps[-1][0]), float(top_wps[-1][1]), float(top_wps[-1][2])
        end_err = math.hypot(end_x - cx, end_y - cy)
        z_drop = top_z - end_z
        raw_slope = compute_max_uphill_slope(top_wps, bidirectional=True)
        slope = float(raw_slope[0]) if isinstance(raw_slope, tuple) else float(raw_slope)
        if end_err > max(2.2, target_dist * 0.45):
            return dict(
                safe=False,
                reason='ledge_or_missing_navmesh',
                top_z=round(top_z, 2),
                end_z=round(end_z, 2),
                end_err=round(end_err, 2),
            )
        if z_drop > float(max_drop_yd):
            return dict(
                safe=False,
                reason='steep_drop_off',
                top_z=round(top_z, 2),
                end_z=round(end_z, 2),
                z_drop=round(z_drop, 2),
            )
        if slope > float(max_slope_deg):
            return dict(
                safe=False,
                reason='steep_lateral_slope',
                max_slope_deg=round(slope, 2),
            )
        return dict(
            safe=True,
            reason='ok',
            top_z=round(top_z, 2),
            end_z=round(end_z, 2),
            max_slope_deg=round(slope, 2),
        )

    def find_3d_shore_escape_norm(
        self,
        origin_norm,
        zone_hash,
        *,
        radii=(18.0, 32.0, 48.0),
        max_slope_deg=44.0,
    ):
        """Plan a 3D Detour shore-escape path after surfacing from water (HR-031).

        Probes 12 radial directions across `radii` and prefers the nearest walkable path
        whose endpoint climbs onto strictly higher dry shore/ramp terrain.
        """
        if zone_hash not in ZONE_WORLD_MAP_BOUNDS or not self.available():
            return dict(ok=False, reason='nav3d_unavailable', waypoints_norm=[])
        mid = zone_map_id(zone_hash)
        ox, oy = zone_norm_to_world(origin_norm[0], origin_norm[1], zone_hash)
        oz = self.estimate_ground_z(ox, oy, map_id=mid, thorough=True)
        if oz is None:
            return dict(ok=False, reason='origin_z_unavailable', waypoints_norm=[])

        best = None
        for radius in radii:
            for k in range(12):
                ang = (math.tau * k) / 12.0
                gx = ox + radius * math.cos(ang)
                gy = oy + radius * math.sin(ang)
                gz = self.estimate_ground_z(gx, gy, map_id=mid, z_hints=(oz + 5.0, oz, oz + 15.0))
                if gz is None:
                    continue
                plan = self.plan_path_world(
                    (ox, oy, oz),
                    (gx, gy, gz),
                    map_id=mid,
                    max_slope_deg=max_slope_deg,
                    epsilon_yd=2.0,
                )
                if not (plan.get('ok') and plan.get('slope_ok') and len(plan.get('waypoints_world') or ()) >= 2):
                    continue
                wps = plan['waypoints_world']
                z_gain = float(wps[-1][2]) - float(wps[0][2])
                score = (1 if z_gain >= 0.8 else 0, round(z_gain, 2), -float(plan.get('length_yd') or radius))
                if best is None or score > best[0]:
                    best = (score, plan, z_gain)
            if best is not None and best[0][0] == 1:
                break

        if best is None:
            return dict(ok=False, reason='no_shore_escape_path', waypoints_norm=[])
        _, plan, z_gain = best
        wps_norm = [
            world_to_zone_norm(wx, wy, zone_hash)
            for wx, wy, _wz in plan['waypoints_world'][1:]
        ]
        return dict(
            ok=True,
            reason='shore_escape_3d',
            z_gain=round(z_gain, 2),
            max_slope_deg=plan.get('max_slope_deg'),
            length_yd=plan.get('length_yd'),
            waypoints_norm=wps_norm,
        )


