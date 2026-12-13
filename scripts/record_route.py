"""Pure read-only live trajectory recorder for capturing user-walked routes.

Zero keyboard/mouse input, zero input-mutex contention. Samples WowProbeLive's
bottom 7px telemetry strip at 4 Hz and records waypoints whenever the character
moves >= `--min-yards` (or changes zone), saving both zone-normalized `(pos_x, pos_y)`
and world `(X, Y)` coordinates for immediate reuse in `walk_route_guarded`.
"""
import argparse
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import lab_driver5 as d
from client_capture import grab_desktop
from wowclient.constants import ZONE_WORLD_MAP_BOUNDS, HASH_ZONE_STORMWIND
from wowclient.stormwind_mage_route import stormwind_world_xy
from wowclient.telemetry import decode_live_frame


def norm_to_world_xy(state):
    zh = state.get('zone_hash')
    if zh == HASH_ZONE_STORMWIND:
        return stormwind_world_xy(state)
    b = ZONE_WORLD_MAP_BOUNDS.get(zh)
    if not b:
        return None
    west, east, north, south = b
    wx = north + state['pos_y'] * (south - north)
    wy = west + state['pos_x'] * (east - west)
    return (wx, wy)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', required=True)
    ap.add_argument('--stop-file', default='')
    ap.add_argument('--duration', type=float, default=180.0)
    ap.add_argument('--min-yards', type=float, default=2.5)
    ap.add_argument('--interval', type=float, default=0.25)
    args = ap.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stop_path = Path(args.stop_file) if args.stop_file else None
    if stop_path and stop_path.exists():
        stop_path.unlink()

    points = []
    last_wxy = None
    last_zone = None
    last_norm = None
    t0 = time.monotonic()
    deadline = t0 + args.duration

    def flush():
        payload = {
            'elapsed_s': round(time.monotonic() - t0, 2),
            'count': len(points),
            'points': points,
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')

    flush()
    while time.monotonic() < deadline:
        if stop_path and stop_path.exists():
            break
        try:
            img = grab_desktop()
            st = decode_live_frame(img)
        except Exception:
            time.sleep(args.interval)
            continue
        if not st or st.get('dead'):
            time.sleep(args.interval)
            continue

        zh = st.get('zone_hash')
        norm = (round(float(st['pos_x']), 6), round(float(st['pos_y']), 6))
        wxy = norm_to_world_xy(st)
        should_add = False
        if not points or zh != last_zone:
            should_add = True
        elif wxy is not None and last_wxy is not None:
            if math.dist(wxy, last_wxy) >= args.min_yards:
                should_add = True
        elif last_norm is not None:
            if math.hypot(norm[0] - last_norm[0], norm[1] - last_norm[1]) >= 0.0012:
                should_add = True

        if should_add:
            entry = {
                'idx': len(points) + 1,
                't': round(time.monotonic() - t0, 2),
                'zone_hash': zh,
                'subzone_hash': st.get('subzone_hash'),
                'norm': list(norm),
                'world_xy': [round(wxy[0], 2), round(wxy[1], 2)] if wxy else None,
                'facing': round(float(st.get('facing', 0.0)), 4),
            }
            points.append(entry)
            last_wxy = wxy
            last_zone = zh
            last_norm = norm
            flush()
        time.sleep(args.interval)

    flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
