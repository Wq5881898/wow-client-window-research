"""Offline hunting-ground efficiency model v2 (read-only static data; no server/client contact).

Adds creature HP (creature_classlevelstats x HealthModifier) and XP-per-HP so zones are ranked by
the metric that actually bounds a single-target Frost Mage grind: XP gained per unit of mob HP
to chew through, together with cluster density/respawn supply.
"""
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

BASE = Path(r'C:\Azerothcore\azerothcore-wotlk\data\sql\base\db_world')
OUT = Path(__file__).resolve().parents[1] / '.cache' / 'desktop-check' / 'hunting_ground_analysis_v2.json'
PLAYER_LVL = 38

ZONES = {
    'Dustwallow (map1)': (1, -4300.0, -2300.0, -4900.0, -2200.0),
    'Arathi Highlands (map0)': (0, -2400.0, -600.0, -2700.0, -300.0),
    'Stranglethorn North (map0)': (0, -13200.0, -11400.0, -800.0, 1400.0),
    'Stranglethorn South (map0)': (0, -14800.0, -11400.0, -3200.0, -800.0),
    'Badlands (map0)': (0, -7300.0, -5800.0, -3600.0, -2200.0),
    'Swamp of Sorrows (map0)': (0, -11200.0, -9600.0, -4400.0, -2400.0),
    'Desolace (map1)': (1, -2500.0, 600.0, -300.0, 2600.0),
    'Alterac Mountains (map0)': (0, -600.0, 600.0, -1600.0, 600.0),
}


def parse_tuple_line(line):
    """Parse one SQL VALUES tuple line into a python list (handles quoted strings and NULL)."""
    s = line.strip()
    if s.endswith(','):
        s = s[:-1]
    elif s.endswith(';'):
        s = s[:-1]
    if not (s.startswith('(') and s.endswith(')')):
        return None
    s = s[1:-1]
    out, cur, in_q, esc = [], [], False, False
    for ch in s:
        if in_q:
            if esc:
                cur.append(ch)
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == "'":
                in_q = False
            else:
                cur.append(ch)
        else:
            if ch == "'":
                in_q = True
            elif ch == ',':
                out.append(''.join(cur))
                cur = []
            else:
                cur.append(ch)
    out.append(''.join(cur))
    return out


def load_table(name):
    rows = []
    with (BASE / f'{name}.sql').open(encoding='utf-8', errors='replace') as fh:
        for line in fh:
            if line.startswith('('):
                r = parse_tuple_line(line)
                if r:
                    rows.append(r)
    return rows


def f(v, d=0.0):
    try:
        return float(v)
    except Exception:
        return d


def xp_for(mob_lvl, pl=PLAYER_LVL):
    base = 45 + 5 * mob_lvl
    if mob_lvl >= pl:
        return base * (1.0 + 0.05 * min(4, mob_lvl - pl))
    return base * max(0.0, 1.0 - (pl - mob_lvl) * 0.065)


