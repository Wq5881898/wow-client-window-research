"""Print local VMAP collision proxies around the Sorrow Hill route (offline)."""
from functools import lru_cache
import json
import math
import struct
from pathlib import Path

from wowclient.nav3d import path_exclusion_hits

WPL_VMAP_BOX = (900, 1760, -2180, -1380)
# Flat ground curb frames confirmed walkable in live play (e.g., Duskwoodgraveframe.m2);
# tall blocking monuments (Tombstonemonument*), trees, stumps, fences, crypts remain active.
WPL_PASSABLE_MODEL_KEYWORDS = ('graveframe',)


@lru_cache(maxsize=16)
def _nearby_obstacles_cached(root_str, box, z_range=(55, 70)):
    root = Path(root_str)
    x0, x1, y0, y1 = box
    zmin, zmax = z_range
    tile_size = 533.33333
    half = 32 * tile_size
    seen = set()
    items = []
    for tx in range(int(32 - x1 / tile_size), int(32 - x0 / tile_size) + 1):
        for ty in range(int(32 - y1 / tile_size), int(32 - y0 / tile_size) + 1):
            data = (root / f'000_{ty:02d}_{tx:02d}.vmtile').read_bytes()
            if data[:8] != b'VMAP_4.8':
                raise ValueError('unexpected VMAP tile version')
            off = 12
            for _ in range(struct.unpack_from('<I', data, 8)[0]):
                flags, _, guid = struct.unpack_from('<IHI', data, off)
                off += 38
                bounds = struct.unpack_from('<6f', data, off) if flags & 4 else None
                off += 24 if bounds else 0
                size, = struct.unpack_from('<I', data, off)
                model = data[off + 4:off + 4 + size].decode(errors='replace')
                off += 8 + size
                if guid in seen or not bounds:
                    continue
                a, b, z0, d, e, z1 = bounds
                wx, wy = half - (a + d) / 2, half - (b + e) / 2
                if not (x0 <= wx <= x1 and y0 <= wy <= y1 and z1 >= zmin and z0 <= zmax):
                    continue
                seen.add(guid)
                low = model.lower()
                if any(word in low for word in WPL_PASSABLE_MODEL_KEYWORDS):
                    continue
                if not any(word in low for word in ('tree', 'stump', 'fence', 'grave', 'tomb', 'crypt', 'bridge', 'plague')):
                    continue
                items.append(dict(id=f'wpl_vmap_{guid}', map_id=0, wx=round(wx, 3), wy=round(wy, 3),
                                  radius_yd=round(math.hypot(d-a, e-b) / 2, 3), model=model))
    return tuple(items)


def nearby_obstacles(root, box, *, z_range=(55, 70)):
    for item in _nearby_obstacles_cached(str(Path(root)), tuple(box), tuple(z_range)):
        yield dict(item)


if __name__ == '__main__':
    root = Path(r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\vmaps')
    route_path = Path(__file__).parent / 'wowclient/routes/wpl_sorrowhill2_v1.json'
    route = json.loads(route_path.read_text(encoding='utf-8'))['waypoints_world']
    obstacles = list(nearby_obstacles(root, WPL_VMAP_BOX))
    print(json.dumps(dict(exclusions=obstacles, hits=path_exclusion_hits(route + route[:1], 0, obstacles)), indent=2))
