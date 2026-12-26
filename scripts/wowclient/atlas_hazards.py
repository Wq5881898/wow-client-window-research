"""Asynchronous non-blocking Azeroth Atlas 2.2.0 ADD hazard reporter.

Zero third-party dependencies (standard library `urllib.request`, `json`, `threading`).

Official API:
  - Base URL: `http://100.116.145.92:8817` (override via `WOW_ATLAS_HAZARDS_URL`)
  - Endpoint: `POST /api/v2/hazards?<source>` (`Content-Type: application/json`)
  - Proxy bypass: always uses `urllib.request.ProxyHandler({})` so local desktop proxies
    never hijack internal Tailscale/LAN traffic.

Strict operational guarantees:
  - Always sends asynchronously on a `daemon=True` background thread; never blocks combat
    or patrol execution.
  - Per-attempt timeout is strictly capped at `<= 3.0s`, with at most 1 retry using the
    exact same `event_id` for server-side idempotency.
  - Optional angle fields (`move_o`, `o`) are omitted whenever unknown/None and are NEVER
    defaulted to `0.0`.
  - Any network/HTTP/serialization failure is silently swallowed and recorded in counters.
"""
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .constants import (
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_STORMWIND,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
    ZONE_WORLD_MAP_BOUNDS,
    zone_map_id,
    zone_norm_to_world,
)

DEFAULT_ATLAS_HAZARDS_URL = 'http://100.116.145.92:8817'
ATLAS_HAZARDS_URL_ENV = 'WOW_ATLAS_HAZARDS_URL'
DEFAULT_ADD_HAZARD_RADIUS = 10.0
MAX_TIMEOUT_S = 3.0
DEFAULT_TIMEOUT_S = 2.5

ZONE_HASH_TO_ATLAS_SOURCE = {
    HASH_ZONE_WESTERN_PLAGUELANDS: 'western-plaguelands',
    HASH_ZONE_TANARIS: 'tanaris',
    HASH_ZONE_DUSTWALLOW: 'dustwallow',
    HASH_ZONE_ELWYNN_FOREST: 'elwynn-forest',
    HASH_ZONE_WESTFALL: 'westfall',
    HASH_ZONE_DUSKWOOD: 'duskwood',
    HASH_ZONE_STRANGLETHORN: 'stranglethorn',
    HASH_ZONE_WETLANDS: 'wetlands',
    HASH_ZONE_STORMWIND: 'stormwind',
    HASH_ZONE_WINTERSPRING: 'winterspring',
}


def resolve_atlas_hazards_url(base_url=None):
    """Return normalized Azeroth Atlas 2.2.0 base URL (explicit > env > default :8817)."""
    raw = base_url if base_url is not None else os.environ.get(ATLAS_HAZARDS_URL_ENV)
    url = (raw or DEFAULT_ATLAS_HAZARDS_URL).strip().rstrip('/')
    if not url:
        url = DEFAULT_ATLAS_HAZARDS_URL
    return url


def resolve_atlas_source(zone_hash=None, source=None):
    """Resolve Azeroth Atlas map view `source` identifier (e.g. 'western-plaguelands')."""
    if source is not None:
        cleaned = str(source).strip()
        if cleaned:
            return cleaned
    if zone_hash is not None:
        return ZONE_HASH_TO_ATLAS_SOURCE.get(int(zone_hash))
    return None


def _finite_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def compute_move_heading_world(prev_world_xy, cur_world_xy, *, min_dist_yd=0.5):
    """Compute WoW movement heading (rad, CCW from North/+X) from two world XY points.

    Returns `None` when displacement is below `min_dist_yd` or inputs are invalid so
    callers never fabricate `0.0` for an unknown movement direction.
    """
    if not prev_world_xy or not cur_world_xy:
        return None
    if len(prev_world_xy) < 2 or len(cur_world_xy) < 2:
        return None
    px = _finite_float(prev_world_xy[0])
    py = _finite_float(prev_world_xy[1])
    cx = _finite_float(cur_world_xy[0])
    cy = _finite_float(cur_world_xy[1])
    if None in (px, py, cx, cy):
        return None
    dx = cx - px
    dy = cy - py
    if math.hypot(dx, dy) < float(min_dist_yd):
        return None
    return math.atan2(dy, dx) % math.tau


