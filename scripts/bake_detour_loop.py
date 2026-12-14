"""Offline Detour NavMesh polyline baker for WoW client patrol loops.

Queries AzerothCore's server-side `.mmap` 3D navigation mesh via `agent_wow_nav.exe`
(purely offline route planning — zero runtime memory reading) to expand coarse
grinding-zone anchors into tree-, rock-, and cliff-avoiding micro-waypoints, then
applies Ramer-Douglas-Peucker simplification (default 2.0 yd tolerance) to keep
every real obstacle bend without redundant collinear points.
"""
import json
import math
import subprocess
import sys
from pathlib import Path

DEFAULT_NAV_EXE = Path(r'C:\APP\opencode\project\wow pure network\.cache\agent-wow-nav-build\Release\agent_wow_nav.exe')
DEFAULT_MMAPS_DIR = Path(r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\mmaps')


def _point_line_dist_2d(pt, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    seg_len2 = dx * dx + dy * dy
    if seg_len2 <= 1e-9:
        return math.hypot(pt[0] - a[0], pt[1] - a[1])
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / seg_len2))
    proj_x = a[0] + t * dx
    proj_y = a[1] + t * dy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)


def rdp_simplify_2d(points, epsilon_yd=2.0):
    """Ramer-Douglas-Peucker simplification in world yards (preserves all obstacle bends)."""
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
        left = rdp_simplify_2d(points[:max_idx + 1], epsilon_yd)
        right = rdp_simplify_2d(points[max_idx:], epsilon_yd)
        return left[:-1] + right
    return [points[0], points[-1]]


def query_detour_segment(p1, p2, *, map_id=0, nav_exe=DEFAULT_NAV_EXE, mmaps_dir=DEFAULT_MMAPS_DIR):
    cmd = [
        str(nav_exe), str(mmaps_dir), str(int(map_id)),
        f'{p1[0]:.3f}', f'{p1[1]:.3f}', f'{p1[2]:.3f}',
        f'{p2[0]:.3f}', f'{p2[1]:.3f}', f'{p2[2]:.3f}',
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout.strip())
    if data.get('status') != 'PASS':
        raise RuntimeError(f'Detour failed {p1} -> {p2}: {data}')
    return data


def bake_closed_loop(anchors_xyz, *, map_id=0, epsilon_yd=2.0, min_spacing_yd=4.0,
                     nav_exe=DEFAULT_NAV_EXE, mmaps_dir=DEFAULT_MMAPS_DIR):
    """Expand a closed loop of `(x, y, z)` anchors through Detour NavMesh."""
    n = len(anchors_xyz)
    all_pts = []
    seg_reports = []
    for i in range(n):
        a = anchors_xyz[i]
        b = anchors_xyz[(i + 1) % n]
        data = query_detour_segment(a, b, map_id=map_id, nav_exe=nav_exe, mmaps_dir=mmaps_dir)
        raw_wps = [tuple(round(float(v), 2) for v in wp) for wp in data['waypoints']]
        simp = rdp_simplify_2d(raw_wps, epsilon_yd=epsilon_yd)
        # Measure max lateral deviation from straight line a->b (shows where trees/rocks were avoided)
        max_dev = max((_point_line_dist_2d(p, a, b) for p in raw_wps), default=0.0)
        seg_reports.append({
            'seg': f'{i}->{(i + 1) % n}',
            'raw_count': len(raw_wps),
            'simplified_count': len(simp),
            'max_deviation_yd': round(max_dev, 2),
        })
        for pt in simp[:-1]:
            if not all_pts or math.hypot(pt[0] - all_pts[-1][0], pt[1] - all_pts[-1][1]) >= min_spacing_yd:
                all_pts.append(pt)
    return all_pts, seg_reports


