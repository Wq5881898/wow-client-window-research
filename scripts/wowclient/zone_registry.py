"""Data-driven Zone Registry loader (`zones_v2.json`) introduced in Stage R3.

Provides a single declarative source of truth for Alliance 1-60 zones so new
orchestrators (`Campaign`, `travel/overland.py`, `flight_graph.py`) never add
per-zone `if/else` branches into core engines.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path


_REGISTRY_PATH = Path(__file__).with_name('zones_v2.json')


@dataclass(frozen=True)
class ZoneSpec:
    key: str
    display_name: str
    zone_hash: int
    map_id: int
    level_min: int
    level_max: int
    bounds: tuple[float, float, float, float] | None
    map_height_yd: float
    xy_ratio: float
    atlas_source: str | None
    flight_master_key: str | None
    tier: str
    field_profile: str | None


_CACHE: dict[str, ZoneSpec] | None = None


def load_zone_registry(*, force_reload: bool = False) -> dict[str, ZoneSpec]:
    """Load and cache `zones_v2.json` as `{zone_key: ZoneSpec}`."""
    global _CACHE
    if _CACHE is not None and not force_reload:
        return dict(_CACHE)
    raw = json.loads(_REGISTRY_PATH.read_text(encoding='utf-8'))
    if raw.get('schema_version') != 2:
        raise ValueError(f"unsupported zones_v2 schema_version: {raw.get('schema_version')!r}")
    out: dict[str, ZoneSpec] = {}
    for key, item in (raw.get('zones') or {}).items():
        lo, hi = item['level_range']
        raw_bounds = item.get('bounds')
        out[key] = ZoneSpec(
            key=key,
            display_name=str(item['display_name']),
            zone_hash=int(item['zone_hash']),
            map_id=int(item['map_id']),
            level_min=int(lo),
            level_max=int(hi),
            bounds=tuple(float(v) for v in raw_bounds) if raw_bounds is not None else None,
            map_height_yd=float(item['map_height_yd']),
            xy_ratio=float(item['xy_ratio']),
            atlas_source=item.get('atlas_source'),
            flight_master_key=item.get('flight_master_key'),
            tier=str(item.get('tier', 'legacy_backport_pending')),
            field_profile=item.get('field_profile'),
        )
    _CACHE = out
    return dict(out)


def list_zones() -> tuple[ZoneSpec, ...]:
    """Return all registered zones ordered by starting level."""
    return tuple(sorted(load_zone_registry().values(), key=lambda z: (z.level_min, z.level_max, z.key)))


def get_zone_spec(key_or_hash) -> ZoneSpec:
    """Resolve a `ZoneSpec` by zone key string (case-insensitive) or integer `zone_hash`."""
    reg = load_zone_registry()
    if isinstance(key_or_hash, int) and not isinstance(key_or_hash, bool):
        for spec in reg.values():
            if spec.zone_hash == key_or_hash:
                return spec
        raise KeyError(f'unknown zone_hash {key_or_hash!r}')
    norm = str(key_or_hash or '').strip().lower()
    if norm in reg:
        return reg[norm]
    raise KeyError(f'unknown zone key {key_or_hash!r}; known: {sorted(reg)}')


def next_zone_for_level(level: int) -> ZoneSpec | None:
    """Return the primary Alliance grinding zone matching `level` (preferring modern profiles)."""
    lv = int(level)
    matches = [z for z in list_zones() if z.level_min <= lv <= z.level_max]
    if not matches:
        return None
    modern = [z for z in matches if z.tier == 'modern_field_session']
    return (modern or matches)[-1]
