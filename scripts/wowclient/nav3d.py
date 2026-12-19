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
import json
import math
import subprocess
from pathlib import Path

from .constants import (
    ZONE_WORLD_MAP_BOUNDS,
    world_to_zone_norm,
    zone_map_id,
    zone_norm_to_world,
)

DEFAULT_NAV_EXE = Path(
    r'C:\APP\opencode\project\wow pure network\.cache\agent-wow-nav-build\Release\agent_wow_nav.exe'
)
DEFAULT_MMAPS_DIR = Path(
    r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\mmaps'
)
DEFAULT_BYPASS_CACHE = Path(__file__).resolve().parents[2] / '.cache' / 'nav3d_learned_bypasses.json'
DEFAULT_EXCLUSIONS_PATH = Path(__file__).resolve().parent / 'routes' / 'nav3d_exclusions.json'
DEFAULT_MAX_SLOPE_DEG = 44.0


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


def compute_max_uphill_slope(waypoints_xyz, *, max_slope_deg=DEFAULT_MAX_SLOPE_DEG, min_horiz_yd=0.5, bidirectional=True):
    """Return `(max_slope_deg_observed, bad_edges)` over consecutive 3D edges.

    Each entry in `bad_edges` is `(edge_idx, slope_deg, p_start, p_end)`.
    When `bidirectional=True` (default), checks BOTH uphill (`dz > 0`) AND downhill
    (`dz < 0`) steep cliffs so routes never climb an unclimbable slope OR slide down
    a >44-50 deg drop-off into an inescapable pit.
    """
    max_ang = 0.0
    bad = []
    for i, (p, q) in enumerate(zip(waypoints_xyz, waypoints_xyz[1:])):
        d2 = math.hypot(q[0] - p[0], q[1] - p[1])
        dz = q[2] - p[2]
        eff_dz = abs(dz) if bidirectional else dz
        if d2 >= min_horiz_yd and eff_dz > 0.0:
            ang = math.degrees(math.atan2(eff_dz, d2))
            if ang > max_ang:
                max_ang = ang
            if ang > max_slope_deg:
                bad.append((i, round(ang, 1), p, q))
    return round(max_ang, 1), bad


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
    start_xy = (waypoints_xyz[0][0], waypoints_xyz[0][1])
    hits = []
    for i, (p, q) in enumerate(zip(waypoints_xyz, waypoints_xyz[1:])):
        seg_len = math.hypot(q[0] - p[0], q[1] - p[1])
        steps = max(4, min(64, int(math.ceil(seg_len / 3.5))))
        for k in range(1, steps + 1):
            t = k / float(steps)
            sx = p[0] + (q[0] - p[0]) * t
            sy = p[1] + (q[1] - p[1]) * t
            for ex, ey, r, eid in active:
                if math.hypot(sx - ex, sy - ey) <= r:
                    # Allow exiting if start is already inside and this sample is moving further out
                    if i == 0 and math.hypot(start_xy[0] - ex, start_xy[1] - ey) <= r:
                        if math.hypot(sx - ex, sy - ey) > math.hypot(start_xy[0] - ex, start_xy[1] - ey):
                            continue
                    hits.append((i, eid, (round(sx, 1), round(sy, 1))))
                    break
    return hits


def path_length_2d(waypoints_xyz):
    return sum(
        math.hypot(q[0] - p[0], q[1] - p[1])
        for p, q in zip(waypoints_xyz, waypoints_xyz[1:])
    )