if __name__ == '__main__':
    STV_RAPTORS_ANCHORS = (
        (-12019.9, 147.2, 18.8),
        (-11978.1, 120.8, 11.7),
        (-11953.4, 151.7, 15.0),
        (-11976.5, 173.1, 16.0),
        (-12025.4, 209.9, 16.0),
        (-12048.7, 180.7, 16.0),
        (-12154.4, 153.5, 16.0),
        (-12180.8, 174.7, 16.0),
        (-12214.7, 153.5, 16.0),
        (-12184.9, 117.1, 16.0),
        (-12079.9, 146.8, 16.0),
    )
    baked, segs = bake_closed_loop(STV_RAPTORS_ANCHORS, map_id=0, epsilon_yd=1.8, min_spacing_yd=5.0)
    out_path = Path(__file__).resolve().parent / 'wowclient' / 'routes' / 'stv_gromgol_raptors_detour.json'
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'name': 'stv_gromgol_raptors_detour',
        'map_id': 0,
        'zone': 'Stranglethorn Vale',
        'anchor_count': len(STV_RAPTORS_ANCHORS),
        'baked_waypoint_count': len(baked),
        'segments': segs,
        'waypoints_world': [list(p) for p in baked],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Baked {len(STV_RAPTORS_ANCHORS)} anchors -> {len(baked)} tree-free NavMesh waypoints -> {out_path}')
    # Expanded STV 33-36 Super-Loop: West Raptors + North Elder Tigers + East Tigers + Mistvale Gorillas (40+ melee beasts)
    STV_RAPTORS_GORILLAS_ANCHORS = (
        # West Raptor Plateau (Lv35-36)
        (-12079.9, 146.8, 18.0),
        (-12154.4, 153.5, 18.3),
        (-12180.8, 174.7, 17.7),
        (-12214.7, 153.5, 16.7),
        (-12184.9, 148.0, 17.0),
        # North Elder Tiger Ridge (Lv34-35)
        (-12048.7, 180.7, 18.3),
        (-12025.4, 209.9, 15.5),
        (-11976.5, 173.1, 16.0),
        (-11953.4, 151.7, 21.6),
        (-11978.1, 120.8, 11.7),
        # East Tiger Corridor (33_35_stv_gromgol_east)
        (-11995.4, 53.3, 7.6),
        (-11985.5, -13.9, 16.1),
        (-11971.2, -79.0, 4.2),
        # Mistvale Gorilla Grove (11x Lv32-33 Gorillas!)
        (-11948.5, -118.5, 7.8),
        (-11924.1, -154.6, 12.8),
        (-11917.2, -206.5, 14.9),
        (-11884.7, -251.3, 17.0),
        (-11856.9, -158.5, 14.8),
        (-11881.3, -113.7, 21.6),
        # Return via East Tiger corridor back to West Raptor Plateau
        (-11971.2, -79.0, 4.2),
        (-11995.4, 53.3, 7.6),
        (-12019.9, 147.2, 18.8),
    )
    baked_sup, segs_sup = bake_closed_loop(STV_RAPTORS_GORILLAS_ANCHORS, map_id=0, epsilon_yd=2.2, min_spacing_yd=6.0)
    sup_path = Path(__file__).resolve().parent / 'wowclient' / 'routes' / 'stv_gromgol_raptors_gorillas_detour.json'
    sup_payload = {
        'name': 'stv_gromgol_raptors_gorillas_detour',
        'map_id': 0,
        'zone': 'Stranglethorn Vale',
        'anchor_count': len(STV_RAPTORS_GORILLAS_ANCHORS),
        'baked_waypoint_count': len(baked_sup),
        'segments': segs_sup,
        'waypoints_world': [list(p) for p in baked_sup],
    }
    sup_path.write_text(json.dumps(sup_payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Baked {len(STV_RAPTORS_GORILLAS_ANCHORS)} anchors -> {len(baked_sup)} tree-free Super-Loop waypoints -> {sup_path}')
    for s in segs_sup:
        if s['max_deviation_yd'] >= 3.0:
            print(f"  Super-Loop bend avoided on seg {s['seg']}: max_dev={s['max_deviation_yd']} yd ({s['raw_count']} -> {s['simplified_count']} pts)")

    # Lv35-37 High-XP Pure Raptor + Elder Tiger Loop (drops thick-HP Lv32-33 Gorillas, adds 7x NW Beach Raptors!)
    STV_35_37_NW_BEACH_ANCHORS = (
        # Plateau Raptors (Lv35-36)
        (-12079.9, 146.8, 17.6),
        (-12154.4, 153.5, 18.1),
        (-12180.8, 174.7, 17.3),
        (-12214.7, 153.5, 16.4),
        # NW Beach Raptors (7x Lv35-36 thin-HP Raptors, >=45yd from Lv38 Crocolisk)
        (-12205.0, 278.0, 3.5),
        (-12189.7, 268.2, 4.1),
        (-12168.5, 264.4, 2.9),
        (-12156.5, 255.5, 4.5),
        (-12124.7, 271.3, 2.8),
        # Climb smoothly back onto Plateau & North/NE Elder Tigers (Lv34-35)
        (-12048.7, 180.7, 18.0),
        (-12025.4, 209.9, 15.1),
        (-11976.5, 173.1, 15.6),
        (-11953.4, 151.7, 21.4),
        (-11978.1, 120.8, 11.4),
        (-11995.4, 53.3, 7.2),
        (-11985.5, -13.9, 15.8),
        (-11954.6, -45.8, 16.1),
        (-11947.7, 81.3, 15.7),
        (-12019.9, 147.2, 18.8),
    )
    baked_nw, segs_nw = bake_closed_loop(STV_35_37_NW_BEACH_ANCHORS, map_id=0, epsilon_yd=2.0, min_spacing_yd=6.0)
    nw_path = Path(__file__).resolve().parent / 'wowclient' / 'routes' / 'stv_35_37_raptors_nw_beach_detour.json'
    nw_payload = {
        'name': 'stv_35_37_raptors_nw_beach_detour',
        'map_id': 0,
        'zone': 'Stranglethorn Vale',
        'anchor_count': len(STV_35_37_NW_BEACH_ANCHORS),
        'baked_waypoint_count': len(baked_nw),
        'segments': segs_nw,
        'waypoints_world': [list(p) for p in baked_nw],
    }
    nw_path.write_text(json.dumps(nw_payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Baked {len(STV_35_37_NW_BEACH_ANCHORS)} anchors -> {len(baked_nw)} NW-Beach+Plateau Raptor/Tiger waypoints -> {nw_path}')
    for s in segs_nw:
        if s['max_deviation_yd'] >= 3.0:
            print(f"  NW-Beach bend avoided on seg {s['seg']}: max_dev={s['max_deviation_yd']} yd ({s['raw_count']} -> {s['simplified_count']} pts)")