def main():
    # creature_template column indexes (see CREATE TABLE): entry=0, name=6, minlevel=10, maxlevel=11, exp=12,
    # faction=13, npcflag=14, rank=20, unit_class=27, unit_flags=28, type=32, HealthModifier=44
    tpl = {}
    for r in load_table('creature_template'):
        try:
            tpl[int(r[0])] = dict(
                name=r[6], minl=int(r[10]), maxl=int(r[11]), exp=int(r[12]), faction=int(r[13]),
                npcflag=int(r[14]), rank=int(r[20]), uclass=int(r[27]), ctype=int(r[32]),
                hpmod=f(r[44], 1.0),
            )
        except Exception:
            continue
    stats = {}
    for r in load_table('creature_classlevelstats'):
        stats[(int(r[0]), int(r[1]))] = (f(r[2]), f(r[3]), f(r[4]))
    print('templates:', len(tpl), 'classlevelstats:', len(stats))

    spawns = []
    with (BASE / 'creature.sql').open(encoding='utf-8', errors='replace') as fh:
        for line in fh:
            if not line.startswith('('):
                continue
            r = parse_tuple_line(line)
            if not r or len(r) < 16:
                continue
            spawns.append(dict(entry=int(r[1]), map=int(r[4]), x=f(r[10]), y=f(r[11]), respawn=int(r[14]), wander=f(r[15])))
    print('spawns:', len(spawns))

    def mob_hp(t, lvl):
        k = (lvl, t['uclass'])
        if k not in stats:
            return None
        return stats[k][min(2, t['exp'])] * t['hpmod']

    results = {}
    for label, (mp, x0, x1, y0, y1) in ZONES.items():
        pts = []
        fac = Counter()
        for s in spawns:
            if s['map'] != mp or not (x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1):
                continue
            t = tpl.get(s['entry'])
            if not t or t['rank'] != 0 or t['npcflag'] != 0 or t['ctype'] in (8, 11, 10, 12):
                continue
            if not (t['minl'] >= PLAYER_LVL - 2 and t['maxl'] <= PLAYER_LVL + 2):
                continue
            lvl = (t['minl'] + t['maxl']) // 2
            hp = mob_hp(t, lvl)
            if not hp:
                continue
            pts.append((s['x'], s['y'], max(60, s['respawn']), t['name'], lvl, hp, xp_for(lvl), t['faction']))
            fac[t['faction']] += 1
        clusters = []
        if pts:
            cell = 40.0
            gx0 = min(p[0] for p in pts)
            gy0 = min(p[1] for p in pts)
            grid = defaultdict(list)
            for p in pts:
                grid[(int((p[0] - gx0) // cell), int((p[1] - gy0) // cell))].append(p)
            cands = []
            for (cx, cy) in grid:
                cxw, cyw = gx0 + (cx + 0.5) * cell, gy0 + (cy + 0.5) * cell
                inside = [p for dx in range(-4, 5) for dy in range(-4, 5) for p in grid.get((cx + dx, cy + dy), ())
                          if math.hypot(p[0] - cxw, p[1] - cyw) <= 150.0]
                if inside:
                    cands.append((len(inside), cxw, cyw, inside))
            cands.sort(key=lambda c: -c[0])
            chosen = []
            for cnt, cxw, cyw, inside in cands:
                if all(math.hypot(cxw - c[1], cyw - c[2]) > 350.0 for c in chosen):
                    chosen.append((cnt, cxw, cyw, inside))
                if len(chosen) >= 2:
                    break
            for cnt, cxw, cyw, inside in chosen:
                avg_hp = sum(p[5] for p in inside) / cnt
                avg_xp = sum(p[6] for p in inside) / cnt
                names = Counter(p[3] for p in inside).most_common(4)
                supply_h = sum(3600.0 / p[2] for p in inside)
                clusters.append(dict(
                    center=(round(cxw), round(cyw)), mobs=cnt, avg_hp=round(avg_hp), avg_xp=round(avg_xp),
                    xp_per_hp=round(avg_xp / avg_hp, 3), supply_per_hour=round(supply_h),
                    names=names,
                ))
        results[label] = dict(eligible=len(pts), top_factions=fac.most_common(5), clusters=clusters)

    OUT.write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    for label, r in sorted(results.items(), key=lambda kv: -max([c['mobs'] for c in kv[1]['clusters']] or [0])):
        print(f"\n== {label}: eligible(L36-40 ordinary)={r['eligible']} factions={r['top_factions']}")
        for c in r['clusters']:
            print(f"   center={c['center']} mobs150yd={c['mobs']} avgHP={c['avg_hp']} avgXP={c['avg_xp']} XP/HP={c['xp_per_hp']} supply/h={c['supply_per_hour']} {c['names']}")


if __name__ == '__main__':
    sys.exit(main())