def infer_move_heading_from_trail(cur_world_xy, cleared_trail, zone_hash, *,
                                  min_dist_yd=0.5, max_dist_yd=45.0):
    """Infer recent player movement heading from `cleared_trail` points, or `None` if unknown."""
    if cleared_trail is None or zone_hash not in ZONE_WORLD_MAP_BOUNDS:
        return None
    pts = getattr(cleared_trail, 'points', None)
    if not pts:
        return None
    cx, cy = cur_world_xy
    for entry in reversed(pts):
        if not isinstance(entry, (tuple, list)) or len(entry) < 3:
            continue
        ex, ey, ez = entry[0], entry[1], entry[2]
        if ez != zone_hash:
            continue
        try:
            pwx, pwy = zone_norm_to_world(ex, ey, zone_hash)
        except Exception:
            continue
        dist = math.hypot(cx - pwx, cy - pwy)
        if dist < float(min_dist_yd):
            continue
        if dist > float(max_dist_yd):
            return None
        return math.atan2(cy - pwy, cx - pwx) % math.tau
    return None


def build_add_hazard_payload(*, source, map_id, xyz, event_id,
                             radius=DEFAULT_ADD_HAZARD_RADIUS,
                             move_o=None, o=None):
    """Build strict Azeroth Atlas 2.2.0 `POST /api/v2/hazards` JSON payload.

    `move_o` and `o` are omitted whenever `None` / non-finite — NEVER defaulted to `0.0`.
    """
    payload = {
        'kind': 'add',
        'source': str(source),
        'map_id': int(map_id),
        'xyz': [
            round(float(xyz[0]), 3),
            round(float(xyz[1]), 3),
            round(float(xyz[2]), 3),
        ],
        'radius': float(radius),
        'event_id': str(event_id),
    }
    mv = _finite_float(move_o)
    if mv is not None:
        payload['move_o'] = round(mv % math.tau, 6)
    facing = _finite_float(o)
    if facing is not None:
        payload['o'] = round(facing % math.tau, 6)
    return payload