class Detour3DNavigator:
    """Offline-mmap 3D Detour path planner and live stall re-planner."""

    def __init__(
        self,
        *,
        nav_exe=DEFAULT_NAV_EXE,
        mmaps_dir=DEFAULT_MMAPS_DIR,
        max_slope_deg=DEFAULT_MAX_SLOPE_DEG,
        bypass_cache_path=DEFAULT_BYPASS_CACHE,
        exclusions_path=DEFAULT_EXCLUSIONS_PATH,
        exclusions=None,
        query_fn=None,
    ):
        self.nav_exe = Path(nav_exe)
        self.mmaps_dir = Path(mmaps_dir)
        self.max_slope_deg = float(max_slope_deg)
        self.bypass_cache_path = Path(bypass_cache_path) if bypass_cache_path else None
        self.exclusions_path = Path(exclusions_path) if exclusions_path else None
        self._query_fn = query_fn
        self._z_cache = {}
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
        if self.bypass_cache_path and self.bypass_cache_path.is_file():
            try:
                data = json.loads(self.bypass_cache_path.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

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

    def estimate_ground_z(self, wx, wy, *, map_id=0, z_hints=(35.0, 20.0, 10.0, 45.0), thorough=False):
        """Snap `(wx, wy)` to its real `.mmap` terrain Z (cached on 5-yd grid)."""
        key = (int(map_id), int(round(wx / 5.0)), int(round(wy / 5.0)))
        if key in self._z_cache:
            return self._z_cache[key]
        offsets = ((4.0, 4.0), (-4.0, 4.0), (4.0, -4.0), (-4.0, -4.0)) if thorough else ((4.0, 4.0),)
        hints = (35.0, 20.0, 10.0, 45.0, 5.0, 60.0, 0.0) if thorough else z_hints
        for dx, dy in offsets:
            for zh in hints:
                wps = self.query_raw((wx, wy, zh), (wx + dx, wy + dy, zh), map_id=map_id)
                if wps:
                    z_val = float(wps[0][2])
                    self._z_cache[key] = z_val
                    return z_val
        self._z_cache[key] = None
        return None

    def _detour_around_exclusions(self, raw_path, *, map_id, slope_limit, exclusions=None):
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
                pts_3d = []
                for ax, ay in anchor_xy_list:
                    if not _point_clear(ax, ay):
                        return None
                    az = self.estimate_ground_z(ax, ay, map_id=map_id)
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
                clear_r = er + extra
                for sign in (1.0, -1.0):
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
        _depth=0,
        _max_depth=1,
    ):
        """Plan a slope-validated 3D Detour path from `start_xyz` to `goal_xyz`.

        `extra_exclusions` optionally appends temporary dynamic exclusion circles
        (e.g. active blocking-mob hazard zones) without mutating `self.exclusions`.

        Returns dict with keys: `ok`, `waypoints_world`, `max_slope_deg`, `length_yd`,
        `bypass_used`, `slope_ok`, `bad_edge_count`.
        """
        slope_limit = self.max_slope_deg if max_slope_deg is None else float(max_slope_deg)
        eff_exclusions = (
            list(self.exclusions) + list(extra_exclusions)
            if extra_exclusions
            else self.exclusions
        )
        eff_lateral_offsets = lateral_offsets
        if extra_exclusions and lateral_offsets == (90.0, 180.0, 300.0):
            eff_lateral_offsets = (55.0, 90.0, 140.0, 220.0)
        direct = self.query_raw(start_xyz, goal_xyz, map_id=map_id)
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
                simp = rdp_simplify_3d(direct, epsilon_yd=epsilon_yd)
                return {**best, 'waypoints_world': simp}

            # If direct path is low-slope and only clips .vmap trees/obstacles or dynamic hazards, weave smoothly around them first
            if best['exclusion_hits'] > 0 and best['max_slope_deg'] <= slope_limit:
                woven = self._detour_around_exclusions(
                    direct, map_id=map_id, slope_limit=slope_limit, exclusions=eff_exclusions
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
                        simp = rdp_simplify_3d(woven, epsilon_yd=epsilon_yd)
                        return {k: v for k, v in cand_w.items() if k != 'raw'} | {'waypoints_world': simp}
                    if (cand_w['exclusion_hits'], cand_w['max_slope_deg'], cand_w['length_yd']) < (best['exclusion_hits'], best['max_slope_deg'], best['length_yd']):
                        best = cand_w

        # Direct path either failed, crossed a steep cliff (> slope_limit up OR down),
        # or entered a forbidden tree/pit/bridge/dynamic-hazard exclusion zone:
        # search perpendicular bypass corridors around the first violation (or midpoint).
        dx = goal_xyz[0] - start_xyz[0]
        dy = goal_xyz[1] - start_xyz[1]
        dist_sg = math.hypot(dx, dy)
        if allow_lateral_bypass and dist_sg >= 20.0:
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
                for offset in eff_lateral_offsets:
                    for sign in (1.0, -1.0):
                        mx = pivot[0] + px * offset * sign
                        my = pivot[1] + py * offset * sign
                        mz = self.estimate_ground_z(mx, my, map_id=map_id)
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
        # If 1-level bypass reduced the steep edges to a single sub-segment, recursively refine it once.
        if (
            not best['slope_ok']
            and allow_lateral_bypass
            and _depth < _max_depth
            and isinstance(best.get('bypass_used'), (tuple, list))
            and len(best['bypass_used']) == 3
        ):
            bx, by, bz = best['bypass_used']
            p1 = self.plan_path_world(
                start_xyz, (bx, by, bz),
                map_id=map_id, max_slope_deg=slope_limit, epsilon_yd=epsilon_yd,
                allow_lateral_bypass=True, lateral_offsets=eff_lateral_offsets,
                extra_exclusions=extra_exclusions,
                _depth=_depth + 1, _max_depth=_max_depth,
            )
            p2 = self.plan_path_world(
                (bx, by, bz), goal_xyz,
                map_id=map_id, max_slope_deg=slope_limit, epsilon_yd=epsilon_yd,
                allow_lateral_bypass=True, lateral_offsets=eff_lateral_offsets,
                extra_exclusions=extra_exclusions,
                _depth=_depth + 1, _max_depth=_max_depth,
            )
            if p1.get('ok') and p2.get('ok'):
                merged = p1['waypoints_world'] + p2['waypoints_world'][1:]
                ms_m = max(p1['max_slope_deg'], p2['max_slope_deg'])
                eh_m = path_exclusion_hits(merged, map_id, eff_exclusions)
                if (len(eh_m), ms_m) < (best.get('exclusion_hits', 0), best['max_slope_deg']):
                    return dict(
                        ok=True,
                        waypoints_world=merged,
                        max_slope_deg=ms_m,
                        bad_edge_count=p1['bad_edge_count'] + p2['bad_edge_count'],
                        exclusion_hits=len(eh_m),
                        length_yd=round(path_length_2d(merged), 1),
                        bypass_used=best['bypass_used'],
                        slope_ok=(ms_m <= slope_limit and len(eh_m) == 0),
                    )
        # Final weave pass on whichever corridor won (direct or lateral bypass) so remaining exclusion clips are cleared
        if allow_lateral_bypass and best.get('exclusion_hits', 0) > 0 and best.get('raw'):
            woven = self._detour_around_exclusions(
                best['raw'], map_id=map_id, slope_limit=slope_limit, exclusions=eff_exclusions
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
        simp = rdp_simplify_3d(best['raw'], epsilon_yd=epsilon_yd)
        out = {k: v for k, v in best.items() if k != 'raw'}
        out['waypoints_world'] = simp
        return out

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
    ):
        """Plan a slope-validated 3D Detour route in normalized zone coordinates."""
        if zone_hash not in ZONE_WORLD_MAP_BOUNDS:
            return dict(ok=False, reason='unsupported_zone', waypoints_norm=[], waypoints_world=[])
        mid = zone_map_id(zone_hash)
        sx, sy = zone_norm_to_world(start_norm[0], start_norm[1], zone_hash)
        gx, gy = zone_norm_to_world(goal_norm[0], goal_norm[1], zone_hash)
        sz = self.estimate_ground_z(sx, sy, map_id=mid, thorough=True)
        gz = self.estimate_ground_z(gx, gy, map_id=mid, thorough=True)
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
        )
        res['waypoints_norm'] = [
            world_to_zone_norm(wx, wy, zone_hash)
            for wx, wy, _wz in res.get('waypoints_world', ())
        ]
        res['reason'] = 'ok' if res.get('ok') else 'no_path'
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
            if cached and cached.get('waypoints_norm'):
                return dict(
                    ok=True,
                    reason='cached_3d_bypass',
                    waypoints_norm=[tuple(p) for p in cached['waypoints_norm']],
                    max_slope_deg=cached.get('max_slope_deg', 0.0),
                    slope_ok=True,
                )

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
                    'waypoints_norm': [list(p) for p in out_wps],
                    'max_slope_deg': res['max_slope_deg'],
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
        gz = self.estimate_ground_z(gx, gy, map_id=mid, thorough=True)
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
                ez = self.estimate_ground_z(ex, ey, map_id=mid)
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
                    combined = rdp_simplify_3d(seg_out, epsilon_yd=epsilon_yd) + tail['waypoints_world'][1:]
                    total_len = path_length_2d(combined)
                    if best_escape is None or total_len < best_escape[0]:
                        best_escape = (total_len, max(ms_out, tail['max_slope_deg']), combined)
            if best_escape is not None:
                break

        if best_escape is not None:
            out_wps = [
                world_to_zone_norm(wx, wy, zone_hash)
                for wx, wy, _wz in best_escape[2][1:]
            ]
            if not extra_exclusions:
                self._learned[cache_key] = {
                    'waypoints_norm': [list(p) for p in out_wps],
                    'max_slope_deg': best_escape[1],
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
