"""Client & CLI for the shared 3D Route Library / Path Planner service.

Zero third-party dependencies (standard library `urllib.request` + `json` only).

API overview (default `http://100.116.145.92:8817`, override via `WOW_ROUTE_LIBRARY_URL`):
  - `GET  /route-sources`            -> list supported `{source, map, map_id}` views
  - `GET  /route-library?<map>`      -> list saved routes `[{"name": ..., "data": ...}]`
  - `POST /route-library?<map>`      -> save `patrol-draft/v1` route (`200/400/409/503`)

Important operational note:
  Internal Tailscale / LAN endpoints bypass ambient `HTTP_PROXY`/`HTTPS_PROXY` by
  default (`bypass_proxy=True`) so a local desktop proxy never hijacks 100.x traffic.
"""
import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .constants import ZONE_WORLD_MAP_BOUNDS, world_to_zone_norm, zone_map_id
from .nav3d import (
    DEFAULT_EXCLUSIONS_PATH,
    DEFAULT_MAX_SLOPE_DEG,
    compute_max_uphill_slope,
    path_exclusion_hits,
    path_length_2d,
)

from .patrol_graph import (
    compute_route_timeout_s as _pg_compute_route_timeout_s,
    order_waypoints_by_edges as _pg_order_waypoints_by_edges,
)

DEFAULT_ROUTE_LIBRARY_URL = 'http://100.116.145.92:8817'
ROUTE_LIBRARY_URL_ENV = 'WOW_ROUTE_LIBRARY_URL'
ROUTE_SCHEMA_V1 = 'patrol-draft/v1'
DEFAULT_ROUTE_PLAN_V2_URL = 'http://100.116.145.92:8820'
ROUTE_PLAN_V2_URL_ENV = 'WOW_ROUTE_PLAN_V2_URL'
ROUTE_SCHEMA_V2 = 'route-plan/v2'
DEFAULT_TIMEOUT_S = 10.0