def _build_direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class AtlasHazardReporter:
    """Thread-safe, non-blocking, idempotent ADD hazard reporter for Azeroth Atlas 2.2.0."""

    def __init__(self, *, run_id, source=None, zone_hash=None, map_id=None,
                 base_url=None, nav3d=None, radius=DEFAULT_ADD_HAZARD_RADIUS,
                 timeout_s=DEFAULT_TIMEOUT_S, max_retries=1, retry_delay_s=0.25,
                 dedup_window_s=20.0, dedup_radius_yd=18.0,
                 enabled=True, opener=None, clock=time.monotonic):
        self.run_id = str(run_id or f'run_{int(time.time())}')
        self.zone_hash = zone_hash
        self.source = resolve_atlas_source(zone_hash=zone_hash, source=source)
        self.map_id = (
            int(map_id)
            if map_id is not None
            else (zone_map_id(zone_hash) if zone_hash is not None else 0)
        )
        self.base_url = resolve_atlas_hazards_url(base_url)
        self.nav3d = nav3d
        self.radius = float(radius)
        self.timeout_s = min(MAX_TIMEOUT_S, max(0.1, float(timeout_s)))
        self.max_retries = max(0, min(1, int(max_retries)))
        self.retry_delay_s = max(0.0, float(retry_delay_s))
        self.dedup_window_s = max(0.0, float(dedup_window_s))
        self.dedup_radius_yd = max(0.0, float(dedup_radius_yd))
        self.enabled = bool(enabled)
        self._opener = opener
        self._clock = clock

        self._lock = threading.Lock()
        self._seq = 0
        self._seen_combat_keys = {}  # combat_key -> reported_mono
        self._recent_reports = []    # list of (reported_mono, wx, wy)
        self._active_threads = []
        self._stats = {
            'enabled': self.enabled,
            'base_url': self.base_url,
            'source': self.source,
            'enqueued': 0,
            'deduped': 0,
            'skipped': 0,
            'sent': 0,
            'succeeded': 0,
            'retried': 0,
            'failed': 0,
            'last_event_id': None,
            'last_status': None,
            'last_error': None,
        }

    def stats(self):
        with self._lock:
            return dict(self._stats)

    def wait_idle(self, timeout=3.0):
        """Wait for all spawned background threads (intended for unit tests)."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                threads = [t for t in self._active_threads if t.is_alive()]
                self._active_threads = threads
            if not threads:
                return True
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            threads[0].join(timeout=rem)

    def _estimate_z(self, wx, wy, map_id):
        nav = self.nav3d
        if nav is None:
            return 0.0
        try:
            cache = getattr(nav, '_z_cache', None)
            if isinstance(cache, dict):
                key = (int(map_id), int(round(wx / 5.0)), int(round(wy / 5.0)))
                cached = cache.get(key)
                if cached is not None:
                    val = _finite_float(cached)
                    if val is not None:
                        return val
            est_fn = getattr(nav, 'estimate_ground_z', None)
            if callable(est_fn):
                z_val = est_fn(wx, wy, map_id=int(map_id), thorough=False)
                val = _finite_float(z_val)
                if val is not None:
                    return val
        except Exception:
            pass
        return 0.0

    def _send_once(self, url, body_bytes):
        req = urllib.request.Request(
            url,
            data=body_bytes,
            method='POST',
            headers={
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
        )
        open_fn = self._opener if self._opener is not None else _build_direct_opener()
        with open_fn(req, timeout=self.timeout_s) as resp:
            status = getattr(resp, 'status', None)
            if status is None and hasattr(resp, 'getcode'):
                status = resp.getcode()
            resp.read()
            return int(status or 200)

    def _worker_send(self, *, event_id, source, map_id, wx, wy, wz,
                     move_o, facing_o):
        try:
            eff_z = _finite_float(wz)
            if eff_z is None:
                eff_z = self._estimate_z(wx, wy, map_id)
            payload = build_add_hazard_payload(
                source=source,
                map_id=map_id,
                xyz=(wx, wy, eff_z),
                event_id=event_id,
                radius=self.radius,
                move_o=move_o,
                o=facing_o,
            )
            body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            query = urllib.parse.quote(str(source), safe='-_')
            url = f'{self.base_url}/api/v2/hazards?{query}'

            last_err = None
            last_status = None
            for attempt in range(1 + self.max_retries):
                if attempt > 0:
                    with self._lock:
                        self._stats['retried'] += 1
                    if self.retry_delay_s > 0.0:
                        time.sleep(self.retry_delay_s)
                with self._lock:
                    self._stats['sent'] += 1
                try:
                    status = self._send_once(url, body)
                    last_status = status
                    if 200 <= status < 300:
                        with self._lock:
                            self._stats['succeeded'] += 1
                            self._stats['last_event_id'] = event_id
                            self._stats['last_status'] = status
                            self._stats['last_error'] = None
                        return
                    last_err = f'http_{status}'
                    # Retry only on 5xx / 429; 4xx validation errors will not succeed on retry.
                    if 400 <= status < 500 and status != 429:
                        break
                except urllib.error.HTTPError as exc:
                    last_status = int(getattr(exc, 'code', 0) or 0)
                    detail = ''
                    try:
                        raw = exc.read().decode('utf-8', 'replace').strip()
                        if raw:
                            detail = f':{raw[:160]}'
                    except Exception:
                        pass
                    last_err = f'http_{last_status}{detail}'
                    if 400 <= last_status < 500 and last_status != 429:
                        break
                except Exception as exc:
                    last_err = f'{type(exc).__name__}: {exc}'

            with self._lock:
                self._stats['failed'] += 1
                self._stats['last_event_id'] = event_id
                self._stats['last_status'] = last_status
                self._stats['last_error'] = last_err
        except Exception as exc:
            with self._lock:
                self._stats['failed'] += 1
                self._stats['last_event_id'] = event_id
                self._stats['last_error'] = f'{type(exc).__name__}: {exc}'

    def report_add(self, state, *, trigger='', combat_key=None,
                   source=None, zone_hash=None, map_id=None,
                   world_xyz=None, move_o=None, cleared_trail=None,
                   prev_state=None):
        """Enqueue a non-blocking ADD hazard report at the player's own world coordinates.

        Returns the assigned `event_id` string if enqueued, or `None` if disabled/skipped/deduped.
        """
        if not self.enabled:
            with self._lock:
                self._stats['skipped'] += 1
            return None

        st = state if isinstance(state, dict) else {}
        eff_zone = zone_hash if zone_hash is not None else (st.get('zone_hash') or self.zone_hash)
        eff_source = resolve_atlas_source(zone_hash=eff_zone, source=source or self.source)
        if not eff_source:
            with self._lock:
                self._stats['skipped'] += 1
            return None

        eff_map_id = (
            int(map_id)
            if map_id is not None
            else (
                zone_map_id(eff_zone)
                if eff_zone is not None and eff_zone in ZONE_WORLD_MAP_BOUNDS
                else (
                    self.map_id
                    if self.map_id is not None
                    else int(st['map_id'])
                    if st.get('map_id') is not None and not isinstance(st.get('map_id'), bool)
                    else 0
                )
            )
        )

        wz = None
        if world_xyz is not None and len(world_xyz) >= 2:
            wx = _finite_float(world_xyz[0])
            wy = _finite_float(world_xyz[1])
            if len(world_xyz) >= 3:
                wz = _finite_float(world_xyz[2])
        else:
            px = _finite_float(st.get('pos_x'))
            py = _finite_float(st.get('pos_y'))
            if px is None or py is None or eff_zone not in ZONE_WORLD_MAP_BOUNDS:
                with self._lock:
                    self._stats['skipped'] += 1
                return None
            wx, wy = zone_norm_to_world(px, py, eff_zone)

        if wx is None or wy is None:
            with self._lock:
                self._stats['skipped'] += 1
            return None

        # Determine optional facing `o` strictly from `state['facing']` (never fabricate 0.0).
        facing_o = _finite_float(st.get('facing')) if 'facing' in st else None

        # Determine optional movement heading `move_o` only when genuine displacement is known.
        eff_move_o = _finite_float(move_o)
        if eff_move_o is None and isinstance(prev_state, dict) and eff_zone in ZONE_WORLD_MAP_BOUNDS:
            ppx = _finite_float(prev_state.get('pos_x'))
            ppy = _finite_float(prev_state.get('pos_y'))
            if ppx is not None and ppy is not None:
                pwx, pwy = zone_norm_to_world(ppx, ppy, eff_zone)
                eff_move_o = compute_move_heading_world((pwx, pwy), (wx, wy))
        if eff_move_o is None and cleared_trail is not None:
            eff_move_o = infer_move_heading_from_trail((wx, wy), cleared_trail, eff_zone)

        now = float(self._clock())
        with self._lock:
            # Prune expired dedup state.
            cutoff = now - self.dedup_window_s
            self._recent_reports = [
                rec for rec in self._recent_reports if rec[0] >= cutoff
            ]
            if self._seen_combat_keys:
                self._seen_combat_keys = {
                    k: ts for k, ts in self._seen_combat_keys.items() if ts >= cutoff
                }
            if combat_key is not None and combat_key in self._seen_combat_keys:
                self._stats['deduped'] += 1
                return None
            for _ts, rwx, rwy in self._recent_reports:
                if math.hypot(wx - rwx, wy - rwy) <= self.dedup_radius_yd:
                    self._stats['deduped'] += 1
                    return None

            self._seq += 1
            event_id = f'{self.run_id}_add_{self._seq}'
            if combat_key is not None:
                self._seen_combat_keys[combat_key] = now
            self._recent_reports.append((now, wx, wy))
            self._stats['enqueued'] += 1
            self._stats['source'] = eff_source

            th = threading.Thread(
                target=self._worker_send,
                kwargs=dict(
                    event_id=event_id,
                    source=eff_source,
                    map_id=eff_map_id,
                    wx=wx,
                    wy=wy,
                    wz=wz,
                    move_o=eff_move_o,
                    facing_o=facing_o,
                ),
                name=f'atlas-hazard-{self._seq}',
                daemon=True,
            )
            self._active_threads = [t for t in self._active_threads if t.is_alive()]
            self._active_threads.append(th)
            th.start()
            return event_id
