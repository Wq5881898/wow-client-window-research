"""Offline hunting-ground density analysis (read-only) for Lv36-40 Alliance Frost Mage.

Parses the static AzerothCore `creature.sql` base dump (spawn coordinates) and joins the
pure-network template dumps (`world_creatures_map{0,1}.json`: level/rank/faction/type).
Outputs a per-zone and per-cluster density table; never touches the live server or client.
"""
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

SQL = Path(r'C:\Azerothcore\azerothcore-wotlk\data\sql\base\db_world\creature.sql')
PN = Path(r'C:\APP\opencode\project\wow pure network\data')
OUT = Path(__file__).resolve().parents[1] / '.cache' / 'desktop-check' / 'hunting_ground_analysis.json'

# Columns of `creature` (AzerothCore 3.3.5a): guid,id1,id2,id3,map,zoneId,areaId,spawnMask,phaseMask,
# equipment_id,x,y,z,o,spawntimesecs,wander_distance,currentwaypoint,curhealth,curmana,MovementType,...
ROW = re.compile(r'\((\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(\d+),(-?\d+),'
                 r'(-?[\d.]+),(-?[\d.]+),(-?[\d.]+),(-?[\d.]+),(\d+),(-?[\d.]+),')

# Candidate zones: (label, map, bbox x0,x1,y0,y1 in world coords). Bounding boxes are coarse and only
# used to bucket spawns when zoneId/areaId are not populated in the base dump.
ZONES = {
    'Dustwallow (map1)': (1, -4300.0, -2300.0, -4900.0, -2200.0),
    'Arathi Highlands (map0)': (0, -2400.0, -600.0, -2700.0, -300.0),
    'Stranglethorn North (map0)': (0, -13200.0, -11400.0, -800.0, 1400.0),
    'Stranglethorn South (map0)': (0, -14800.0, -11400.0, -3200.0, -800.0),
    'Hinterlands (map0)': (0, -500.0, 1500.0, -4800.0, -2300.0),
    'Badlands (map0)': (0, -7300.0, -5800.0, -3600.0, -2200.0),
    'Swamp of Sorrows (map0)': (0, -11200.0, -9600.0, -4400.0, -2400.0),
    'Desolace (map1)': (1, -2500.0, 600.0, -300.0, 2600.0),
    'Feralas (map1)': (1, -6000.0, -3000.0, 2200.0, 4400.0),
    'Tanaris (map1)': (1, -9000.0, -6000.0, -4600.0, -1000.0),
    'Alterac Mountains (map0)': (0, -600.0, 600.0, -1600.0, 600.0),
    'Wetlands (map0)': (0, -4500.0, -2400.0, -3500.0, -1000.0),
}


def load_templates():
    tpl = {}
    for m in (0, 1):
        for e in json.loads((PN / f'world_creatures_map{m}.json').read_text(encoding='utf-8')):
            tpl[int(e['entry'])] = e
    return tpl


def main():
    tpl = load_templates()
    rows = []
    with SQL.open(encoding='utf-8', errors='replace') as fh:
        for line in fh:
            if not line.startswith('('):
                continue
            for m in ROW.finditer(line):
                g = m.groups()
                rows.append(dict(
                    guid=int(g[0]), entry=int(g[1]), map=int(g[4]), zone=int(g[5]), area=int(g[6]),
                    x=float(g[10]), y=float(g[11]), z=float(g[12]),
                    respawn=int(g[14]), wander=float(g[15]),
                ))
    print('total creature rows parsed:', len(rows))
    print('zoneId populated rows:', sum(1 for r in rows if r['zone']))

    lvl_lo, lvl_hi = 36, 39
    result = {}
    for label, (mp, x0, x1, y0, y1) in ZONES.items():
        pts = []
        names = Counter()
        for r in rows:
            if r['map'] != mp or not (x0 <= r['x'] <= x1 and y0 <= r['y'] <= y1):
                continue
            t = tpl.get(r['entry'])
            if not t or int(t.get('rank', 0)) != 0:
                continue
            tmin, tmax = int(t['min']), int(t['max'])
            # target mob level must sit inside the policy window (35..39) and the zone must be reasonably hostile
            if not (tmax >= lvl_lo - 1 and tmin <= lvl_hi):
                continue
            if int(t.get('type', 0)) in (8, 11):  # critter / non-combat pet
                continue
            pts.append((r['x'], r['y'], r['respawn'], t['name'], tmin, tmax, int(t.get('faction', 0))))
            names[t['name']] += 1
        # best 120-yd-radius cluster by sliding window on 40-yd grid
        best = (0, None)
        if pts:
            cell = 40.0
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            gx0, gy0 = min(xs), min(ys)
            grid = defaultdict(list)
            for p in pts:
                grid[(int((p[0] - gx0) // cell), int((p[1] - gy0) // cell))].append(p)
            for (cx, cy) in list(grid.keys()):
                cxw = gx0 + (cx + 0.5) * cell
                cyw = gy0 + (cy + 0.5) * cell
                cnt = 0
                rs = 0.0
                for dx in range(-4, 5):
                    for dy in range(-4, 5):
                        for p in grid.get((cx + dx, cy + dy), ()):
                            if math.hypot(p[0] - cxw, p[1] - cyw) <= 150.0:
                                cnt += 1
                                rs += 1.0 / max(60, p[2])
                if cnt > best[0]:
                    best = (cnt, (round(cxw, 1), round(cyw, 1), round(rs * 3600, 1)))
        result[label] = dict(
            map=mp, eligible_spawns=len(pts),
            best_cluster_150yd_count=best[0],
            best_cluster_center_and_respawns_per_hour=best[1],
            top_mobs=names.most_common(6),
            median_respawn_s=(sorted(p[2] for p in pts)[len(pts) // 2] if pts else None),
        )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding='utf-8')
    print(f"{'zone':32s} {'elig':>5s} {'best150yd':>9s} {'resp/h':>7s} {'med_resp':>8s}  top_mobs")
    for label, r in sorted(result.items(), key=lambda kv: -kv[1]['best_cluster_150yd_count']):
        c = r['best_cluster_center_and_respawns_per_hour']
        print(f"{label:32s} {r['eligible_spawns']:5d} {r['best_cluster_150yd_count']:9d} "
              f"{(c[2] if c else 0):7.1f} {str(r['median_respawn_s']):>8s}  {r['top_mobs'][:3]}")


if __name__ == '__main__':
    sys.exit(main())