class RouteLibraryError(RuntimeError):
    """Base error for 3D Route Library client failures."""

    def __init__(self, message, *, status_code=None, body=None, url=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.url = url


class RouteValidationError(RouteLibraryError):
    """Raised on HTTP 400 or invalid route payload / geometry."""


class RouteAlreadyExistsError(RouteLibraryError):
    """Raised on HTTP 409 when saving an existing route with overwrite=False."""


class RouteServiceUnavailableError(RouteLibraryError):
    """Raised on HTTP 503 or network/transport failure."""


class RouteNotFoundError(RouteLibraryError):
    """Raised when a requested route name does not exist in the map group."""


def resolve_base_url(base_url=None):
    """Return normalized base URL (explicit arg > WOW_ROUTE_LIBRARY_URL > default)."""
    raw = base_url if base_url is not None else os.environ.get(ROUTE_LIBRARY_URL_ENV)
    url = (raw or DEFAULT_ROUTE_LIBRARY_URL).strip().rstrip('/')
    if not url:
        url = DEFAULT_ROUTE_LIBRARY_URL
    return url


def resolve_v2_base_url(base_url=None):
    """Return normalized route-plan/v2 base URL (explicit arg > WOW_ROUTE_PLAN_V2_URL > default)."""
    raw = base_url if base_url is not None else os.environ.get(ROUTE_PLAN_V2_URL_ENV)
    url = (raw or DEFAULT_ROUTE_PLAN_V2_URL).strip().rstrip('/')
    if not url:
        url = DEFAULT_ROUTE_PLAN_V2_URL
    return url


def _extract_error_detail(raw_body):
    if not raw_body:
        return ''
    try:
        parsed = json.loads(raw_body)
        if isinstance(parsed, dict):
            for key in ('error', 'message', 'detail', 'reason'):
                val = parsed.get(key)
                if val:
                    return str(val)
    except Exception:
        pass
    return raw_body.strip()[:300]


def _request_json(
    method,
    url,
    *,
    payload=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    headers = {'Accept': 'application/json'}
    data_bytes = None
    if payload is not None:
        data_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)

    if opener is not None:
        open_fn = opener.open
    elif bypass_proxy:
        open_fn = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    else:
        open_fn = urllib.request.urlopen

    try:
        with open_fn(req, timeout=float(timeout)) as resp:
            status = getattr(resp, 'status', None)
            if status is None and hasattr(resp, 'getcode'):
                status = resp.getcode()
            raw = resp.read().decode('utf-8')
    except urllib.error.HTTPError as exc:
        raw_body = ''
        try:
            raw_body = exc.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        detail = _extract_error_detail(raw_body)
        msg = f'Route library HTTP {exc.code} on {method} {url}'
        if detail:
            msg = f'{msg}: {detail}'
        if exc.code == 400:
            raise RouteValidationError(msg, status_code=400, body=raw_body, url=url) from exc
        if exc.code == 409:
            raise RouteAlreadyExistsError(msg, status_code=409, body=raw_body, url=url) from exc
        if exc.code == 503:
            raise RouteServiceUnavailableError(msg, status_code=503, body=raw_body, url=url) from exc
        raise RouteLibraryError(msg, status_code=exc.code, body=raw_body, url=url) from exc
    except urllib.error.URLError as exc:
        raise RouteServiceUnavailableError(
            f'Route library request failed on {method} {url}: {exc.reason}',
            status_code=None,
            body=str(exc.reason),
            url=url,
        ) from exc
    except OSError as exc:
        raise RouteServiceUnavailableError(
            f'Route library transport error on {method} {url}: {exc}',
            status_code=None,
            body=str(exc),
            url=url,
        ) from exc

    if not raw.strip():
        return {'ok': True, 'status': status or 200}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RouteLibraryError(
            f'Route library returned invalid JSON on {method} {url}: {exc}',
            status_code=status,
            body=raw[:300],
            url=url,
        ) from exc


def _route_library_url(base_url, map_group):
    mg = str(map_group or '').strip()
    if not mg:
        raise RouteValidationError('map_group must be a non-empty string')
    # Note: API requires `/route-library?<map>` directly (NOT `?map=<map>`).
    return f'{resolve_base_url(base_url)}/route-library?{urllib.parse.quote(mg, safe="")}'


def fetch_route_sources(
    base_url=None,
    *,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Query `GET /route-sources` and return the list of `{source, map, map_id}` entries."""
    url = f'{resolve_base_url(base_url)}/route-sources'
    resp = _request_json(
        'GET',
        url,
        timeout=timeout,
        opener=opener,
        bypass_proxy=bypass_proxy,
    )
    if isinstance(resp, dict) and isinstance(resp.get('sources'), list):
        return list(resp['sources'])
    if isinstance(resp, list):
        return list(resp)
    raise RouteLibraryError(
        f'Unexpected /route-sources response payload: {type(resp).__name__}',
        url=url,
    )


def resolve_route_source(sources, *, map_group=None, source=None):
    """Resolve a unique `{source, map, map_id}` entry from `/route-sources`.

    Multiple zones share the same `map_id` (0=Eastern Kingdoms, 1=Kalimdor), so
    selection intentionally requires `map_group` and/or `source` rather than `map_id`.
    """
    if isinstance(sources, dict) and isinstance(sources.get('sources'), list):
        entries = list(sources['sources'])
    else:
        entries = list(sources or ())

    mg = str(map_group).strip() if map_group is not None else None
    src = str(source).strip() if source is not None else None
    if not mg and not src:
        raise ValueError('At least one of map_group or source must be specified')

    if src:
        matches = [e for e in entries if e.get('source') == src]
        if not matches:
            available = sorted({str(e.get('source', '')) for e in entries if e.get('source')})
            raise ValueError(f'Unknown route source {src!r}; available: {available}')
        if mg:
            mg_matches = [e for e in matches if e.get('map') == mg]
            if not mg_matches:
                actual_maps = sorted({str(e.get('map', '')) for e in matches})
                raise ValueError(
                    f'Route source {src!r} belongs to map {actual_maps}, not {mg!r}'
                )
            matches = mg_matches
        return dict(matches[0])

    # Only map_group specified
    matches = [e for e in entries if e.get('map') == mg]
    if not matches:
        available = sorted({str(e.get('map', '')) for e in entries if e.get('map')})
        raise ValueError(f'Unknown map_group {mg!r}; available: {available}')
    if len(matches) == 1:
        return dict(matches[0])
    # Prefer canonical source whose name matches map_group (e.g. map='tanaris' -> source='tanaris')
    for entry in matches:
        if entry.get('source') == mg:
            return dict(entry)
    candidates = [e.get('source') for e in matches]
    raise ValueError(
        f'Ambiguous map_group {mg!r}; specify source explicitly from {candidates}'
    )


def list_routes(
    map_group,
    *,
    source=None,
    base_url=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Query `GET /route-library?<map>` and optionally filter by `data.source`."""
    url = _route_library_url(base_url, map_group)
    resp = _request_json(
        'GET',
        url,
        timeout=timeout,
        opener=opener,
        bypass_proxy=bypass_proxy,
    )
    if not isinstance(resp, list):
        raise RouteLibraryError(
            f'Unexpected /route-library response payload: {type(resp).__name__}',
            url=url,
        )
    if source is None:
        return list(resp)
    src = str(source).strip()
    return [
        item for item in resp
        if isinstance(item, dict)
        and isinstance(item.get('data'), dict)
        and item['data'].get('source') == src
    ]


def get_route(
    map_group,
    name,
    *,
    source=None,
    base_url=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Fetch a single saved route by exact `name` (returns None if not found)."""
    target_name = str(name or '')
    if not target_name:
        raise RouteValidationError('name must be a non-empty string')
    routes = list_routes(
        map_group,
        source=source,
        base_url=base_url,
        timeout=timeout,
        opener=opener,
        bypass_proxy=bypass_proxy,
    )
    for item in routes:
        if isinstance(item, dict) and item.get('name') == target_name:
            return item
    return None


def _plan_v2_url(base_url, map_group, name):
    mg = str(map_group or '').strip()
    if not mg:
        raise RouteValidationError('map_group must be a non-empty string')
    plan_name = str(name or '').strip()
    if not plan_name:
        raise RouteValidationError('name must be a non-empty string')
    return (
        f'{resolve_v2_base_url(base_url)}/api/v2/plans/'
        f'{urllib.parse.quote(mg, safe="")}/{urllib.parse.quote(plan_name, safe="")}'
    )


def get_plan_v2(
    map_group,
    name,
    *,
    base_url=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Fetch a `route-plan/v2` multi-route plan via `GET /api/v2/plans/{map}/{quote(name)}`."""
    url = _plan_v2_url(base_url, map_group, name)
    try:
        resp = _request_json(
            'GET',
            url,
            timeout=timeout,
            opener=opener,
            bypass_proxy=bypass_proxy,
        )
    except RouteLibraryError as exc:
        if exc.status_code == 404:
            raise RouteNotFoundError(
                f'Plan {name!r} not found in map group {map_group!r}',
                status_code=404,
                body=exc.body,
                url=url,
            ) from exc
        raise
    if not isinstance(resp, dict):
        raise RouteLibraryError(
            f'Unexpected /api/v2/plans response payload: {type(resp).__name__}',
            url=url,
        )
    data = resp.get('data') if isinstance(resp.get('data'), dict) else resp
    schema = data.get('schema')
    if schema != ROUTE_SCHEMA_V2 or not isinstance(data.get('routes'), list):
        raise RouteValidationError(
            f'Expected {ROUTE_SCHEMA_V2!r} payload with routes list, got schema={schema!r}',
            url=url,
        )
    return resp


def extract_v2_patrol_and_escape_paths(
    plan_or_data,
    *,
    patrol_name=None,
    patrol_id=None,
):
    """Parse a `route-plan/v2` plan (or its `data` dict) into patrol waypoints and `escape_paths`.

    Selects the target patrol route by `patrol_id` and/or `patrol_name` (or falls back to
    `data['default_patrol_id']`, then the first `type == 'patrol'` route), orders waypoints
    via its `edges` graph, and automatically extracts all `type == 'escape'` routes as
    normalized `escape_paths` (`[{'name': ..., 'waypoints_world': [[x, y, z], ...]}, ...]`).
    """
    if not isinstance(plan_or_data, dict):
        raise RouteValidationError('plan_or_data must be a dict')
    if isinstance(plan_or_data.get('data'), dict) and 'routes' in plan_or_data['data']:
        plan_name = plan_or_data.get('name')
        revision = plan_or_data.get('revision')
        data = plan_or_data['data']
    else:
        plan_name = plan_or_data.get('name')
        revision = plan_or_data.get('revision')
        data = plan_or_data

    schema = data.get('schema')
    routes = data.get('routes')
    if schema != ROUTE_SCHEMA_V2 or not isinstance(routes, list):
        raise RouteValidationError(
            f'Expected {ROUTE_SCHEMA_V2!r} payload with routes list, got schema={schema!r}'
        )

    patrol_routes = [r for r in routes if isinstance(r, dict) and r.get('type') == 'patrol']
    if not patrol_routes:
        raise RouteValidationError('route-plan/v2 contains no patrol routes')

    target_id = str(patrol_id).strip() if patrol_id is not None else None
    target_name = str(patrol_name).strip() if patrol_name is not None else None

    selected = None
    if target_id or target_name:
        for r in patrol_routes:
            id_ok = (not target_id) or (str(r.get('id') or '') == target_id)
            name_ok = (not target_name) or (str(r.get('name') or '') == target_name)
            if id_ok and name_ok:
                selected = r
                break
        if selected is None:
            available = [(r.get('id'), r.get('name')) for r in patrol_routes]
            raise RouteNotFoundError(
                f'Patrol route not found (patrol_id={target_id!r}, patrol_name={target_name!r}); '
                f'available={available}'
            )
    else:
        default_id = str(data.get('default_patrol_id') or '').strip()
        if default_id:
            for r in patrol_routes:
                if str(r.get('id') or '') == default_id:
                    selected = r
                    break
        if selected is None:
            selected = patrol_routes[0]

    patrol_wps = library_data_to_waypoints_world(selected)
    if not patrol_wps:
        raise RouteValidationError(
            f'Selected patrol route {selected.get("name")!r} contains no waypoints'
        )
    is_loop = detect_library_data_loop(selected)

    escape_paths = []
    esc_idx = 0
    for r in routes:
        if not isinstance(r, dict) or r.get('type') != 'escape':
            continue
        esc_idx += 1
        pts = library_data_to_waypoints_world(r)
        if len(pts) >= 2:
            ep_name = str(r.get('name') or r.get('id') or f'escape_path_{esc_idx}').strip() or f'escape_path_{esc_idx}'
            escape_paths.append({
                'name': ep_name,
                'waypoints_world': pts,
            })

    entry_paths = []
    ent_idx = 0
    for r in routes:
        if not isinstance(r, dict) or r.get('type') != 'entry':
            continue
        ent_idx += 1
        pts = library_data_to_waypoints_world(r)
        if len(pts) >= 2:
            en_name = str(r.get('name') or r.get('id') or f'entry_path_{ent_idx}').strip() or f'entry_path_{ent_idx}'
            entry_paths.append({
                'name': en_name,
                'waypoints_world': pts,
            })

    return {
        'schema': ROUTE_SCHEMA_V2,
        'plan_name': plan_name,
        'source': data.get('source'),
        'revision': revision,
        'patrol_id': selected.get('id'),
        'patrol_name': selected.get('name'),
        'loop': bool(is_loop),
        'waypoints_world': patrol_wps,
        'escape_paths': escape_paths,
        'entry_paths': entry_paths,
        'patrol_route': selected,
    }


def decimate_travel_waypoints(
    waypoints_xyz,
    *,
    rdp_epsilon_yd=1.8,
    target_spacing_yd=20.0,
    max_spacing_yd=25.0,
    min_spacing_yd=14.0,
    keep_turn_deg=18.0,
):
    """Decimate dense `route-plan/v2` travel waypoints to ~15-25 yd spacing.

    Strictly preserves the exact first and last `[x, y, z]` coordinates and sharp
    turning vertices while eliminating sub-5 yd micro-jitter from raw path dumps.
    """
    pts = [
        [round(float(p[0]), 4), round(float(p[1]), 4), round(float(p[2]), 4)]
        for p in _normalize_xyz_list(waypoints_xyz)
    ]
    if len(pts) <= 4:
        return pts

    def _dist2d(a, b):
        return math.hypot(b[0] - a[0], b[1] - a[1])

    def _rdp_indices(start_i, end_i):
        if end_i - start_i <= 1:
            return [start_i, end_i]
        ax, ay = pts[start_i][0], pts[start_i][1]
        bx, by = pts[end_i][0], pts[end_i][1]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        best_i = start_i
        best_d = -1.0
        for i in range(start_i + 1, end_i):
            px, py = pts[i][0], pts[i][1]
            if l2 < 1e-12:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > best_d:
                best_d = d
                best_i = i
        if best_d > float(rdp_epsilon_yd):
            left = _rdp_indices(start_i, best_i)
            right = _rdp_indices(best_i, end_i)
            return left[:-1] + right
        return [start_i, end_i]

    base_indices = _rdp_indices(0, len(pts) - 1)
    filled = [base_indices[0]]
    for nxt in base_indices[1:]:
        cur = filled[-1]
        while nxt - cur > 1 and _dist2d(pts[cur], pts[nxt]) > float(max_spacing_yd):
            best_k = min(
                range(cur + 1, nxt),
                key=lambda k: abs(_dist2d(pts[cur], pts[k]) - float(target_spacing_yd)),
            )
            if best_k <= cur:
                break
            filled.append(best_k)
            cur = best_k
        filled.append(nxt)

    cleaned = [filled[0]]
    for pos in range(1, len(filled) - 1):
        p0 = pts[cleaned[-1]]
        p1 = pts[filled[pos]]
        p2 = pts[filled[pos + 1]]
        d01 = _dist2d(p0, p1)
        d02 = _dist2d(p0, p2)
        v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
        v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
        n1, n2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if n1 > 1e-6 and n2 > 1e-6:
            cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (n1 * n2)))
            turn_deg = math.degrees(math.acos(cos_a))
        else:
            turn_deg = 0.0
        if d01 < float(min_spacing_yd) and d02 <= float(max_spacing_yd) and turn_deg < float(keep_turn_deg):
            continue
        cleaned.append(filled[pos])
    cleaned.append(filled[-1])
    return [pts[i] for i in cleaned]


def bake_v2_travel_plan(
    raw_entry,
    *,
    rdp_epsilon_yd=1.8,
    target_spacing_yd=20.0,
    max_spacing_yd=25.0,
    min_spacing_yd=14.0,
    keep_turn_deg=18.0,
    swim_step_yd=21.0,
):
    """Bake a raw `route-plan/v2` multi-leg travel dump into a versioned local route JSON.

    Decimates land legs to ~15-25 yd spacing (preserving exact start/end and key turns),
    retains full `water` crossing metadata (`mode='swim'`, `entry`, `exit`, `width`,
    `swim`, `peak`, `shore`, `note`, plus direct straight-line surface swim anchors),
    and preserves top-level `revision` and `source_sha256` provenance.
    """
    if not isinstance(raw_entry, dict) or not isinstance(raw_entry.get('data'), dict):
        raise RouteValidationError('raw_entry must be a route-plan/v2 dict with a "data" object')
    raw_data = raw_entry['data']
    if raw_data.get('schema') != ROUTE_SCHEMA_V2:
        raise RouteValidationError(f"expected schema {ROUTE_SCHEMA_V2!r}, got {raw_data.get('schema')!r}")

    baked_routes = []
    for route in raw_data.get('routes') or ():
        raw_wps = library_data_to_waypoints_world(route)
        dec_wps = decimate_travel_waypoints(
            raw_wps,
            rdp_epsilon_yd=rdp_epsilon_yd,
            target_spacing_yd=target_spacing_yd,
            max_spacing_yd=max_spacing_yd,
            min_spacing_yd=min_spacing_yd,
            keep_turn_deg=keep_turn_deg,
        )
        # Preserve exact raw first/last coordinates verbatim
        if raw_wps:
            dec_wps[0] = [float(v) for v in raw_wps[0]]
            dec_wps[-1] = [float(v) for v in raw_wps[-1]]
        baked_routes.append({
            'id': route.get('id'),
            'name': route.get('name'),
            'type': route.get('type', 'travel'),
            'loop': bool(route.get('loop', False)),
            'closingEdge': int(route.get('closingEdge', -1)),
            'raw_waypoint_count': len(raw_wps),
            'length_yd': round(path_length_2d(dec_wps), 2),
            'waypoints': [{'xyz': pt} for pt in dec_wps],
            'edges': build_sequential_edges(len(dec_wps), loop=False),
        })

    baked_water = None
    raw_water = raw_data.get('water')
    if isinstance(raw_water, dict):
        entry = [float(v) for v in raw_water['entry']]
        exit_pt = [float(v) for v in raw_water['exit']]
        span_yd = math.hypot(exit_pt[0] - entry[0], exit_pt[1] - entry[1])
        segs = max(1, int(round(span_yd / max(5.0, float(swim_step_yd)))))
        direct_swim = [
            [
                round(entry[0] + (exit_pt[0] - entry[0]) * (k / segs), 4),
                round(entry[1] + (exit_pt[1] - entry[1]) * (k / segs), 4),
                round(entry[2] + (exit_pt[2] - entry[2]) * (k / segs), 4),
            ]
            for k in range(segs + 1)
        ]
        direct_swim[0] = entry
        direct_swim[-1] = exit_pt
        baked_water = {
            k: v for k, v in raw_water.items() if k != 'chart'
        }
        baked_water['entry'] = entry
        baked_water['exit'] = exit_pt
        baked_water['direct_swim_waypoints'] = direct_swim
        baked_water['raw_chart_samples'] = len(raw_water.get('chart') or ())

    review = dict(raw_data.get('review') or {})
    source_sha256 = review.get('source_sha256')
    baked_data = {
        'schema': ROUTE_SCHEMA_V2,
        'source': raw_data.get('source'),
        'default_patrol_id': raw_data.get('default_patrol_id'),
        'routes': baked_routes,
        'itinerary': list(raw_data.get('itinerary') or ()),
        'review': review,
    }
    if baked_water is not None:
        baked_data['water'] = baked_water

    return {
        'name': raw_entry.get('name'),
        'revision': raw_entry.get('revision'),
        'source_sha256': source_sha256,
        'data': baked_data,
    }


def _normalize_xyz_list(waypoints_xyz):
    pts = []
    for idx, item in enumerate(waypoints_xyz or ()):
        raw = item.get('xyz') if isinstance(item, dict) else item
        if not isinstance(raw, (list, tuple)) or len(raw) != 3:
            raise RouteValidationError(
                f'Waypoint #{idx} must be a 3-element [x, y, z] coordinate, got {item!r}'
            )
        x, y, z = float(raw[0]), float(raw[1]), float(raw[2])
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            raise RouteValidationError(f'Waypoint #{idx} contains non-finite value: {raw!r}')
        pts.append([x, y, z])
    if not pts:
        raise RouteValidationError('waypoints_xyz must contain at least 1 waypoint')
    return pts


def library_data_to_escape_paths(data):
    """Extract and normalize optional `escape_paths` from library `data` or a local route dict.

    Supports both `patrol-draft/v1` (`escape_paths` list) and `route-plan/v2`
    (`routes` list with `type == 'escape'`).
    Returns a list of `{'name': str, 'waypoints_world': [[x, y, z], ...]}` dicts.
    Backwards-compatible: returns `[]` when `escape_paths` is absent or empty.
    """
    if isinstance(data, dict):
        v2_data = data.get('data') if isinstance(data.get('data'), dict) and data['data'].get('schema') == ROUTE_SCHEMA_V2 else data
        if (
            isinstance(v2_data, dict)
            and v2_data.get('schema') == ROUTE_SCHEMA_V2
            and isinstance(v2_data.get('routes'), list)
        ):
            out = []
            esc_idx = 0
            for r in v2_data['routes']:
                if not isinstance(r, dict) or r.get('type') != 'escape':
                    continue
                esc_idx += 1
                pts = library_data_to_waypoints_world(r)
                if len(pts) >= 2:
                    name = str(r.get('name') or r.get('id') or f'escape_path_{esc_idx}').strip() or f'escape_path_{esc_idx}'
                    out.append({'name': name, 'waypoints_world': pts})
            return out
    raw_list = data.get('escape_paths') if isinstance(data, dict) else data
    if not isinstance(raw_list, (list, tuple)) or not raw_list:
        return []
    out = []
    for idx, entry in enumerate(raw_list):
        if isinstance(entry, dict):
            name = str(entry.get('name') or f'escape_path_{idx + 1}').strip() or f'escape_path_{idx + 1}'
            raw_wps = entry.get('waypoints_world')
            if not raw_wps:
                raw_wps = entry.get('waypoints')
        elif isinstance(entry, (list, tuple)):
            name = f'escape_path_{idx + 1}'
            raw_wps = entry
        else:
            continue
        if not raw_wps:
            continue
        pts = _normalize_xyz_list(raw_wps)
        if len(pts) >= 2:
            out.append({
                'name': name,
                'waypoints_world': pts,
            })
    return out


def escape_paths_to_library_data(escape_paths):
    """Convert normalized/raw `escape_paths` into `patrol-draft/v1` library format."""
    norm = library_data_to_escape_paths(escape_paths)
    return [
        {
            'name': ep['name'],
            'waypoints': [{'xyz': list(p)} for p in ep['waypoints_world']],
        }
        for ep in norm
    ]


def build_sequential_edges(count, *, loop=True):
    """Build sequential edges `[[0,1], ..., [n-2,n-1]]` plus explicit `[n-1, 0]` if loop."""
    n = int(count)
    if n < 2:
        return []
    edges = [[i, i + 1] for i in range(n - 1)]
    if loop:
        edges.append([n - 1, 0])
    return edges


def _normalize_edges(edges, count, *, loop=True):
    n = int(count)
    if edges is None:
        return build_sequential_edges(n, loop=loop)
    norm = []
    for idx, edge in enumerate(edges):
        if not isinstance(edge, (list, tuple)) or len(edge) != 2:
            raise RouteValidationError(f'Edge #{idx} must be a 2-element [u, v] pair, got {edge!r}')
        u, v = int(edge[0]), int(edge[1])
        if u < 0 or u >= n or v < 0 or v >= n or u == v:
            raise RouteValidationError(
                f'Edge #{idx} [{u}, {v}] out of range for {n} waypoints'
            )
        norm.append([u, v])
    if loop and n >= 2 and norm:
        # If caller supplied an open sequential chain [[0,1],...,[n-2,n-1]], ensure explicit [n-1, 0]
        if norm == [[i, i + 1] for i in range(n - 1)]:
            norm.append([n - 1, 0])
    return norm


def save_route(
    map_group,
    name,
    waypoints_xyz,
    *,
    source,
    loop=True,
    edges=None,
    escape_paths=None,
    overwrite=False,
    base_url=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Save a `patrol-draft/v1` route via `POST /route-library?<map>`.

    Defaults to `overwrite=False` so existing routes are never silently overwritten
    (server returns HTTP 409 -> raises `RouteAlreadyExistsError`).
    """
    route_name = str(name or '').strip()
    if not route_name:
        raise RouteValidationError('name must be a non-empty string')
    src = str(source or '').strip()
    if not src:
        raise RouteValidationError('source must be a non-empty string')

    pts = _normalize_xyz_list(waypoints_xyz)
    norm_edges = _normalize_edges(edges, len(pts), loop=bool(loop))
    data_obj = {
        'schema': ROUTE_SCHEMA_V1,
        'source': src,
        'loop': bool(loop),
        'waypoints': [{'xyz': p} for p in pts],
        'edges': norm_edges,
    }
    lib_escape_paths = escape_paths_to_library_data(escape_paths)
    if lib_escape_paths:
        data_obj['escape_paths'] = lib_escape_paths
    payload = {
        'action': 'save',
        'name': route_name,
        'overwrite': bool(overwrite),
        'data': data_obj,
    }
    url = _route_library_url(base_url, map_group)
    return _request_json(
        'POST',
        url,
        payload=payload,
        timeout=timeout,
        opener=opener,
        bypass_proxy=bypass_proxy,
    )


def local_route_to_library_data(route_dict, *, source, loop=True):
    """Convert a local `routes/*.json` dict into `patrol-draft/v1` library `data`."""
    if not isinstance(route_dict, dict):
        raise RouteValidationError('route_dict must be a dict')
    src = str(source or '').strip()
    if not src:
        raise RouteValidationError('source must be a non-empty string')

    raw_wps = route_dict.get('waypoints_world')
    if not raw_wps and isinstance(route_dict.get('waypoints_annotated'), list):
        raw_wps = [w.get('world_xyz') for w in route_dict['waypoints_annotated'] if isinstance(w, dict)]
    pts = _normalize_xyz_list(raw_wps)
    out = {
        'schema': ROUTE_SCHEMA_V1,
        'source': src,
        'loop': bool(loop),
        'waypoints': [{'xyz': p} for p in pts],
        'edges': build_sequential_edges(len(pts), loop=bool(loop)),
    }
    lib_escape_paths = escape_paths_to_library_data(route_dict.get('escape_paths'))
    if lib_escape_paths:
        out['escape_paths'] = lib_escape_paths
    return out


def _traverse_edges(edges, n):
    """Order node indices according to `edges`.

    Handles both:
      1. Clean directed chains/cycles (including mid-segment inserted nodes whose
         indices appear at the end of `waypoints`).
      2. Mixed-orientation undirected chains/cycles produced when a user manually
         reconnects segments in the 3D editor (e.g. `[0, 1], [2, 1], [2, 3]`).

    Returns `(ordered_indices, closed_by_edges)`.
    """
    norm_edges = []
    referenced = set()
    for idx, edge in enumerate(edges):
        if not isinstance(edge, (list, tuple)) or len(edge) != 2:
            raise RouteValidationError(f'Edge #{idx} must be [u, v], got {edge!r}')
        u, v = int(edge[0]), int(edge[1])
        if u < 0 or u >= n or v < 0 or v >= n or u == v:
            raise RouteValidationError(f'Edge #{idx} [{u}, {v}] out of range for {n} waypoints')
        norm_edges.append((u, v))
        referenced.add(u)
        referenced.add(v)

    if not norm_edges:
        return list(range(n)), False

    # Pass 1: try strict directed path/cycle traversal
    out_adj = {}
    in_deg = {u: 0 for u in referenced}
    directed_simple = True
    for u, v in norm_edges:
        out_adj.setdefault(u, []).append(v)
        in_deg[v] = in_deg.get(v, 0) + 1
        if len(out_adj[u]) > 1 or in_deg[v] > 1:
            directed_simple = False

    if directed_simple:
        starts = sorted(u for u in referenced if in_deg.get(u, 0) == 0)
        if len(starts) == 1:
            start = starts[0]
        elif len(starts) == 0:
            start = 0 if 0 in referenced else min(referenced)
        else:
            start = None
        if start is not None:
            order = []
            visited = set()
            cur = start
            closed = False
            while cur is not None and cur not in visited:
                visited.add(cur)
                order.append(cur)
                nxts = out_adj.get(cur)
                if not nxts:
                    break
                nxt = nxts[0]
                if nxt == start and len(order) >= 2:
                    closed = True
                    break
                cur = nxt
            if len(order) == len(referenced):
                return order, closed

    # Pass 2: undirected simple path/cycle traversal (preserves directed orientation at start)
    undir = {u: [] for u in referenced}
    dir_out_map = {}
    for u, v in norm_edges:
        dir_out_map.setdefault(u, []).append(v)
        if v not in undir[u]:
            undir[u].append(v)
        if u not in undir[v]:
            undir[v].append(u)

    max_deg = max(len(nbrs) for nbrs in undir.values())
    if max_deg > 2:
        raise RouteValidationError(
            f'Edges graph has branching node(s) (max degree {max_deg}) and cannot be linearized'
        )

    endpoints = sorted(u for u, nbrs in undir.items() if len(nbrs) == 1)
    if len(endpoints) == 2:
        start = 0 if 0 in endpoints else endpoints[0]
    elif len(endpoints) == 0:
        start = 0 if 0 in referenced else min(referenced)
    else:
        raise RouteValidationError(
            f'Edges graph is disconnected or malformed ({len(endpoints)} degree-1 endpoints)'
        )

    order = [start]
    visited = {start}
    # Choose initial direction preferring an explicit directed outgoing edge from start
    first_candidates = [v for v in dir_out_map.get(start, ()) if v in undir[start]]
    cur = first_candidates[0] if first_candidates else undir[start][0]
    while cur not in visited:
        visited.add(cur)
        order.append(cur)
        next_candidates = [v for v in undir[cur] if v not in visited]
        if not next_candidates:
            break
        cur = next_candidates[0]

    if len(order) != len(referenced):
        raise RouteValidationError(
            f'Edges graph is disconnected: traversed {len(order)}/{len(referenced)} nodes'
        )
    closed = len(order) >= 2 and (start in undir[order[-1]])
    return order, closed


def detect_library_data_loop(data):
    """Return True if library `data` represents a closed loop (by flag or closing edge)."""
    if not isinstance(data, dict):
        return False
    if bool(data.get('loop')):
        return True
    raw_wps = data.get('waypoints') or []
    edges = data.get('edges') or []
    if len(raw_wps) >= 2 and edges:
        try:
            _order, closed = _traverse_edges(edges, len(raw_wps))
            return bool(closed)
        except RouteValidationError:
            return False
    return False


def library_data_to_waypoints_world(data):
    """Convert `patrol-draft/v1` `data` back to ordered `waypoints_world: [[x, y, z], ...]`."""
    if not isinstance(data, dict):
        raise RouteValidationError('data must be a dict')
    raw_wps = data.get('waypoints')
    if not raw_wps:
        return []
    pts = _normalize_xyz_list(raw_wps)
    edges = data.get('edges')
    if not edges:
        return pts
    order, _closed = _traverse_edges(edges, len(pts))
    return [pts[idx] for idx in order]


def order_atlas_waypoints_by_edges_with_loop(route_dict, *, allow_cycle=True, start_node=None):
    """Return ``(ordered_xyz, is_closed)`` for a `:8820` atlas-line route strictly by ``edges``.

    Delegates topology traversal to `patrol_graph.order_waypoints_by_edges` so both
    open transit lines (`is_closed=False`) and closed patrol loops (`is_closed=True`)
    share one strict, order-independent directed-graph loader.
    """
    if not isinstance(route_dict, dict):
        raise ValueError(f'Atlas route payload must be a dict, got {type(route_dict).__name__}')
    route = route_dict
    if 'waypoints' not in route:
        if isinstance(route.get('route'), dict) and 'waypoints' in route['route']:
            route = route['route']
        elif isinstance(route.get('data'), dict) and 'waypoints' in route['data']:
            route = route['data']

    raw_wps = route.get('waypoints')
    if not isinstance(raw_wps, (list, tuple)) or not raw_wps:
        raise ValueError('Atlas route missing non-empty waypoints list')
    try:
        pts = _normalize_xyz_list(raw_wps)
    except RouteValidationError as exc:
        raise ValueError(str(exc)) from exc

    effective_allow_cycle = bool(allow_cycle or route.get('loop') is True)
    return _pg_order_waypoints_by_edges(
        pts,
        route.get('edges'),
        allow_cycle=effective_allow_cycle,
        start_node=start_node,
    )


def order_atlas_waypoints_by_edges(route_dict, *, allow_cycle=False, start_node=None):
    """Return ordered ``[[x, y, z], ...]`` waypoints for a `:8820` atlas-line route strictly by ``edges``.

    NEVER blindly indexes the ``waypoints`` array order (the `:8820` editor appends
    mid-segment inserted vertices to the end of ``waypoints`` and links them via
    ``edges``, e.g. ``10->12->11->13`` and ``25->27->26->28``).

    Supports both open transit routes (`allow_cycle=False`, default) and closed patrol
    loops (`allow_cycle=True` or payload ``"loop": true``). Raises explicit ``ValueError``
    if ``edges`` are missing, out-of-range, branching, disconnected, leave orphan waypoints,
    or contain a forbidden cycle — never silently falls back to raw array order.
    """
    ordered, _is_closed = order_atlas_waypoints_by_edges_with_loop(
        route_dict,
        allow_cycle=allow_cycle,
        start_node=start_node,
    )
    return ordered


def compute_route_timeout_s(
    world_pts,
    run_speed_yd_s=7.0,
    multiplier=2.0,
    margin_s=60.0,
):
    """Compute overland route timeout: ``max(120.0, (total_yd / run_speed_yd_s) * multiplier + margin_s)``."""
    return _pg_compute_route_timeout_s(
        world_pts,
        run_speed_yd_s=run_speed_yd_s,
        multiplier=multiplier,
        margin_s=margin_s,
        min_timeout_s=120.0,
    )


def _dist_3d(a, b):
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _compute_max_displacement_yd(old_pts, new_pts):
    if not old_pts or not new_pts:
        return None
    if len(old_pts) == len(new_pts):
        return round(max(_dist_3d(a, b) for a, b in zip(old_pts, new_pts)), 2)
    fwd = max(min(_dist_3d(p, q) for q in old_pts) for p in new_pts)
    rev = max(min(_dist_3d(q, p) for p in new_pts) for q in old_pts)
    return round(max(fwd, rev), 2)


def _load_exclusions_file(exclusions_path):
    if not exclusions_path:
        return []
    p = Path(exclusions_path)
    raw = json.loads(p.read_text(encoding='utf-8'))
    if isinstance(raw, dict) and isinstance(raw.get('exclusions'), list):
        return list(raw['exclusions'])
    if isinstance(raw, list):
        return list(raw)
    raise RouteValidationError(f'Invalid exclusions file format: {p}')


def pull_route_to_local(
    map_group,
    name,
    local_path,
    *,
    exclusions_path=None,
    exclusions=None,
    validate_nav3d=True,
    max_slope_deg=DEFAULT_MAX_SLOPE_DEG,
    strict_validate=True,
    map_id=None,
    zone_hash=None,
    source=None,
    write=True,
    base_url=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Pull a user-edited route from the 3D route library and update a local route JSON.

    Preserves all existing business metadata (`zone_hash`, `target_mobs`,
    `safe_escape_anchor`, `level_range`, `mob_audit`, etc.), recomputes
    `waypoints_world`, `baked_waypoint_count`, `perimeter_yd`, `world_bbox`,
    `z_range` (and `waypoints_annotated` if present), and optionally runs offline
    bidirectional 3D slope + `.vmap` exclusion checks before writing back.
    """
    entry = get_route(
        map_group,
        name,
        source=source,
        base_url=base_url,
        timeout=timeout,
        opener=opener,
        bypass_proxy=bypass_proxy,
    )
    if entry is None:
        raise RouteNotFoundError(
            f'Route {name!r} not found in map group {map_group!r}'
            + (f' (source={source!r})' if source else '')
        )

    data = entry.get('data') or {}
    new_wps = library_data_to_waypoints_world(data)
    if not new_wps:
        raise RouteValidationError(f'Remote route {name!r} contains no waypoints')
    is_loop = detect_library_data_loop(data)

    out_path = Path(local_path)
    if out_path.is_file():
        route_doc = json.loads(out_path.read_text(encoding='utf-8'))
        if not isinstance(route_doc, dict):
            raise RouteValidationError(f'Local route file must contain a JSON object: {out_path}')
    else:
        route_doc = {
            'name': name,
        }

    old_wps = route_doc.get('waypoints_world') if isinstance(route_doc.get('waypoints_world'), list) else []
    old_count = len(old_wps)
    new_count = len(new_wps)
    max_disp_yd = _compute_max_displacement_yd(old_wps, new_wps)

    eff_zone_hash = zone_hash if zone_hash is not None else route_doc.get('zone_hash')
    if map_id is not None:
        eff_map_id = int(map_id)
    elif route_doc.get('map_id') is not None:
        eff_map_id = int(route_doc['map_id'])
    elif eff_zone_hash is not None:
        eff_map_id = int(zone_map_id(eff_zone_hash))
    else:
        eff_map_id = 0

    check_pts = list(new_wps) + ([new_wps[0]] if is_loop and len(new_wps) >= 2 else [])
    perimeter_yd = round(path_length_2d(check_pts), 1)
    xs = [p[0] for p in new_wps]
    ys = [p[1] for p in new_wps]
    zs = [p[2] for p in new_wps]
    world_bbox = [round(min(xs), 2), round(max(xs), 2), round(min(ys), 2), round(max(ys), 2)]
    z_range = [round(min(zs), 2), round(max(zs), 2)]

    validation = {
        'enabled': bool(validate_nav3d),
        'max_slope_limit_deg': float(max_slope_deg),
        'max_abs_slope_deg': None,
        'bad_slope_edges': [],
        'exclusion_hits': [],
        'exclusion_hit_count': 0,
        'ok': True,
    }
    if validate_nav3d:
        max_slope_obs, bad_edges = compute_max_uphill_slope(
            check_pts,
            max_slope_deg=float(max_slope_deg),
            min_horiz_yd=0.0,
            bidirectional=True,
        )
        default_table = {
            'tanaris': DEFAULT_EXCLUSIONS_PATH.with_name('tanaris_vmap_exclusions.json'),
            'dustwallow': DEFAULT_EXCLUSIONS_PATH,
        }.get(str(map_group).lower())
        try:
            eff_exclusions = (list(exclusions) if exclusions is not None
                              else _load_exclusions_file(exclusions_path or default_table))
        except (OSError, ValueError) as exc:
            raise RouteValidationError(f'Cannot load route exclusions: {exc}') from exc
        has_obstacle_table = any(int(e.get('map_id', -1)) == eff_map_id for e in eff_exclusions)
        if strict_validate and not has_obstacle_table:
            raise RouteValidationError(f'No obstacle table for {map_group!r}, map_id={eff_map_id}')
        excl_hits = path_exclusion_hits(check_pts, eff_map_id, eff_exclusions)
        validation.update(
            max_abs_slope_deg=max_slope_obs,
            bad_slope_edges=bad_edges,
            exclusion_hits=excl_hits,
            exclusion_hit_count=len(excl_hits),
            ok=(has_obstacle_table and not bad_edges and not excl_hits),
        )
        if strict_validate and not validation['ok']:
            raise RouteValidationError(
                f'3D nav validation failed for {name!r}: '
                f'max_slope={max_slope_obs} deg (bad_edges={len(bad_edges)}), '
                f'exclusion_hits={len(excl_hits)}'
            )

    # Update geometric fields while preserving all existing business metadata
    updated = dict(route_doc)
    updated.setdefault('name', name)
    if 'map_id' not in updated:
        updated['map_id'] = eff_map_id
    if eff_zone_hash is not None and 'zone_hash' not in updated:
        updated['zone_hash'] = eff_zone_hash

    remote_escape_paths = library_data_to_escape_paths(data)
    updated['waypoints_world'] = new_wps
    updated['baked_waypoint_count'] = new_count
    updated['perimeter_yd'] = perimeter_yd
    updated['world_bbox'] = world_bbox
    updated['z_range'] = z_range
    if remote_escape_paths:
        updated['escape_paths'] = remote_escape_paths
    if 'estimated_walk_only_min' in updated:
        updated['estimated_walk_only_min'] = round(perimeter_yd / (7.0 * 60.0), 1)
    if validate_nav3d:
        updated['max_abs_slope_deg'] = validation['max_abs_slope_deg']
        updated['poly_max_slope_deg'] = validation['max_abs_slope_deg']
        updated['exclusion_hits'] = validation['exclusion_hit_count']

    if 'waypoints_annotated' in updated and eff_zone_hash in ZONE_WORLD_MAP_BOUNDS:
        annotated = []
        for idx, pt in enumerate(new_wps):
            nx, ny = world_to_zone_norm(pt[0], pt[1], eff_zone_hash)
            annotated.append({
                'idx': idx,
                'world_xyz': pt,
                'norm_xy': [round(nx, 5), round(ny, 5)],
            })
        updated['waypoints_annotated'] = annotated

    updated['route_library'] = {
        'map': str(map_group),
        'source': data.get('source'),
        'name': str(name),
        'loop': bool(is_loop),
    }

    if write and validate_nav3d and validation['ok']:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(updated, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )

    diff = {
        'old_waypoint_count': old_count,
        'new_waypoint_count': new_count,
        'waypoint_count_delta': new_count - old_count,
        'max_displacement_yd': max_disp_yd,
        'perimeter_yd': perimeter_yd,
        'world_bbox': world_bbox,
        'z_range': z_range,
        'loop': bool(is_loop),
        'max_abs_slope_deg': validation['max_abs_slope_deg'],
        'exclusion_hit_count': validation['exclusion_hit_count'],
    }
    return {
        'ok': True,
        'written': bool(write and validate_nav3d and validation['ok']),
        'local_path': str(out_path),
        'map': str(map_group),
        'source': data.get('source'),
        'name': str(name),
        'validation_ok': bool(validation['ok']),
        'diff': diff,
        'validation': validation,
        'route': updated,
    }


def push_local_route(
    local_path,
    *,
    map_group,
    source,
    name=None,
    loop=True,
    overwrite=False,
    base_url=None,
    timeout=DEFAULT_TIMEOUT_S,
    opener=None,
    bypass_proxy=True,
):
    """Load a local `routes/*.json` file and push it to the 3D route library."""
    p = Path(local_path)
    route_doc = json.loads(p.read_text(encoding='utf-8'))
    if not isinstance(route_doc, dict):
        raise RouteValidationError(f'Local route file must contain a JSON object: {p}')
    route_name = str(name or route_doc.get('name') or p.stem).strip()
    lib_data = local_route_to_library_data(route_doc, source=source, loop=bool(loop))
    resp = save_route(
        map_group,
        route_name,
        [w['xyz'] for w in lib_data['waypoints']],
        source=lib_data['source'],
        loop=lib_data['loop'],
        edges=lib_data['edges'],
        escape_paths=lib_data.get('escape_paths'),
        overwrite=bool(overwrite),
        base_url=base_url,
        timeout=timeout,
        opener=opener,
        bypass_proxy=bypass_proxy,
    )
    return {
        'ok': True,
        'map': str(map_group),
        'source': lib_data['source'],
        'name': route_name,
        'loop': lib_data['loop'],
        'waypoint_count': len(lib_data['waypoints']),
        'edge_count': len(lib_data['edges']),
        'response': resp,
    }


def _build_arg_parser():
    parser = argparse.ArgumentParser(
        prog='python -m wowclient.route_library',
        description='3D Route Library client CLI (sources / list / push / pull).',
    )
    parser.add_argument(
        '--url',
        default=None,
        help=f'Route library base URL (default: env {ROUTE_LIBRARY_URL_ENV} or {DEFAULT_ROUTE_LIBRARY_URL})',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_src = sub.add_parser('sources', help='List supported map groups and views from /route-sources')
    p_src.add_argument('--map', dest='map_group', default=None, help='Optional filter by map group')

    p_list = sub.add_parser('list', help='List saved routes under a map group')
    p_list.add_argument('map_group', metavar='map', help='Map group name (e.g. tanaris)')
    p_list.add_argument('--source', default=None, help='Optional filter by data.source')

    p_push = sub.add_parser('push', help='Push a local routes/*.json file into the 3D route library')
    p_push.add_argument('local_json', help='Path to local route JSON file')
    p_push.add_argument('--map', dest='map_group', required=True, help='Map group name (e.g. tanaris)')
    p_push.add_argument('--source', required=True, help='View source name from /route-sources')
    p_push.add_argument('--name', default=None, help='Route name in library (default: JSON name / filename)')
    p_push.add_argument('--overwrite', action='store_true', help='Overwrite if route name already exists')
    p_push.add_argument('--no-loop', action='store_true', help='Save as open polyline instead of closed loop')

    p_pull = sub.add_parser('pull', help='Pull a route from the 3D route library into a local JSON file')
    p_pull.add_argument('map_group', metavar='map', help='Map group name (e.g. tanaris)')
    p_pull.add_argument('name', help='Exact route name to pull')
    p_pull.add_argument('--out', required=True, help='Output local route JSON path')
    p_pull.add_argument('--source', default=None, help='Optional filter by data.source')
    p_pull.add_argument('--exclusions', default=None, help='Optional .vmap exclusions JSON path')
    p_pull.add_argument('--no-validate', action='store_true', help='Inspect route without validating or writing it')
    p_pull.add_argument('--strict', action='store_true', help='Compatibility flag; validated writes are always strict')
    return parser


def main(argv=None):
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == 'sources':
            entries = fetch_route_sources(base_url=args.url)
            if args.map_group:
                entries = [e for e in entries if e.get('map') == args.map_group]
            print(json.dumps(entries, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'list':
            routes = list_routes(args.map_group, source=args.source, base_url=args.url)
            summary = [
                {
                    'name': r.get('name'),
                    'source': (r.get('data') or {}).get('source'),
                    'loop': detect_library_data_loop(r.get('data') or {}),
                    'waypoint_count': len((r.get('data') or {}).get('waypoints') or ()),
                    'edge_count': len((r.get('data') or {}).get('edges') or ()),
                }
                for r in routes
            ]
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'push':
            res = push_local_route(
                args.local_json,
                map_group=args.map_group,
                source=args.source,
                name=args.name,
                loop=not args.no_loop,
                overwrite=bool(args.overwrite),
                base_url=args.url,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == 'pull':
            res = pull_route_to_local(
                args.map_group,
                args.name,
                args.out,
                exclusions_path=args.exclusions,
                validate_nav3d=not args.no_validate,
                strict_validate=True,
                source=args.source,
                base_url=args.url,
            )
            out_summary = {k: v for k, v in res.items() if k != 'route'}
            print(json.dumps(out_summary, ensure_ascii=False, indent=2))
            return 0 if res.get('validation_ok', True) else 2
    except RouteLibraryError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
