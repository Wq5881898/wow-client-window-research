"""Versioned field-route orchestration; UI and combat stay in shared primitives."""

from dataclasses import replace as dc_replace
import hashlib
import json
import math
import os
import time
from pathlib import Path

from client_live_state import name_hash

from .atlas_hazards import AtlasHazardReporter
from .cast_timer import CastTimer
from .combat import BlinkTracker, NovaTracker, _normalize_escape_paths_world
from .config import BotPolicyConfig, CombatKiteConfig, RestPolicyConfig, RetreatPolicyConfig
from .rotation_composer import deep_merge_dicts, resolve_combat_rotation_config
from .constants import (
    HASH_ZONE_DUSKWOOD, HASH_ZONE_DUSTWALLOW, HASH_ZONE_ELWYNN_FOREST, HASH_ZONE_STRANGLETHORN, HASH_ZONE_TANARIS, HASH_ZONE_WESTERN_PLAGUELANDS, HASH_ZONE_WESTFALL, HASH_ZONE_WETLANDS, HASH_ZONE_WINTERSPRING,
    load_live_action_bar_config, load_live_wand_finisher_config, parse_key_spec,
    reconcile_action_bar_with_live_known_spells,
    world_to_zone_norm, yards_to_norm_radius, zone_map_id, zone_norm_to_world, zone_xy_ratio,
)
from .nav3d import (
    DEFAULT_MMAPS_DIR, Detour3DNavigator, compute_max_uphill_slope, enforce_min_spacing_3d,
    path_exclusion_hits, path_length_2d, validate_execution_path,
)
from .navigation import ClearedTrail, heading_to, world_dist, xy
from .owner import has_active_or_pending_combat
from .parity_gate import validate_field_session_parity, validate_live_character_parity
from .patrol import (
    PatrolConfig, _segment_hits_exclusion_boxes, dynamic_hazards_to_nav3d_exclusions,
    load_strategic_exclusion_boxes, make_box_bounds, point_in_any_hazard, prune_dynamic_hazards, run_patrol,
)
from .receipts import TerminalState, classify_field_terminal_state
from .recovery import (
    ensure_safe_finish, guard_standby, is_under_attack, recover_corpse_and_revive,
    release_spirit_servo, walk_route_guarded,
)
from .route_library import extract_v2_patrol_and_escape_paths, library_data_to_escape_paths
from .targeting import TargetPolicy


ROUTES = Path(__file__).with_name('routes')
FIELD_PROFILES = ('elwynn-northshire-1-4', 'elwynn-fs', 'westfall-10-15', 'westfall-15-19', 'duskwood-18-21', 'duskwood-21-25', 'duskwood-28-30', 'duskwood-28-30-p28', 'duskwood-28-29',
                  'wetlands-greenbelt', 'wetlands-25-28', 'wetlands-28-31', 'stv-nesingwary-30-32', 'stv-nesingwary-32-34', 'stv-nesingwary-32-34-new', 'stv-nesingwary-34-36', 'stv-nesingwary-34-36-new', 'dustwallow-quagmire', 'dustwallow-36-38', 'dustwallow-39-41-ooze', 'tanaris-40-43', 'tanaris-40-43-loop2', 'tanaris-43-46', 'tanaris-47-49',
                  'wpl-sorrowhill2', 'wpl-sorrowhill3', 'wpl-sorrowhill-road', 'wpl-54-56',
                  'wpl-54-56-new2', 'winterspring-fs-1', 'winterspring-fs-58')
MAX_SLOPE = 44.0
MAX_APPROACH_HAZARD_WAITS = 3
MAX_APPROACH_VMAP_STEP_OUTS = 2
ROUTE_STALL_SAME_SPOT_YD = 2.5
ROUTE_STALL_EXCLUSION_TTL_S = 45.0
MAX_SAME_SPOT_ROUTE_STALLS = 3
UNSAFE_LEG_SAME_SPOT_YD = 2.5
MAX_SAME_SPOT_UNSAFE_LEGS = 3
GRAVEYARD_EXIT_RING_RADII_YD = (8.0, 14.0, 20.0, 26.0)
GRAVEYARD_EXIT_RING_ANGLES = 12
GRAVEYARD_EXIT_STANDOFF_YD = 30.0
HR028_DEATH_WINDOW_S = 900.0
HR028_MAX_DEATHS_IN_WINDOW = 2
DEFAULT_WOW_ADDON_DIR = Path(r'C:\Azerothcore\wowclient\WOW_3.3.5a\Interface\AddOns\WowProbeWotLK')
DEFAULT_REPO_ADDON_DIR = Path(__file__).resolve().parents[2] / 'probes' / 'WowProbeWotLK'
ADDON_SYNC_LUA_FILES = ('WowProbeLive.lua', 'WowProbeTown.lua')


def check_addon_lua_sync(
    *,
    repo_addon_dir=None,
    client_addon_dir=None,
    files=ADDON_SYNC_LUA_FILES,
):
    """Non-blocking read-only SHA-256 sync check between repo and WoW client AddOns Lua files."""
    repo_dir = Path(repo_addon_dir) if repo_addon_dir is not None else DEFAULT_REPO_ADDON_DIR
    if client_addon_dir is not None:
        client_dir = Path(client_addon_dir)
    else:
        env_dir = (os.environ.get('WOWCLIENT_ADDON_DIR') or '').strip()
        client_dir = Path(env_dir) if env_dir else DEFAULT_WOW_ADDON_DIR

    if not client_dir.is_dir():
        return dict(
            status='skipped',
            ok=True,
            warning_code=None,
            reason='client_addon_dir_not_found',
            client_dir=str(client_dir),
            repo_dir=str(repo_dir),
            warnings=[],
            files={},
        )

    warnings = []
    file_results = {}
    for fname in files:
        rp = repo_dir / fname
        cp = client_dir / fname
        r_sha = hashlib.sha256(rp.read_bytes()).hexdigest() if rp.is_file() else None
        c_sha = hashlib.sha256(cp.read_bytes()).hexdigest() if cp.is_file() else None
        matched = bool(r_sha and c_sha and r_sha == c_sha)
        file_results[fname] = dict(
            repo_sha256=r_sha,
            client_sha256=c_sha,
            matched=matched,
        )
        if not matched:
            warnings.append(dict(
                code='addon_lua_out_of_sync',
                file=fname,
                repo_sha256=r_sha,
                client_sha256=c_sha,
                message=(
                    f"AddOn Lua out of sync ({fname}): repo={r_sha or 'missing'} "
                    f"vs client={c_sha or 'missing'}"
                ),
            ))
    return dict(
        status=('warning' if warnings else 'ok'),
        ok=(len(warnings) == 0),
        warning_code=('addon_lua_out_of_sync' if warnings else None),
        client_dir=str(client_dir),
        repo_dir=str(repo_dir),
        warnings=warnings,
        files=file_results,
    )
HR028_MAX_HEALTH_DROP_RATIO = 0.18
DEFAULT_CHAR_BASELINES_PATH = Path(__file__).resolve().parents[2] / '.cache' / 'wowclient' / 'char_baselines.json'
_DEFAULT_BASELINE_STORE = object()


def _normalize_player_guid(player_guid):
    if player_guid is None or isinstance(player_guid, bool):
        return None
    if isinstance(player_guid, int):
        return f'0x{player_guid:016X}' if player_guid > 0 else None
    if not isinstance(player_guid, str):
        return None
    text = player_guid.strip()
    if not text or text in ('0', '0x0', '0x0000000000000000', 'None') or text.startswith('<'):
        return None
    return text


def load_char_baseline(player_guid, *, baseline_store_path=DEFAULT_CHAR_BASELINES_PATH):
    """Load persisted intact ``baseline_max_health`` for ``player_guid``; returns ``int`` or ``None``."""
    guid_key = _normalize_player_guid(player_guid)
    if not guid_key or baseline_store_path is None:
        return None
    try:
        path = Path(baseline_store_path)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        chars = data.get('characters') if isinstance(data, dict) else None
        entry = chars.get(guid_key) if isinstance(chars, dict) else None
        raw = entry.get('baseline_max_health') if isinstance(entry, dict) else entry
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 1:
            return int(raw)
    except Exception:
        return None
    return None


def save_char_baseline(player_guid, max_health, *, baseline_store_path=DEFAULT_CHAR_BASELINES_PATH, updated_at=None):
    """Persist intact ``baseline_max_health`` for ``player_guid``; gracefully ignores I/O failures."""
    guid_key = _normalize_player_guid(player_guid)
    if not guid_key or baseline_store_path is None:
        return False
    if not isinstance(max_health, (int, float)) or isinstance(max_health, bool) or int(max_health) <= 1:
        return False
    try:
        path = Path(baseline_store_path)
        data = {'schema_version': 1, 'characters': {}}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    data.update(loaded)
                    if not isinstance(data.get('characters'), dict):
                        data['characters'] = {}
            except Exception:
                pass
        existing = data['characters'].get(guid_key)
        entry = dict(existing) if isinstance(existing, dict) else {}
        entry['baseline_max_health'] = int(max_health)
        entry['updated_at'] = round(float(time.time() if updated_at is None else updated_at), 2)
        data['characters'][guid_key] = entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        return True
    except Exception:
        return False


def load_char_mail_level(
    player_guid,
    *,
    baseline_store_path=DEFAULT_CHAR_BASELINES_PATH,
    char_progress_path=None,
):
    """Load persisted ``last_mail_level`` (HR-035) for ``player_guid``; returns ``int`` or ``None``.

    Checks ``char_baselines.json`` and (when supplied) ``char_progress_v1.json``, returning
    the highest valid claimed milestone level without crashing on missing or corrupt files.
    """
    guid_key = _normalize_player_guid(player_guid)
    if not guid_key:
        return None
    found: list[int] = []
    if baseline_store_path is not None:
        try:
            path = Path(baseline_store_path)
            if path.is_file():
                data = json.loads(path.read_text(encoding='utf-8'))
                chars = data.get('characters') if isinstance(data, dict) else None
                entry = chars.get(guid_key) if isinstance(chars, dict) else None
                raw = entry.get('last_mail_level') if isinstance(entry, dict) else None
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 0:
                    found.append(int(raw))
        except Exception:
            pass
    if char_progress_path is not None:
        try:
            from .char_progress import CharacterProgressStore

            p_prog = Path(char_progress_path)
            if p_prog.is_file():
                bucket = CharacterProgressStore.load(p_prog).get(guid_key, create=False)
                raw = ((bucket or {}).get('milestones') or {}).get('last_mail_level')
                if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 0:
                    found.append(int(raw))
        except Exception:
            pass
    return max(found) if found else None


def save_char_mail_level(player_guid, mail_level, *, baseline_store_path=DEFAULT_CHAR_BASELINES_PATH, updated_at=None):
    """Persist claimed milestone ``last_mail_level`` (HR-035) for ``player_guid`` in ``char_baselines.json``.

    Preserves any existing fields (such as ``baseline_max_health``) and rejects mock/invalid
    GUIDs via ``_normalize_player_guid``.
    """
    guid_key = _normalize_player_guid(player_guid)
    if not guid_key or baseline_store_path is None:
        return False
    if not isinstance(mail_level, (int, float)) or isinstance(mail_level, bool) or int(mail_level) <= 0:
        return False
    try:
        path = Path(baseline_store_path)
        data = {'schema_version': 1, 'characters': {}}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    data.update(loaded)
                    if not isinstance(data.get('characters'), dict):
                        data['characters'] = {}
            except Exception:
                pass
        existing = data['characters'].get(guid_key)
        entry = dict(existing) if isinstance(existing, dict) else {}
        entry['last_mail_level'] = int(mail_level)
        entry['last_mail_updated_at'] = round(float(time.time() if updated_at is None else updated_at), 2)
        data['characters'][guid_key] = entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        return True
    except Exception:
        return False


def is_safe_live_exit_path(
    revive_world,
    path_pts_world,
    *,
    safe_anchor_world=None,
    patrol_world=None,
):
    """HR-030 directional safety check for a candidate post-revive ``escape_path``.

    Rejects any candidate path whose endpoint:
      - is strictly FURTHER from ``safe_anchor_world`` than ``revive_world``
        (when ``safe_anchor_world`` is provided); OR
      - moves strictly CLOSER to the ``patrol_world`` centroid than ``revive_world``
        (when ``patrol_world`` is provided and no safer-anchor improvement exists).
    """
    if not isinstance(revive_world, (list, tuple)) or len(revive_world) < 2:
        return False
    if not path_pts_world:
        return False
    end_pt = path_pts_world[-1]
    if not isinstance(end_pt, (list, tuple)) or len(end_pt) < 2:
        return False
    try:
        rx, ry = float(revive_world[0]), float(revive_world[1])
        ex, ey = float(end_pt[0]), float(end_pt[1])
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(rx) and math.isfinite(ry) and math.isfinite(ex) and math.isfinite(ey)):
        return False

    safer_anchor_improvement = False
    if isinstance(safe_anchor_world, (list, tuple)) and len(safe_anchor_world) >= 2:
        try:
            sx, sy = float(safe_anchor_world[0]), float(safe_anchor_world[1])
        except (TypeError, ValueError):
            sx = sy = float('nan')
        if math.isfinite(sx) and math.isfinite(sy):
            d_rev_safe = math.hypot(rx - sx, ry - sy)
            d_end_safe = math.hypot(ex - sx, ey - sy)
            if d_end_safe > d_rev_safe + 1e-6:
                return False
            if d_end_safe < d_rev_safe - 1e-6:
                safer_anchor_improvement = True

    if patrol_world and not safer_anchor_improvement:
        valid_patrol = []
        for pt in patrol_world:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                try:
                    px, py = float(pt[0]), float(pt[1])
                except (TypeError, ValueError):
                    continue
                if math.isfinite(px) and math.isfinite(py):
                    valid_patrol.append((px, py))
        if valid_patrol:
            cx = sum(p[0] for p in valid_patrol) / float(len(valid_patrol))
            cy = sum(p[1] for p in valid_patrol) / float(len(valid_patrol))
            d_rev_cent = math.hypot(rx - cx, ry - cy)
            d_end_cent = math.hypot(ex - cx, ey - cy)
            if d_end_cent < d_rev_cent - 1e-6:
                return False

    return True


class DurabilityDeathCircuitBreaker:
    """HR-028 durability / death-loop circuit breaker for field sessions.

    Trips with ``'death_loop_repair_required'`` when EITHER:
      - ``>= max_deaths_in_window`` (default 2) deaths occur within a rolling
        ``death_window_s`` (default 900s = 15 min) window; OR
      - ``max_health`` (observed on EITHER alive OR dead/ghost frames) drops by
        ``>= max_health_drop_ratio`` (default 18%) below the intact baseline
        ``max_health`` (explicit ``expected_max_health``, persisted per-character
        baseline, or first intact alive frame).
    """

    def __init__(
        self,
        *,
        death_window_s=HR028_DEATH_WINDOW_S,
        max_deaths_in_window=HR028_MAX_DEATHS_IN_WINDOW,
        max_health_drop_ratio=HR028_MAX_HEALTH_DROP_RATIO,
        expected_max_health=None,
        player_guid=None,
        baseline_store_path=_DEFAULT_BASELINE_STORE,
    ):
        self.death_window_s = max(1.0, float(death_window_s))
        self.max_deaths_in_window = max(1, int(max_deaths_in_window))
        self.max_health_drop_ratio = max(0.01, min(0.95, float(max_health_drop_ratio)))
        self.death_timestamps = []
        self.player_guid = _normalize_player_guid(player_guid)
        self.baseline_store_path = (
            DEFAULT_CHAR_BASELINES_PATH
            if baseline_store_path is _DEFAULT_BASELINE_STORE
            else (Path(baseline_store_path) if baseline_store_path is not None else None)
        )
        self.baseline_max_health = None
        self._persisted_max_health = None
        if isinstance(expected_max_health, (int, float)) and not isinstance(expected_max_health, bool) and int(expected_max_health) > 1:
            self.baseline_max_health = int(expected_max_health)
        elif self.player_guid is not None and self.baseline_store_path is not None:
            loaded = load_char_baseline(self.player_guid, baseline_store_path=self.baseline_store_path)
            if loaded is not None:
                self.baseline_max_health = loaded
                self._persisted_max_health = loaded
        self.last_max_health = None
        self.tripped_reason = None
        self.tripped_detail = None

    @property
    def tripped(self):
        return self.tripped_reason is not None

    def _bind_guid_and_load_baseline(self, state):
        if not isinstance(state, dict):
            return
        guid = _normalize_player_guid(state.get('player_guid'))
        if guid and self.player_guid is None:
            self.player_guid = guid
        if self.baseline_max_health is None and self.player_guid is not None and self.baseline_store_path is not None:
            loaded = load_char_baseline(self.player_guid, baseline_store_path=self.baseline_store_path)
            if loaded is not None:
                self.baseline_max_health = loaded
                self._persisted_max_health = loaded

    def _maybe_persist_baseline(self, now):
        if (
            self.player_guid is None
            or self.baseline_store_path is None
            or self.baseline_max_health is None
            or self._persisted_max_health == self.baseline_max_health
        ):
            return
        if save_char_baseline(
            self.player_guid,
            self.baseline_max_health,
            baseline_store_path=self.baseline_store_path,
            updated_at=now,
        ):
            self._persisted_max_health = self.baseline_max_health

    def observe_health(self, state, now=0.0):
        """Record an alive OR dead/ghost telemetry frame and check for gear-broken max_health drop."""
        if not isinstance(state, dict):
            return self.tripped_reason
        self._bind_guid_and_load_baseline(state)
        raw_max_hp = state.get('max_health')
        if not isinstance(raw_max_hp, (int, float)) or isinstance(raw_max_hp, bool):
            return self.tripped_reason
        cur_max_hp = int(raw_max_hp)
        if cur_max_hp <= 1:
            return self.tripped_reason
        self.last_max_health = cur_max_hp
        is_dead = bool(state.get('dead'))
        if self.baseline_max_health is None:
            if not is_dead:
                self.baseline_max_health = cur_max_hp
                self._maybe_persist_baseline(now)
            return self.tripped_reason
        drop_ratio = (self.baseline_max_health - cur_max_hp) / float(self.baseline_max_health)
        if drop_ratio >= self.max_health_drop_ratio:
            self.tripped_reason = 'death_loop_repair_required'
            self.tripped_detail = dict(
                trigger='max_health_drop',
                dead=is_dead,
                baseline_max_health=self.baseline_max_health,
                current_max_health=cur_max_hp,
                drop_pct=round(drop_ratio * 100.0, 2),
                threshold_pct=round(self.max_health_drop_ratio * 100.0, 1),
                at=round(float(now), 2),
            )
            return self.tripped_reason
        if not is_dead:
            if cur_max_hp > self.baseline_max_health:
                self.baseline_max_health = cur_max_hp
            self._maybe_persist_baseline(now)
        return self.tripped_reason

    def observe_alive_state(self, state, now):
        """Record an alive telemetry frame and check for gear-broken max_health drop."""
        if not isinstance(state, dict) or state.get('dead'):
            return self.tripped_reason
        return self.observe_health(state, now)

    def record_death(self, now):
        """Record a death timestamp and trip if rolling 15-min window hits limit."""
        ts = float(now)
        cutoff = ts - self.death_window_s
        self.death_timestamps = [t for t in self.death_timestamps if t >= cutoff]
        self.death_timestamps.append(ts)
        if len(self.death_timestamps) >= self.max_deaths_in_window:
            self.tripped_reason = 'death_loop_repair_required'
            self.tripped_detail = dict(
                trigger='death_loop_window',
                deaths_in_window=len(self.death_timestamps),
                max_deaths_in_window=self.max_deaths_in_window,
                window_s=self.death_window_s,
                death_timestamps=[round(t, 2) for t in self.death_timestamps],
                at=round(ts, 2),
            )
            return self.tripped_reason
        return self.tripped_reason

    def snapshot(self):
        return dict(
            tripped=self.tripped_reason is not None,
            reason=self.tripped_reason,
            detail=dict(self.tripped_detail) if isinstance(self.tripped_detail, dict) else None,
            player_guid=self.player_guid,
            baseline_max_health=self.baseline_max_health,
            last_max_health=self.last_max_health,
            recent_deaths=len(self.death_timestamps),
            death_window_s=self.death_window_s,
            max_deaths_in_window=self.max_deaths_in_window,
            max_health_drop_pct=round(self.max_health_drop_ratio * 100.0, 1),
        )


def _find_graveyard_exit_3d_path(
    start_norm,
    goal_norm,
    *,
    zone,
    nav,
    map_id=None,
    max_slope_deg=MAX_SLOPE,
    planned_leg_fn=None,
    segment_allowed_fn=None,
    exclusions=(),
    radii_yd=GRAVEYARD_EXIT_RING_RADII_YD,
    num_angles=GRAVEYARD_EXIT_RING_ANGLES,
    standoff_yd=GRAVEYARD_EXIT_STANDOFF_YD,
    budget_s=5.0,
    meta_out=None,
):
    """Sample concentric rings around a fenced graveyard ghost spawn to find a valid 3D path.

    Strictly honors HR-021 (ZERO silent 2D straight-line fallback):
      - Every candidate point on rings (radii 8, 14, 20, 26 yd x 12 angles) must have
        either a 3D Detour lead-in OR a terrain-verified low-slope Z lead-in
        (``estimate_ground_z`` + bidirectional ``compute_max_uphill_slope <= max_slope_deg``),
        AND a valid 3D Detour path from the ring exit point to within ``standoff_yd``
        (default 30 yd resurrect popup range) of the corpse.
    """
    if nav is None or not start_norm or not goal_norm:
        return (), 'no_graveyard_exit_3d_path'
    eff_map_id = zone_map_id(zone) if map_id is None else int(map_id)
    ratio = zone_xy_ratio(zone)
    eff_slope = float(max_slope_deg)
    start_w = zone_norm_to_world(*start_norm, zone)
    goal_w = zone_norm_to_world(*goal_norm, zone)
    if not (all(math.isfinite(v) for v in start_w) and all(math.isfinite(v) for v in goal_w)):
        return (), 'no_graveyard_exit_3d_path'

    tol_start = yards_to_norm_radius(2.5, zone)
    tol_goal_strict = yards_to_norm_radius(2.5, zone)
    tol_standoff = yards_to_norm_radius(float(standoff_yd), zone)
    dedup_tol = yards_to_norm_radius(1.5, zone)
    deadline_mono = time.monotonic() + max(0.5, float(budget_s))

    def _seg_ok(a_n, b_n):
        if segment_allowed_fn is None:
            return True
        return bool(segment_allowed_fn(a_n, b_n))

    def _query_nav_norm(a_n, b_n, *, end_tol):
        if not hasattr(nav, 'plan_path_norm'):
            return (), None
        try:
            res = nav.plan_path_norm(
                a_n,
                b_n,
                zone,
                max_slope_deg=eff_slope,
                epsilon_yd=2.0,
                allow_lateral_bypass=True,
                extra_exclusions=list(exclusions) if exclusions else None,
            )
        except TypeError:
            res = nav.plan_path_norm(a_n, b_n, zone, max_slope_deg=eff_slope)
        if not isinstance(res, dict):
            return (), None
        pts = executable_waypoints(res)
        wps_norm = res.get('waypoints_norm') or ()
        if (
            pts
            and wps_norm
            and world_dist(wps_norm[0], a_n, ratio) <= tol_start
            and world_dist(pts[-1], b_n, ratio) <= end_tol
            and all(_seg_ok(a, b) for a, b in zip((a_n,) + pts[:-1], pts))
        ):
            return tuple(pts), 'ok'
        return (), res.get('reason')

    def _plan_3d_tail(cand_n, cand_w):
        # Single 3D Detour query accepting either exact corpse arrival or <= 30 yd resurrect standoff.
        pts, tail_reason = _query_nav_norm(cand_n, goal_norm, end_tol=tol_standoff)
        if pts:
            return pts, 'detour3d_standoff'
        if planned_leg_fn is not None and not hasattr(nav, 'plan_path_norm'):
            pts, _ = planned_leg_fn(cand_n, goal_norm)
            if pts:
                return tuple(pts), 'planned_leg_direct'
        # Only try explicit 24 yd standoff point when direct query was blocked by corpse endpoint
        # (not when cand itself is disconnected from the target region).
        if tail_reason not in ('no_path', None):
            seg_d = math.hypot(goal_w[0] - cand_w[0], goal_w[1] - cand_w[1])
            if seg_d > 26.0 and 24.0 <= float(standoff_yd):
                ux = (cand_w[0] - goal_w[0]) / seg_d
                uy = (cand_w[1] - goal_w[1]) / seg_d
                so_norm = world_to_zone_norm(goal_w[0] + ux * 24.0, goal_w[1] + uy * 24.0, zone)
                so_pts, _ = _query_nav_norm(cand_n, so_norm, end_tol=tol_goal_strict)
                if so_pts and world_dist(so_pts[-1], goal_norm, ratio) <= tol_standoff:
                    return so_pts, 'detour3d_standoff_24yd'
        return (), None

    def _verify_lead_in(cand_n, cand_w, radius_yd):
        # Fast terrain-verified low-slope lead-in check (strictly requires finite ground Z at
        # every sample AND bidirectional slope <= max_slope_deg — zero silent 2D fallback).
        est_z = getattr(nav, 'estimate_ground_z', None)
        if callable(est_z) and _seg_ok(start_norm, cand_n):
            n_steps = max(3, int(math.ceil(float(radius_yd) / 4.0)) + 1)
            lead_xyz = []
            z_ok = True
            for si in range(n_steps):
                frac = si / float(n_steps - 1)
                px = start_w[0] + (cand_w[0] - start_w[0]) * frac
                py = start_w[1] + (cand_w[1] - start_w[1]) * frac
                try:
                    pz = est_z(px, py, map_id=eff_map_id)
                except TypeError:
                    pz = est_z(px, py)
                if pz is None or not math.isfinite(float(pz)):
                    z_ok = False
                    break
                lead_xyz.append((px, py, float(pz)))
            if z_ok:
                max_ang, bad_edges = compute_max_uphill_slope(
                    lead_xyz, max_slope_deg=eff_slope, bidirectional=True
                )
                if not bad_edges and max_ang <= eff_slope:
                    return (cand_n,), 'low_slope_z_lead_in'

        # Fallback to genuine 3D Detour lead-in when start IS on navmesh (e.g. winding gate).
        lpts, _ = _query_nav_norm(start_norm, cand_n, end_tol=tol_goal_strict)
        if lpts:
            return lpts, 'detour3d_lead_in'
        if planned_leg_fn is not None and not hasattr(nav, 'plan_path_norm'):
            lpts, _ = planned_leg_fn(start_norm, cand_n)
            if lpts:
                return tuple(lpts), 'detour3d_lead_in'
        return (), None

    base_angle = math.atan2(goal_w[1] - start_w[1], goal_w[0] - start_w[0])
    step_deg = 360.0 / max(1, int(num_angles))
    ordered_deg = [0.0]
    for k in range(1, int(num_angles)):
        if k % 2 == 1:
            d = ((k + 1) // 2) * step_deg
        else:
            d = -(k // 2) * step_deg
        if abs(d) <= 180.0 + 1e-6 and all(abs(((d - prev + 180.0) % 360.0) - 180.0) > 1e-3 for prev in ordered_deg):
            ordered_deg.append(d)

    for radius_yd in radii_yd:
        r = float(radius_yd)
        if r <= 0.0:
            continue
        for deg in ordered_deg:
            if time.monotonic() >= deadline_mono:
                return (), 'no_graveyard_exit_3d_path'
            theta = base_angle + math.radians(deg)
            cand_w = (start_w[0] + r * math.cos(theta), start_w[1] + r * math.sin(theta))
            cand_n = world_to_zone_norm(cand_w[0], cand_w[1], zone)
            if not _seg_ok(start_norm, cand_n):
                continue
            lead_pts, lead_kind = _verify_lead_in(cand_n, cand_w, r)
            if not lead_pts:
                continue
            tail_pts, tail_kind = _plan_3d_tail(cand_n, cand_w)
            if not tail_pts:
                continue
            combined = list(lead_pts)
            for pt in tail_pts:
                if not combined or world_dist(combined[-1], pt, ratio) > dedup_tol:
                    combined.append(pt)
            if not combined:
                continue
            if isinstance(meta_out, dict):
                meta_out.update(
                    radius_yd=round(r, 2),
                    angle_deg=round(deg, 1),
                    lead_kind=lead_kind,
                    tail_kind=tail_kind,
                    cand_world=[round(cand_w[0], 2), round(cand_w[1], 2)],
                    start_world=[round(start_w[0], 2), round(start_w[1], 2)],
                    goal_world=[round(goal_w[0], 2), round(goal_w[1], 2)],
                    waypoints_count=len(combined),
                )
            return tuple(combined), 'ok'

    return (), 'no_graveyard_exit_3d_path'


def min_spacing_executable_waypoints(start, points, zone, *, min_spacing_yd=4.0):
    """Apply the global 4-yd waypoint spacing rule (`nav3d.enforce_min_spacing_3d`) to an executable plan.

    Drops leading/interior points closer than `min_spacing_yd` to the previous kept point (counting the
    live `start`), so a planner snap vertex 1-3 yd from the player is never popped instantly and the leg
    that is actually executed (`start -> first kept point`) is the one that gets validated.
    """
    pts = tuple(points)
    if len(pts) <= 1:
        return pts
    world = [(*zone_norm_to_world(*start, zone)[:2], -1)]
    world += [(*zone_norm_to_world(*p, zone)[:2], i) for i, p in enumerate(pts)]
    kept = enforce_min_spacing_3d(world, min_spacing_yd=min_spacing_yd)
    return tuple(pts[int(w[2])] for w in kept if int(w[2]) >= 0)


def executable_waypoints(plan):
    """Strip the planner's start point only after both readiness flags pass."""
    if plan.get('ok') is not True or plan.get('slope_ok') is not True:
        return ()
    points = plan.get('waypoints_norm') or ()
    if len(points) < 2 or any(len(p) != 2 or not all(map(math.isfinite, p)) for p in points):
        return ()
    return tuple(map(tuple, points[1:]))


def _find_static_vmap_step_out_point(
    start_world,
    exclusions,
    map_id,
    *,
    zone,
    boxes,
    hazards,
    ratio,
    check_replan_fn,
    max_step_yd=8.0,
):
    """If `start_world` sits inside one or more static `.vmap` exclusion circles,
    find the shortest safe radial step-out point outside all static exclusions
    (with 0.5 yd clearance), outside `boxes` and active `hazards`, from which
    `check_replan_fn(cand_norm)` succeeds. Returns None if not inside any static
    exclusion or if no safe step-out candidate exists."""
    if not start_world or len(start_world) < 2 or not exclusions:
        return None
    sx, sy = float(start_world[0]), float(start_world[1])
    if not (math.isfinite(sx) and math.isfinite(sy)):
        return None
    max_step = float(max_step_yd)
    if max_step <= 0.0:
        return None
    safety_margin_yd = 0.5
    near_exclusions = []
    hits = []
    for idx_e, e in enumerate(exclusions):
        if int(e.get('map_id', -1)) != int(map_id):
            continue
        r = float(e.get('radius_yd', 0.0))
        if r <= 0.0:
            continue
        ex, ey = float(e['wx']), float(e['wy'])
        if not (math.isfinite(ex) and math.isfinite(ey)):
            continue
        d = math.hypot(sx - ex, sy - ey)
        if d <= r + max_step + safety_margin_yd + 1.0:
            entry = (idx_e, ex, ey, r, e.get('id', 'exclusion'), e)
            near_exclusions.append(entry)
            if d < r:
                hits.append((r - d, d, entry))
    if not hits:
        return None

    hits.sort(key=lambda item: (-item[0], item[1]))
    _, primary_d, (_, pex, pey, _, primary_id, _) = hits[0]
    base_angle = math.atan2(sy - pey, sx - pex) if primary_d > 1e-6 else 0.0
    hit_idx_set = {item[2][0] for item in hits}
    near_other_exclusions = [item[5] for item in near_exclusions if item[0] not in hit_idx_set]
    start_norm = world_to_zone_norm(sx, sy, zone)

    angles_deg = (0, 30, -30, 60, -60, 90, -90, 120, -120, 150, -150, 180)
    extras_yd = (1.5, 3.0)
    candidates = []
    for angle_order, deg in enumerate(angles_deg):
        theta = base_angle + math.radians(deg)
        ux, uy = math.cos(theta), math.sin(theta)
        exit_needed = 0.0
        for _, _, (_, hx, hy, hr, _, _) in hits:
            b = (sx - hx) * ux + (sy - hy) * uy
            dh2 = (sx - hx) ** 2 + (sy - hy) ** 2
            disc = max(0.0, b * b + hr * hr - dh2)
            s_exit = -b + math.sqrt(disc)
            if s_exit > exit_needed:
                exit_needed = s_exit
        for extra_order, extra_yd in enumerate(extras_yd):
            step_yd = exit_needed + extra_yd
            if step_yd <= 0.0 or step_yd > max_step:
                continue
            cx = sx + step_yd * ux
            cy = sy + step_yd * uy
            if any(
                math.hypot(cx - ex, cy - ey) < (r + safety_margin_yd)
                for _, ex, ey, r, _, _ in near_exclusions
            ):
                continue
            if near_other_exclusions and path_exclusion_hits([(sx, sy), (cx, cy)], map_id, near_other_exclusions):
                continue
            cand_norm = world_to_zone_norm(cx, cy, zone)
            if boxes and _segment_hits_exclusion_boxes(start_norm, cand_norm, boxes):
                continue
            if hazards and point_in_any_hazard(cand_norm, hazards, ratio):
                continue
            candidates.append((round(step_yd, 4), angle_order, extra_order, step_yd, deg, extra_yd, (cx, cy), cand_norm))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    for _, _, _, step_yd, deg, extra_yd, (cx, cy), cand_norm in candidates:
        if check_replan_fn is None or check_replan_fn(cand_norm):
            return dict(
                cand_norm=cand_norm,
                cand_world=[round(cx, 3), round(cy, 3)],
                start_world=[round(sx, 3), round(sy, 3)],
                exclusion_id=primary_id,
                hit_exclusion_ids=[item[2][4] for item in hits],
                hit_exclusion_indices=sorted(hit_idx_set),
                step_yd=round(step_yd, 3),
                offset_deg=deg,
                extra_yd=extra_yd,
            )
    return None


def _find_exclusion_box_step_out_point(
    start_norm,
    boxes,
    *,
    zone,
    ratio,
    exclusions,
    map_id,
    hazards,
    nav,
    max_slope_deg=MAX_SLOPE,
    extra_exclusions=(),
    check_replan_fn=None,
    nearest_goal_norm=None,
    max_penetration_yd=18.0,
    max_step_yd=24.0,
):
    """If `start_norm` drifted inside the edge of a danger exclusion box (or overlapping
    multi-box strategic circle-cover octagon, e.g. Broken Pillar perimeter), find a
    3D-Detour-verified shortest outward step-out point strictly outside ALL `boxes` and
    ALL static `exclusions` (without crossing any other exclusion box/circle or steep slope)
    from which normal loop rejoin succeeds. Refuses deep interior positions (`> max_penetration_yd`).
    """
    if not start_norm or len(start_norm) < 2 or not boxes:
        return None
    sx, sy = float(start_norm[0]), float(start_norm[1])
    if not (math.isfinite(sx) and math.isfinite(sy)):
        return None
    hit_indices = [
        idx_b for idx_b, (bx0, bx1, by0, by1) in enumerate(boxes)
        if bx0 <= sx <= bx1 and by0 <= sy <= by1
    ]
    if not hit_indices:
        return None
    hit_set = set(hit_indices)
    other_boxes = tuple(b for i, b in enumerate(boxes) if i not in hit_set)
    yd1 = max(1e-7, yards_to_norm_radius(1.0, zone))
    start_w = zone_norm_to_world(sx, sy, zone)

    base_ex = list(exclusions or ())
    extra_ex = list(extra_exclusions or ())
    all_ex = base_ex + extra_ex
    start_hit_ex_indices = set()
    start_hit_ex_entries = []
    for idx_e, e in enumerate(base_ex):
        if int(e.get('map_id', -1)) != int(map_id):
            continue
        r_e = float(e.get('radius_yd', 0.0))
        if r_e <= 0.0:
            continue
        ex_w, ey_w = float(e['wx']), float(e['wy'])
        if not (math.isfinite(ex_w) and math.isfinite(ey_w)):
            continue
        d_e = math.hypot(start_w[0] - ex_w, start_w[1] - ey_w)
        if d_e < r_e:
            start_hit_ex_indices.add(idx_e)
            start_hit_ex_entries.append((r_e - d_e, d_e, ex_w, ey_w, r_e, e.get('id', 'exclusion')))
    other_base_ex = (
        [e for idx_e, e in enumerate(base_ex) if idx_e not in start_hit_ex_indices]
        if start_hit_ex_indices
        else base_ex
    )
    other_all_ex = other_base_ex + extra_ex

    raw_candidates = []

    def _consider_candidate(pen_yd, step_yd, cand_pt):
        if pen_yd > float(max_penetration_yd):
            return
        if step_yd <= 0.1 or step_yd > float(max_step_yd):
            return
        if _segment_hits_exclusion_boxes(cand_pt, cand_pt, boxes):
            return
        if other_boxes and _segment_hits_exclusion_boxes(start_norm, cand_pt, other_boxes):
            return
        cand_w = zone_norm_to_world(*cand_pt, zone)
        if all_ex and path_exclusion_hits([cand_w, cand_w], map_id, all_ex):
            return
        if other_all_ex and path_exclusion_hits([start_w, cand_w], map_id, other_all_ex):
            return
        if hazards and point_in_any_hazard(cand_pt, hazards, ratio):
            return
        goal_d = (
            world_dist(cand_pt, nearest_goal_norm, ratio) / yd1
            if nearest_goal_norm is not None
            else 0.0
        )
        raw_candidates.append((round(step_yd, 3), round(goal_d, 3), pen_yd, step_yd, cand_pt))

    for idx_b in hit_indices:
        bx0, bx1, by0, by1 = boxes[idx_b]
        for margin_yd in (2.5, 5.0):
            my = yards_to_norm_radius(margin_yd, zone)
            mx = my * float(ratio)
            edge_specs = (
                ((bx0, sy), (bx0 - mx, sy)),
                ((bx1, sy), (bx1 + mx, sy)),
                ((sx, by0), (sx, by0 - my)),
                ((sx, by1), (sx, by1 + my)),
            )
            for edge_pt, cand_pt in edge_specs:
                pen_yd = world_dist(start_norm, edge_pt, ratio) / yd1
                step_yd = world_dist(start_norm, cand_pt, ratio) / yd1
                _consider_candidate(pen_yd, step_yd, cand_pt)

    # Radial multi-angle union-exit rays: essential for overlapping 3-box circle-cover
    # octagons (e.g. `load_strategic_exclusion_boxes`), where cardinal steps out of one
    # box land inside a sibling overlapping box.
    if len(hit_indices) >= 2 or start_hit_ex_entries or not raw_candidates:
        hit_world_boxes = []
        cx_sum = 0.0
        cy_sum = 0.0
        for idx_b in hit_indices:
            bx0, bx1, by0, by1 = boxes[idx_b]
            wa = zone_norm_to_world(bx0, by0, zone)
            wb = zone_norm_to_world(bx1, by1, zone)
            wx0, wx1 = min(wa[0], wb[0]), max(wa[0], wb[0])
            wy0, wy1 = min(wa[1], wb[1]), max(wa[1], wb[1])
            hit_world_boxes.append((wx0, wx1, wy0, wy1))
            cx_sum += 0.5 * (wx0 + wx1)
            cy_sum += 0.5 * (wy0 + wy1)
        if start_hit_ex_entries:
            start_hit_ex_entries.sort(key=lambda item: (-item[0], item[1]))
            ref_cx, ref_cy = start_hit_ex_entries[0][2], start_hit_ex_entries[0][3]
        else:
            ref_cx = cx_sum / len(hit_world_boxes)
            ref_cy = cy_sum / len(hit_world_boxes)
        dx_ref = start_w[0] - ref_cx
        dy_ref = start_w[1] - ref_cy
        base_angle = math.atan2(dy_ref, dx_ref) if math.hypot(dx_ref, dy_ref) > 1e-6 else 0.0
        ray_angles = [base_angle + math.radians(deg) for deg in (0, 30, -30, 60, -60, 90, -90, 120, -120, 150, -150, 180)]
        if nearest_goal_norm is not None:
            gw = zone_norm_to_world(*nearest_goal_norm, zone)
            if math.hypot(gw[0] - start_w[0], gw[1] - start_w[1]) > 1e-6:
                ray_angles.insert(0, math.atan2(gw[1] - start_w[1], gw[0] - start_w[0]))

        for theta in ray_angles:
            ux, uy = math.cos(theta), math.sin(theta)
            s_exit = 0.0
            for wx0, wx1, wy0, wy1 in hit_world_boxes:
                t_max = float('inf')
                if abs(ux) > 1e-9:
                    tx = (wx1 - start_w[0]) / ux if ux > 0.0 else (wx0 - start_w[0]) / ux
                    if tx < t_max:
                        t_max = tx
                if abs(uy) > 1e-9:
                    ty = (wy1 - start_w[1]) / uy if uy > 0.0 else (wy0 - start_w[1]) / uy
                    if ty < t_max:
                        t_max = ty
                if math.isfinite(t_max) and t_max > s_exit:
                    s_exit = t_max
            for _, _, hx, hy, hr, _ in start_hit_ex_entries:
                b_dot = (start_w[0] - hx) * ux + (start_w[1] - hy) * uy
                dh2 = (start_w[0] - hx) ** 2 + (start_w[1] - hy) ** 2
                disc = max(0.0, b_dot * b_dot + hr * hr - dh2)
                s_circ = -b_dot + math.sqrt(disc)
                if s_circ > s_exit:
                    s_exit = s_circ
            if s_exit <= 0.0 or s_exit > float(max_penetration_yd):
                continue
            for margin_yd in (2.5, 5.0):
                step_yd = s_exit + margin_yd
                if step_yd > float(max_step_yd):
                    continue
                cand_w = (start_w[0] + step_yd * ux, start_w[1] + step_yd * uy)
                cand_pt = world_to_zone_norm(cand_w[0], cand_w[1], zone)
                _consider_candidate(s_exit, step_yd, cand_pt)

    if not raw_candidates:
        return None
    raw_candidates.sort(key=lambda item: (item[0], item[1]))
    tol = yards_to_norm_radius(2.5, zone)
    seen = []
    for _, _, pen_yd, step_yd, cand_norm in raw_candidates:
        if any(world_dist(cand_norm, prev, ratio) <= yd1 * 0.8 for prev in seen):
            continue
        seen.append(cand_norm)
        if nav is None or not hasattr(nav, 'plan_path_norm'):
            continue
        plan_kw = dict(
            max_slope_deg=float(max_slope_deg),
            epsilon_yd=2.0,
            allow_lateral_bypass=True,
            extra_exclusions=extra_exclusions,
        )
        if start_hit_ex_indices:
            try:
                res = nav.plan_path_norm(
                    start_norm,
                    cand_norm,
                    zone,
                    exclusions_override=other_base_ex,
                    **plan_kw,
                )
            except TypeError:
                res = nav.plan_path_norm(start_norm, cand_norm, zone, **plan_kw)
        else:
            res = nav.plan_path_norm(start_norm, cand_norm, zone, **plan_kw)
        pts = executable_waypoints(res)
        if not pts:
            continue
        if world_dist(res['waypoints_norm'][0], start_norm, ratio) > tol:
            continue
        if world_dist(pts[-1], cand_norm, ratio) > tol:
            continue
        if other_boxes and any(
            _segment_hits_exclusion_boxes(a, b, other_boxes)
            for a, b in zip((start_norm,) + pts[:-1], pts)
        ):
            continue
        pts_world = [zone_norm_to_world(*p, zone) for p in (start_norm,) + pts]
        if other_all_ex and path_exclusion_hits(pts_world, map_id, other_all_ex):
            continue
        if start_hit_ex_entries:
            # Ensure the outward step-out never dips deeper into the primary hit exclusion.
            _, start_d_prim, pex, pey, _, _ = start_hit_ex_entries[0]
            if any(math.hypot(pw[0] - pex, pw[1] - pey) < (start_d_prim - 2.5) for pw in pts_world[1:]):
                continue
        if check_replan_fn is not None and not check_replan_fn(cand_norm):
            continue
        cand_w = zone_norm_to_world(*cand_norm, zone)
        return dict(
            cand_norm=cand_norm,
            waypoints=pts,
            cand_world=[round(cand_w[0], 3), round(cand_w[1], 3)],
            start_world=[round(start_w[0], 3), round(start_w[1], 3)],
            hit_box_indices=sorted(hit_indices),
            other_boxes=other_boxes,
            hit_exclusion_ids=[item[5] for item in start_hit_ex_entries],
            other_exclusions=other_base_ex,
            penetration_yd=round(pen_yd, 3),
            step_yd=round(step_yd, 3),
            max_slope_deg=res.get('max_slope_deg'),
        )
    return None


def _json(name):
    return json.loads((ROUTES / name).read_text(encoding='utf-8'))


def load_field_profile(name):
    manifest = _json('field_sessions_v1.json')
    if manifest['schema_version'] != 1:
        raise ValueError('unsupported field session schema')
    profile = manifest['profiles'][name]
    if 'inherits' in profile:
        parent = manifest['profiles'][profile['inherits']]
        merged_profile = dict(parent, **profile)
        if isinstance(parent.get('rotation_overrides'), dict) and isinstance(profile.get('rotation_overrides'), dict):
            merged_profile['rotation_overrides'] = deep_merge_dicts(
                parent['rotation_overrides'],
                profile['rotation_overrides'],
            )
        profile = merged_profile
    elwynn = profile['zone'] == 'elwynn'
    westfall = profile['zone'] == 'westfall'
    duskwood = profile['zone'] == 'duskwood'
    wetlands = profile['zone'] == 'wetlands'
    stv = profile['zone'] == 'stranglethorn'
    tanaris = profile['zone'] == 'tanaris'
    wpl = profile['zone'] == 'western-plaguelands'
    ws = profile['zone'] == 'winterspring'
    zone = (
        HASH_ZONE_ELWYNN_FOREST if elwynn
        else HASH_ZONE_WESTFALL if westfall
        else HASH_ZONE_DUSKWOOD if duskwood
        else HASH_ZONE_WETLANDS if wetlands
        else HASH_ZONE_STRANGLETHORN if stv
        else HASH_ZONE_WINTERSPRING if ws
        else HASH_ZONE_WESTERN_PLAGUELANDS if wpl
        else HASH_ZONE_TANARIS if tanaris
        else HASH_ZONE_DUSTWALLOW
    )
    route = _json(profile['route'])
    if 'waypoints_world' not in route and (
        (isinstance(route.get('data'), dict) and route['data'].get('schema') == 'route-plan/v2')
        or route.get('schema') == 'route-plan/v2'
    ):
        extracted = extract_v2_patrol_and_escape_paths(
            route,
            patrol_id=profile.get('patrol_id'),
            patrol_name=profile.get('patrol_name'),
        )
        route = dict(
            route,
            map_id=route.get('map_id', zone_map_id(zone)),
            waypoints_world=extracted['waypoints_world'],
            escape_paths=extracted['escape_paths'],
            entry_paths=extracted['entry_paths'],
            loop=extracted['loop'],
        )
    table = (
        'tanaris_vmap_exclusions.json' if tanaris
        else 'winterspring_vmap_exclusions.json' if ws
        else 'nav3d_exclusions.json'
    )
    if wpl:
        from audit_wpl_vmap import WPL_VMAP_BOX, nearby_obstacles
        vmap_box = tuple(profile.get('vmap_box') or WPL_VMAP_BOX)
        vmap_z_range = tuple(profile['vmap_z_range']) if profile.get('vmap_z_range') else None
        exclusions = list(nearby_obstacles(
            DEFAULT_MMAPS_DIR.with_name('vmaps'),
            vmap_box,
            **({'z_range': vmap_z_range} if vmap_z_range is not None else {}),
        ))
    elif elwynn or westfall or duskwood or wetlands or stv or profile.get('skip_vmap_exclusions'):
        exclusions = []
    else:
        exclusions = _json(table)['exclusions']
    boxes = list(load_strategic_exclusion_boxes(ROUTES / table, zone)) if tanaris else []
    for raw_box in profile.get('danger_exclusion_boxes_world') or ():
        if len(raw_box) == 4:
            x0, x1, y0, y1 = map(float, raw_box)
            p_a = world_to_zone_norm(x0, y0, zone)
            p_b = world_to_zone_norm(x1, y1, zone)
            boxes.append((min(p_a[0], p_b[0]), max(p_a[0], p_b[0]), min(p_a[1], p_b[1]), max(p_a[1], p_b[1])))
    boxes = tuple(boxes)
    if (not (elwynn or westfall or duskwood or wetlands or stv or profile.get('skip_vmap_exclusions')) and not exclusions) or (tanaris and not boxes) or route['map_id'] != zone_map_id(zone):
        raise ValueError('route map or exclusion data unavailable')
    skip_points = {int(i) for i in (profile.get('skip_points') or ())}
    world = []
    for i, p in enumerate(route['waypoints_world']):
        if i in skip_points:
            continue
        world.append(profile.get('replace_points', {}).get(str(i), p))
        if str(i) in profile.get('insert_after', {}):
            world.append(profile['insert_after'][str(i)])
    eff_max_slope = float(profile.get('max_slope_deg', MAX_SLOPE))
    validation = validate_execution_path(world + world[:1], route['map_id'], exclusions, eff_max_slope)
    norm = [world_to_zone_norm(*p[:2], zone) for p in world]
    if not validation['ok'] or any(_segment_hits_exclusion_boxes(a, b, boxes)
                                   for a, b in zip(norm, norm[1:] + norm[:1])):
        raise ValueError(f'unsafe route {name}: {validation}')
    safe_anchor_doc = route.get('safe_escape_anchor')
    anchor = (
        profile.get('escape_world_xy')
        or (
            safe_anchor_doc.get('world_xyz')[:2]
            if isinstance(safe_anchor_doc, dict) and safe_anchor_doc.get('world_xyz')
            else None
        )
    )
    continue_xy = profile.get('escape_continue_world_xy')
    if profile.get('withheld_route'):
        withheld = _json(profile['withheld_route'])['waypoints_world']
        profile = dict(profile, withheld_validation=validate_execution_path(
            withheld + withheld[:1], route['map_id'], exclusions, MAX_SLOPE))
    approaches = [world_to_zone_norm(*p[:2], zone) for p in route.get('approach_anchors_world', ())]
    midpoints = []
    if profile.get('road_midpoint'):
        midpoints.append(profile['road_midpoint'])
    for extra in profile.get('road_corridor_anchors') or ():
        midpoints.append(extra)
    if midpoints:
        approaches[1:1] = [world_to_zone_norm(*p[:2], zone) for p in midpoints]
    raw_escape_paths = (
        profile.get('escape_paths')
        if profile.get('escape_paths') is not None
        else route.get('escape_paths')
    )
    escape_paths = tuple(library_data_to_escape_paths(raw_escape_paths))
    raw_entry_paths = (
        profile.get('entry_paths')
        if profile.get('entry_paths') is not None
        else route.get('entry_paths')
    )
    entry_paths = tuple(library_data_to_escape_paths(raw_entry_paths))
    safe_anchor_xy = profile.get('safe_anchor_world_xy')
    safe_anchor_norm = (
        world_to_zone_norm(float(safe_anchor_xy[0]), float(safe_anchor_xy[1]), zone)
        if isinstance(safe_anchor_xy, (list, tuple)) and len(safe_anchor_xy) >= 2
        else None
    )
    return dict(profile, name=name, zone_hash=zone, points=tuple(norm), world=world, exclusions=exclusions,
                boxes=boxes, escape=world_to_zone_norm(*anchor, zone) if anchor is not None else None,
                escape_continue=world_to_zone_norm(*continue_xy, zone) if continue_xy else None,
                safe_anchor=safe_anchor_norm,
                escape_paths=escape_paths,
                entry_paths=entry_paths,
                validation=validation,
                approach_anchors=tuple(approaches))


def plan_entry_path_transit(
    start_world,
    entry_paths,
    route_world,
    *,
    zone,
    nav3d=None,
    capture_radius_yd=140.0,
    patrol_skip_radius_yd=95.0,
    road_recovery=None,
):
    """Build normalized waypoints along a verified `entry_paths` rail to `route_world[0]`.

    Designed for long passive transits (e.g. Chillwind Camp -> `wpl-54-56` crossing water):
      - Returns `()` when already within `patrol_skip_radius_yd` of any patrol waypoint.
      - Selects the nearest point on `entry_paths[0]` within `capture_radius_yd` (or via
        `road_recovery` anchors from Chillwind Camp), prepends safe road/3D lead-in if needed,
        keeps the verified over-water entry polyline intact without ground-only Detour rejection,
        and connects the entry rail terminus to `route_world[0]`.
    """
    if not start_world or len(start_world) < 2 or not entry_paths or not route_world:
        return ()
    sx, sy = float(start_world[0]), float(start_world[1])
    if not (math.isfinite(sx) and math.isfinite(sy)):
        return ()
    nearest_patrol_yd = min(math.hypot(sx - float(p[0]), sy - float(p[1])) for p in route_world)
    if nearest_patrol_yd <= float(patrol_skip_radius_yd):
        return ()

    entry_pts_world = [
        (float(p[0]), float(p[1]), float(p[2]) if len(p) >= 3 else 0.0)
        for p in (entry_paths[0].get('waypoints_world') or ())
        if isinstance(p, (list, tuple)) and len(p) >= 2
    ]
    if len(entry_pts_world) < 2:
        return ()

    nearest_idx = min(
        range(len(entry_pts_world)),
        key=lambda i: math.hypot(sx - entry_pts_world[i][0], sy - entry_pts_world[i][1]),
    )
    nearest_d = math.hypot(sx - entry_pts_world[nearest_idx][0], sy - entry_pts_world[nearest_idx][1])
    in_road_recovery = (
        isinstance(road_recovery, dict)
        and road_recovery.get('near_world_xy')
        and math.hypot(
            sx - float(road_recovery['near_world_xy'][0]),
            sy - float(road_recovery['near_world_xy'][1]),
        ) <= float(road_recovery.get('radius_yd', 40.0))
    )
    if nearest_d > float(capture_radius_yd) and not in_road_recovery:
        return ()

    world_seq = []
    if in_road_recovery and nearest_idx == 0:
        via_raw = road_recovery.get('via_world_xy') or ()
        if via_raw and isinstance(via_raw[0], (int, float)):
            via_raw = [via_raw]
        for vp in via_raw:
            if isinstance(vp, (list, tuple)) and len(vp) >= 2:
                world_seq.append((float(vp[0]), float(vp[1])))

    tail_start_idx = nearest_idx
    if nearest_d <= 3.5 and tail_start_idx + 1 < len(entry_pts_world):
        tail_start_idx += 1
    for pt in entry_pts_world[tail_start_idx:]:
        world_seq.append((pt[0], pt[1]))

    goal_w = route_world[0]
    goal_xy = (float(goal_w[0]), float(goal_w[1]))
    end_pt = entry_pts_world[-1]
    if nav3d is not None and math.hypot(end_pt[0] - goal_xy[0], end_pt[1] - goal_xy[1]) > 4.0:
        map_id = zone_map_id(zone)
        try:
            plan = nav3d.plan_path_world(
                end_pt,
                (goal_xy[0], goal_xy[1], float(goal_w[2]) if len(goal_w) >= 3 else end_pt[2]),
                map_id=map_id,
                max_slope_deg=MAX_SLOPE,
            )
        except Exception:
            plan = None
        if isinstance(plan, dict) and plan.get('ok') and plan.get('slope_ok') and len(plan.get('waypoints_world') or ()) >= 2:
            for pt in plan['waypoints_world'][1:]:
                world_seq.append((float(pt[0]), float(pt[1])))
        else:
            world_seq.append(goal_xy)
    else:
        world_seq.append(goal_xy)

    dedup_norm = []
    ratio = zone_xy_ratio(zone)
    tol = yards_to_norm_radius(2.0, zone)
    start_norm = world_to_zone_norm(sx, sy, zone)
    for wx, wy in world_seq:
        pt_n = world_to_zone_norm(wx, wy, zone)
        ref = dedup_norm[-1] if dedup_norm else start_norm
        if world_dist(ref, pt_n, ratio) > tol:
            dedup_norm.append(pt_n)
    return tuple(dedup_norm)


def _normalize_xyz_point(pt, default_z=0.0):
    if not isinstance(pt, (list, tuple)) or len(pt) < 2:
        raise ValueError(f'expected 2/3-tuple world point, got {pt!r}')
    wx, wy = float(pt[0]), float(pt[1])
    wz = float(pt[2]) if len(pt) >= 3 else float(default_z)
    if not (math.isfinite(wx) and math.isfinite(wy) and math.isfinite(wz)):
        raise ValueError(f'non-finite world point: {pt!r}')
    return (round(wx, 3), round(wy, 3), round(wz, 3))


def _extract_entry_waypoints_world(entry_paths):
    """Extract normalized 3D waypoints from `entry_paths` (list of dicts or raw xyz list)."""
    if not entry_paths:
        return []
    first = entry_paths[0]
    if isinstance(first, dict):
        raw = first.get('waypoints_world') or ()
    else:
        raw = entry_paths
    return [
        _normalize_xyz_point(p)
        for p in raw
        if isinstance(p, (list, tuple)) and len(p) >= 2
    ]


def _append_dedup_3d(seq, pts, *, min_step_yd=0.5):
    for p in pts:
        pt = _normalize_xyz_point(p)
        if not seq or math.hypot(pt[0] - seq[-1][0], pt[1] - seq[-1][1]) >= min_step_yd:
            seq.append(pt)


def _plan_detour_chain_3d(
    nav3d, anchors_xyz, *, map_id, max_slope_deg, exclusions, allow_slow_bypass=True,
):
    """Connect consecutive 3D anchors via Detour3D, validating bidirectional slope & VMAP hits."""
    if len(anchors_xyz) < 2:
        return dict(ok=True, waypoints=list(anchors_xyz), max_slope_deg=0.0, exclusion_hits=0)
    merged = [anchors_xyz[0]]
    for a, b in zip(anchors_xyz, anchors_xyz[1:]):
        if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1.5:
            _append_dedup_3d(merged, [b], min_step_yd=0.1)
            continue
        seg = None
        if nav3d is not None:
            raw = None
            try:
                raw = nav3d.query_raw(a, b, map_id=map_id)
            except Exception:
                raw = None
            if raw and len(raw) >= 2:
                sl_raw, bad_raw = compute_max_uphill_slope(
                    raw, max_slope_deg=max_slope_deg, bidirectional=True,
                )
                hits_raw = path_exclusion_hits(raw, map_id, exclusions)
                if not bad_raw and not hits_raw:
                    seg = [tuple(round(float(v), 3) for v in p) for p in raw]
            if seg is None and allow_slow_bypass:
                try:
                    planned = nav3d.plan_path_world(
                        a, b, map_id=map_id, max_slope_deg=max_slope_deg,
                    )
                except Exception:
                    planned = None
                if (isinstance(planned, dict) and planned.get('ok') and planned.get('slope_ok')
                        and len(planned.get('waypoints_world') or ()) >= 2):
                    cand = [tuple(round(float(v), 3) for v in p) for p in planned['waypoints_world']]
                    _sl_c, bad_c = compute_max_uphill_slope(
                        cand, max_slope_deg=max_slope_deg, bidirectional=True,
                    )
                    hits_c = path_exclusion_hits(cand, map_id, exclusions)
                    if not bad_c and not hits_c:
                        seg = cand
        if seg is None:
            cand = [a, b]
            sl_d, bad_d = compute_max_uphill_slope(
                cand, max_slope_deg=max_slope_deg, bidirectional=True,
            )
            hits_d = path_exclusion_hits(cand, map_id, exclusions)
            if nav3d is None and not bad_d and not hits_d:
                seg = cand
            else:
                return dict(
                    ok=False,
                    reason='detour_leg_unsafe_or_blocked',
                    failed_leg=[list(a), list(b)],
                    waypoints=[],
                    max_slope_deg=sl_d,
                    exclusion_hits=len(hits_d),
                )
        _append_dedup_3d(merged, seg[1:], min_step_yd=0.5)
    sl, bad = compute_max_uphill_slope(merged, max_slope_deg=max_slope_deg, bidirectional=True)
    hits = path_exclusion_hits(merged, map_id, exclusions)
    if bad or hits:
        return dict(
            ok=False,
            reason='chain_slope_or_vmap_failed',
            waypoints=[],
            max_slope_deg=sl,
            exclusion_hits=len(hits),
        )
    return dict(ok=True, waypoints=merged, max_slope_deg=sl, exclusion_hits=0)


def plan_reverse_entry_return_route(
    start_world,
    entry_paths,
    camp_world,
    *,
    zone,
    patrol_world=None,
    exit_via_world=(),
    camp_via_world=(),
    nav3d=None,
    exclusions=None,
    map_id=None,
    max_slope_deg=24.0,
    allow_water_transit=False,
    resume_on_entry=True,
    entry_resume_radius_yd=25.0,
    camp_arrival_yd=4.0,
):
    """Universal 3-stage camp-return planner: Patrol -> Entry End -> Reverse Entry -> Camp.

    Implements the general evacuation/return pattern for any grinding zone with a verified
    `entry_paths` rail:
      1. Stage A (`to_entry_end`): Connect `start_world` to `entry_paths[0][-1]` via Detour 3D
         (trying direct Detour + `exit_via_world` first; if blocked by ridges/VMAP, traces the
         shorter arc along verified `patrol_world` to the exit vertex nearest `entry_end`, then
         Detour 3D via `exit_via_world` to `entry_end`).
      2. Stage B (`reverse_entry_path`): Traverse `reversed(entry_paths[0])` intact without
         ground-only Detour overrides (so verified over-water crossings remain intact with
         `allow_water_transit=True`), validated against bidirectional `max_slope_deg` & VMAP.
      3. Stage C (`entry_start_to_camp`): Connect `entry_paths[0][0]` -> `camp_via_world` ->
         `camp_world` via Detour 3D, validated against bidirectional `max_slope_deg` & VMAP.

    Returns a dict with `ok`, `reason`, `zone`, `map_id`, `allow_water_transit`,
    `max_slope_deg`, `exclusion_hits`, `total_length_yd`, `waypoints_world`,
    `full_waypoints_world`, `waypoints_norm`, and per-stage `stages` audit metadata.
    """
    eff_map_id = zone_map_id(zone) if map_id is None else int(map_id)
    entry_pts = _extract_entry_waypoints_world(entry_paths)
    if len(entry_pts) < 2:
        return dict(ok=False, reason='missing_entry_path', waypoints_world=[], waypoints_norm=[])
    camp_xyz = _normalize_xyz_point(camp_world, default_z=entry_pts[0][2])
    start_xyz = _normalize_xyz_point(start_world, default_z=entry_pts[-1][2])
    eff_exclusions = list(exclusions) if exclusions is not None else (
        list(getattr(nav3d, 'exclusions', ()) or ()) if nav3d is not None else []
    )
    if math.hypot(start_xyz[0] - camp_xyz[0], start_xyz[1] - camp_xyz[1]) <= float(camp_arrival_yd):
        camp_norm = world_to_zone_norm(camp_xyz[0], camp_xyz[1], zone)
        return dict(
            ok=True,
            reason='already_at_camp',
            zone=zone,
            map_id=eff_map_id,
            allow_water_transit=bool(allow_water_transit),
            max_slope_deg=0.0,
            exclusion_hits=0,
            total_length_yd=0.0,
            waypoints_world=[list(camp_xyz)],
            full_waypoints_world=[list(start_xyz), list(camp_xyz)],
            waypoints_norm=[camp_norm],
            stages={},
        )

    entry_rev = list(reversed(entry_pts))
    entry_end = entry_rev[0]
    entry_start = entry_rev[-1]
    exit_via = [_normalize_xyz_point(p, default_z=entry_end[2]) for p in (exit_via_world or ())]
    camp_via = [_normalize_xyz_point(p, default_z=camp_xyz[2]) for p in (camp_via_world or ())]

    # Check if already resuming midway back along reversed entry rail (e.g. after disconnect/combat)
    resume_idx = 0
    if resume_on_entry:
        nearest_rev_i = min(
            range(len(entry_rev)),
            key=lambda i: math.hypot(start_xyz[0] - entry_rev[i][0], start_xyz[1] - entry_rev[i][1]),
        )
        nearest_rev_d = math.hypot(
            start_xyz[0] - entry_rev[nearest_rev_i][0],
            start_xyz[1] - entry_rev[nearest_rev_i][1],
        )
        if nearest_rev_i > 0 and nearest_rev_d <= float(entry_resume_radius_yd):
            resume_idx = nearest_rev_i

    # Stage A: start -> entry_rev[resume_idx]
    stage_a_mode = 'direct_detour'
    if resume_idx > 0:
        stage_a_mode = f'resume_entry_rev_{resume_idx}'
        stage_a = _plan_detour_chain_3d(
            nav3d, [start_xyz, entry_rev[resume_idx]],
            map_id=eff_map_id, max_slope_deg=max_slope_deg, exclusions=eff_exclusions,
        )
    else:
        direct_anchors = [start_xyz, *exit_via, entry_end]
        stage_a = _plan_detour_chain_3d(
            nav3d, direct_anchors,
            map_id=eff_map_id, max_slope_deg=max_slope_deg, exclusions=eff_exclusions,
            allow_slow_bypass=not bool(patrol_world),
        )
        if not stage_a['ok'] and patrol_world:
            patrol_pts = [
                _normalize_xyz_point(p, default_z=start_xyz[2])
                for p in patrol_world
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
            if len(patrol_pts) >= 2:
                n_p = len(patrol_pts)
                i_start = min(
                    range(n_p),
                    key=lambda i: math.hypot(start_xyz[0] - patrol_pts[i][0], start_xyz[1] - patrol_pts[i][1]),
                )
                # Try the closest patrol vertices to entry_end (fast raw Detour first) so a single
                # tree-occluded closest vertex cleanly falls back to the neighboring open exit.
                exit_candidates = sorted(
                    range(n_p),
                    key=lambda i: math.hypot(entry_end[0] - patrol_pts[i][0], entry_end[1] - patrol_pts[i][1]),
                )[:min(6, n_p)]
                chosen_exit = None
                chosen_leg = None
                for cand_idx in exit_candidates:
                    leg = _plan_detour_chain_3d(
                        nav3d, [patrol_pts[cand_idx], *exit_via, entry_end],
                        map_id=eff_map_id, max_slope_deg=max_slope_deg, exclusions=eff_exclusions,
                        allow_slow_bypass=False,
                    )
                    if leg['ok']:
                        chosen_exit = cand_idx
                        chosen_leg = leg
                        break
                if chosen_leg is None:
                    chosen_exit = exit_candidates[0]
                    chosen_leg = _plan_detour_chain_3d(
                        nav3d, [patrol_pts[chosen_exit], *exit_via, entry_end],
                        map_id=eff_map_id, max_slope_deg=max_slope_deg, exclusions=eff_exclusions,
                        allow_slow_bypass=True,
                    )
                if chosen_leg['ok']:
                    i_exit = chosen_exit
                    cw = [patrol_pts[(i_start + k) % n_p] for k in range((i_exit - i_start) % n_p + 1)]
                    ccw = [patrol_pts[(i_start - k) % n_p] for k in range((i_start - i_exit) % n_p + 1)]
                    arc = cw if path_length_2d(cw) <= path_length_2d(ccw) else ccw
                    prefix = [start_xyz]
                    if math.hypot(start_xyz[0] - arc[0][0], start_xyz[1] - arc[0][1]) > 2.5:
                        lead = _plan_detour_chain_3d(
                            nav3d, [start_xyz, arc[0]],
                            map_id=eff_map_id, max_slope_deg=max_slope_deg, exclusions=eff_exclusions,
                        )
                        if not lead['ok']:
                            return dict(
                                ok=False,
                                reason='stage_a_lead_to_patrol_failed',
                                detail=lead,
                                waypoints_world=[],
                                waypoints_norm=[],
                            )
                        _append_dedup_3d(prefix, lead['waypoints'][1:], min_step_yd=0.5)
                    _append_dedup_3d(prefix, arc, min_step_yd=0.5)
                    _append_dedup_3d(prefix, chosen_leg['waypoints'][1:], min_step_yd=0.5)
                    sl_a, bad_a = compute_max_uphill_slope(
                        prefix, max_slope_deg=max_slope_deg, bidirectional=True,
                    )
                    hits_a = path_exclusion_hits(prefix, eff_map_id, eff_exclusions)
                    if not bad_a and not hits_a:
                        stage_a_mode = f'patrol_arc_{i_start}_to_{i_exit}_detour'
                        stage_a = dict(ok=True, waypoints=prefix, max_slope_deg=sl_a, exclusion_hits=0)
    if not stage_a['ok']:
        return dict(
            ok=False,
            reason='stage_a_to_entry_end_failed',
            detail=stage_a,
            waypoints_world=[],
            waypoints_norm=[],
        )

    # Stage B: reversed entry_paths[0] kept intact (supports over-water segments)
    rev_slice = entry_rev[resume_idx:]
    sl_b, bad_b = compute_max_uphill_slope(
        rev_slice, max_slope_deg=max_slope_deg, bidirectional=True,
    )
    hits_b = path_exclusion_hits(rev_slice, eff_map_id, eff_exclusions)
    if bad_b or hits_b:
        return dict(
            ok=False,
            reason='stage_b_reverse_entry_unsafe',
            max_slope_deg=sl_b,
            exclusion_hits=len(hits_b),
            waypoints_world=[],
            waypoints_norm=[],
        )

    # Stage C: entry_start -> camp_via -> camp_world
    stage_c = _plan_detour_chain_3d(
        nav3d, [entry_start, *camp_via, camp_xyz],
        map_id=eff_map_id, max_slope_deg=max_slope_deg, exclusions=eff_exclusions,
    )
    if not stage_c['ok']:
        return dict(
            ok=False,
            reason='stage_c_entry_start_to_camp_failed',
            detail=stage_c,
            waypoints_world=[],
            waypoints_norm=[],
        )

    # Merge all 3 stages cleanly and run end-to-end bidirectional slope + VMAP audit
    merged = []
    _append_dedup_3d(merged, stage_a['waypoints'], min_step_yd=0.5)
    _append_dedup_3d(merged, rev_slice, min_step_yd=0.5)
    _append_dedup_3d(merged, stage_c['waypoints'], min_step_yd=0.5)

    sl_all, bad_all = compute_max_uphill_slope(
        merged, max_slope_deg=max_slope_deg, bidirectional=True,
    )
    hits_all = path_exclusion_hits(merged, eff_map_id, eff_exclusions)
    if bad_all or hits_all:
        return dict(
            ok=False,
            reason='merged_path_failed_validation',
            max_slope_deg=sl_all,
            exclusion_hits=len(hits_all),
            waypoints_world=[],
            waypoints_norm=[],
        )

    exec_world = merged[1:] or [camp_xyz]
    exec_norm = [world_to_zone_norm(p[0], p[1], zone) for p in exec_world]
    return dict(
        ok=True,
        reason='ok',
        zone=zone,
        map_id=eff_map_id,
        allow_water_transit=bool(allow_water_transit),
        max_slope_deg=round(float(sl_all), 2),
        exclusion_hits=0,
        total_length_yd=round(path_length_2d(merged), 1),
        waypoints_world=[list(p) for p in exec_world],
        full_waypoints_world=[list(p) for p in merged],
        waypoints_norm=exec_norm,
        stages=dict(
            to_entry_end=dict(
                mode=stage_a_mode,
                waypoint_count=len(stage_a['waypoints']),
                length_yd=round(path_length_2d(stage_a['waypoints']), 1),
                max_slope_deg=round(float(stage_a['max_slope_deg']), 2),
                exclusion_hits=0,
            ),
            reverse_entry_path=dict(
                resume_index=resume_idx,
                waypoint_count=len(rev_slice),
                length_yd=round(path_length_2d(rev_slice), 1),
                max_slope_deg=round(float(sl_b), 2),
                exclusion_hits=0,
                allow_water_transit=bool(allow_water_transit),
            ),
            entry_start_to_camp=dict(
                waypoint_count=len(stage_c['waypoints']),
                length_yd=round(path_length_2d(stage_c['waypoints']), 1),
                max_slope_deg=round(float(stage_c['max_slope_deg']), 2),
                exclusion_hits=0,
            ),
        ),
    )


WPL_54_56_NEW2_RETURN_EXIT_VIA_WORLD = ((1685.0, -2005.0, 65.0),)
WPL_CHILLWIND_ENTRY_TO_LEONARD_VIA_WORLD = ((965.0, -1420.0, 62.5),)


def plan_wpl_54_56_new2_return_to_chillwind(
    start_world,
    *,
    nav3d=None,
    exclusions=None,
    max_slope_deg=24.0,
    camp_world=None,
):
    """Plan a verified <=24 deg, 0-VMAP return from `wpl-54-56-new2` to Chillwind Camp.

    Pattern: `patrol new2` -> Detour 3D via `(1685, -2005, 65)` to `入场路线 1` end
    `(1492.918, -1990.357, 59.005)` -> reverse `入场路线 1` (`allow_water_transit=True`) ->
    Detour 3D via `(965, -1420, 62.5)` to `Leonard Porter` stand `(950.226, -1432.871, 62.6731)`.
    """
    from .town import CHILLWIND_CAMP_VENDOR_SPEC

    v1_route = json.loads((ROUTES / 'wpl_54_56_v1.json').read_text(encoding='utf-8'))
    new2_route = json.loads((ROUTES / 'wpl_54_56_new2_v1.json').read_text(encoding='utf-8'))
    entry_paths = v1_route.get('entry_paths') or ()
    patrol_world = new2_route.get('waypoints_world') or ()
    target_camp = camp_world or CHILLWIND_CAMP_VENDOR_SPEC['stand_world_xyz']

    eff_exclusions = exclusions
    if eff_exclusions is None:
        vmaps_dir = DEFAULT_MMAPS_DIR.with_name('vmaps')
        if vmaps_dir.is_dir():
            from audit_wpl_vmap import nearby_obstacles
            eff_exclusions = list(nearby_obstacles(
                vmaps_dir, (900, 2040, -2180, -1380), z_range=(45, 95),
            ))
        else:
            eff_exclusions = []
    eff_nav = nav3d
    if eff_nav is None:
        eff_nav = Detour3DNavigator(exclusions=eff_exclusions, bypass_cache_path=None)

    plan = plan_reverse_entry_return_route(
        start_world,
        entry_paths,
        target_camp,
        zone=HASH_ZONE_WESTERN_PLAGUELANDS,
        patrol_world=patrol_world,
        exit_via_world=WPL_54_56_NEW2_RETURN_EXIT_VIA_WORLD,
        camp_via_world=WPL_CHILLWIND_ENTRY_TO_LEONARD_VIA_WORLD,
        nav3d=eff_nav,
        exclusions=eff_exclusions,
        map_id=0,
        max_slope_deg=max_slope_deg,
        allow_water_transit=True,
    )
    plan['vendor'] = dict(CHILLWIND_CAMP_VENDOR_SPEC)
    return plan


def _box(points, margin):
    xs, ys = zip(*points)
    return min(xs) - margin, max(xs) + margin, min(ys) - margin, max(ys) + margin


def march_escape_heading(state, passed, fallback, zone, *, retreat_cursor=None):
    ratio = zone_xy_ratio(zone)
    pos = xy(state)
    if not passed:
        if fallback is None:
            return (float(state.get('facing') or 0) + math.pi) % math.tau
        return heading_to(pos, fallback, ratio)
    min_dist = yards_to_norm_radius(5, zone)
    min_seg = yards_to_norm_radius(1.0, zone)
    origin = passed[0]
    d_pos_origin = world_dist(pos, origin, ratio)
    max_idx = len(passed) - 1
    if retreat_cursor is not None and retreat_cursor[0] is not None:
        max_idx = min(max_idx, int(retreat_cursor[0]))

    def _prev_distinct(idx):
        for j in range(idx - 1, -1, -1):
            if world_dist(passed[j], passed[idx], ratio) > min_seg:
                return passed[j]
        return None

    def _next_distinct(idx):
        for j in range(idx + 1, len(passed)):
            if world_dist(passed[idx], passed[j], ratio) > min_seg:
                return passed[j]
        return None

    first_after_origin = _next_distinct(0)
    for idx in range(max_idx, -1, -1):
        point = passed[idx]
        if world_dist(pos, point, ratio) <= min_dist:
            if retreat_cursor is not None and first_after_origin is not None:
                retreat_cursor[0] = idx - 1
            continue
        if first_after_origin is not None:
            if idx > 0 and world_dist(point, origin, ratio) >= d_pos_origin:
                if retreat_cursor is not None:
                    retreat_cursor[0] = idx - 1
                continue
            if idx > 0:
                prev_pt = _prev_distinct(idx)
                if prev_pt is not None:
                    vx = (point[0] - prev_pt[0]) / ratio
                    vy = point[1] - prev_pt[1]
                    rx = (pos[0] - point[0]) / ratio
                    ry = pos[1] - point[1]
                    if rx * vx + ry * vy <= 0.0:
                        if retreat_cursor is not None:
                            retreat_cursor[0] = idx - 1
                        continue
            else:
                vx = (first_after_origin[0] - point[0]) / ratio
                vy = first_after_origin[1] - point[1]
                rx = (pos[0] - point[0]) / ratio
                ry = pos[1] - point[1]
                if rx * vx + ry * vy <= 0.0:
                    if retreat_cursor is not None:
                        retreat_cursor[0] = -1
                    continue
        if retreat_cursor is not None and first_after_origin is not None:
            retreat_cursor[0] = idx
        return heading_to(pos, point, ratio)
    if first_after_origin is not None:
        return heading_to(first_after_origin, origin, ratio)
    return (float(state.get('facing') or 0) + math.pi) % math.tau


class PointRetreatTrail(ClearedTrail):
    """Record travel, but in the graveyard prefer the dedicated exit to respawned grounds."""

    prefer_point = False

    def backtrack_candidate(self, *args, **kwargs):
        return None if self.prefer_point else super().backtrack_candidate(*args, **kwargs)


def plan_anchored_path(start, targets, plan_leg):
    merged = []
    for target in targets:
        points, why = plan_leg(start, target)
        if not points:
            return (), why
        merged.extend(points)
        start = points[-1]
    return tuple(merged), 'ok'


def _runtime_in_active_combat(runtime):
    """True when `runtime` has active or pending combat (HR-036 / HR-041)."""
    latest = getattr(runtime, 'latest', None)
    checker = getattr(runtime, 'has_active_or_pending_combat', None)
    if callable(checker):
        try:
            return bool(checker(latest))
        except TypeError:
            return bool(checker())
    return bool(has_active_or_pending_combat(latest))


def _emergency_reclaim_foreground(runtime):
    """Perform one bounded emergency foreground reclaim before safe-finish on fatal error."""
    if bool(getattr(runtime, 'handed_off', False)) or getattr(runtime, 'command', None) == 'force_stop':
        return False
    if hasattr(runtime, '_fg_restore_fail_cooldown_until'):
        try:
            runtime._fg_restore_fail_cooldown_until = -1e9
        except Exception:
            pass
    reclaim = getattr(runtime, 'maybe_restore_foreground', None)
    if not callable(reclaim):
        return False
    try:
        return bool(reclaim(force=True, max_attempts=3))
    except TypeError:
        try:
            return bool(reclaim())
        except Exception:
            return False
    except Exception:
        return False


def field_exit_code(report):
    if not report['safe_terminal']:
        return 2
    return 0 if report['task_result'] in ('time_budget_complete', 'target_level_reached', 'max_laps_complete', 'recovery_completed') else 1


def run_field_session(runtime, profile, *, budget_s, stop_at_level=None, max_laps=0,
                      after='logout', selection_reference=None, guard_duration_s=120.0,
                      guard_no_logout=False,
                      navigator=None, recovery_only=False, start_at_origin=False,
                      three_add_nova_kill_one_then_retreat=None,
                      atlas_reporter=None, armor_mode=None,
                      enforce_parity_gate=True, allow_keyboard_turn=False,
                      expected_max_health=None,
                      baseline_store_path=_DEFAULT_BASELINE_STORE):
    """Bounded same-map connector, patrol, at most one corpse recovery and safe finish."""
    zone = profile['zone_hash']
    map_id = zone_map_id(zone)
    ratio = zone_xy_ratio(zone)
    route = profile['points']
    patrol_world = profile.get('world') or tuple(zone_norm_to_world(*pt, zone) for pt in route)
    boxes = profile['boxes']
    forbidden_boxes_world = tuple(
        (min(wa[0], wb[0]), max(wa[0], wb[0]), min(wa[1], wb[1]), max(wa[1], wb[1]))
        for bx0, bx1, by0, by1 in boxes
        for wa, wb in ((zone_norm_to_world(bx0, by0, zone), zone_norm_to_world(bx1, by1, zone)),)
    )
    nav = navigator if navigator is not None else Detour3DNavigator(
        exclusions=profile['exclusions'], bypass_cache_path=None)
    cli_rotation_overrides = {}
    if armor_mode is not None:
        cli_rotation_overrides['armor_mode'] = str(armor_mode)
    resolved_rot = resolve_combat_rotation_config(
        zone_profile=profile,
        overrides=cli_rotation_overrides or None,
    )
    bar = resolved_rot['effective_bar']
    wand_cfg = resolved_rot['effective_wand_cfg']
    counterspell_cfg = resolved_rot['effective_counterspell_cfg']
    parity_result = validate_field_session_parity(
        profile,
        action_bar=bar,
        allow_keyboard_turn=bool(allow_keyboard_turn),
    )
    eff_baseline_store = (
        baseline_store_path
        if baseline_store_path is not _DEFAULT_BASELINE_STORE
        else (DEFAULT_CHAR_BASELINES_PATH if getattr(runtime, 'allow_live_window_ops', False) is True else None)
    )
    durability_guard = DurabilityDeathCircuitBreaker(
        expected_max_health=expected_max_health,
        player_guid=getattr(runtime, 'expected_player_guid', None),
        baseline_store_path=eff_baseline_store,
    )
    raw_safe_anchor = profile.get('safe_anchor_world_xy')
    safe_anchor_world = (
        (float(raw_safe_anchor[0]), float(raw_safe_anchor[1]))
        if isinstance(raw_safe_anchor, (list, tuple)) and len(raw_safe_anchor) >= 2
        else None
    )
    safe_anchor_norm = (
        world_to_zone_norm(safe_anchor_world[0], safe_anchor_world[1], zone)
        if safe_anchor_world is not None
        else None
    )
    trail = PointRetreatTrail() if profile.get('point_retreat') else ClearedTrail()
    hazards = []
    stall_exclusions = []
    eff_atlas_reporter = atlas_reporter
    if eff_atlas_reporter is None:
        eff_atlas_reporter = AtlasHazardReporter(
            run_id=getattr(runtime, 'run_name', None) or f"{profile['name']}_{int(time.time())}",
            source=profile.get('zone'),
            zone_hash=zone,
            map_id=map_id,
            nav3d=nav,
            enabled=bool(getattr(runtime, 'allow_live_window_ops', False)),
        )
    shared = dict(cleared_trail=trail, nova_tracker=NovaTracker(bar.nova_cooldown_s),
                  blink_tracker=BlinkTracker(bar.blink_cooldown_s))
    timer = CastTimer(bar.spell_timing_profile, clock=runtime.clock)
    deadline = runtime.clock() + budget_s
    anchors = profile.get('approach_anchors', ())
    escape_anchor = profile.get('escape')
    escape_continue = profile.get('escape_continue')
    escape_paths = profile.get('escape_paths') or None
    entry_paths = profile.get('entry_paths') or None
    escape_path_norm_pts = tuple(
        world_to_zone_norm(pt[0], pt[1], zone)
        for ep in (escape_paths or ())
        for pt in (ep.get('waypoints_world') or ())
        if isinstance(pt, (list, tuple)) and len(pt) >= 2
    )
    entry_path_norm_pts = tuple(
        world_to_zone_norm(pt[0], pt[1], zone)
        for ep in (entry_paths or ())
        for pt in (ep.get('waypoints_world') or ())
        if isinstance(pt, (list, tuple)) and len(pt) >= 2
    )
    box_pts = route + (anchors[-1:] if anchors else ()) + ((escape_continue,) if escape_continue else ()) + escape_path_norm_pts + entry_path_norm_pts
    field_box = _box(box_pts, yards_to_norm_radius(65.0 if anchors else 90.0, zone))
    active_bounds = make_box_bounds(field_box, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
    escape_via = profile.get('escape_via')
    escape_via_norm = (
        world_to_zone_norm(*escape_via['world_xy'], zone)
        if isinstance(escape_via, dict) and escape_via.get('world_xy')
        else None
    )
    three_add_enabled = (
        bool(three_add_nova_kill_one_then_retreat)
        if three_add_nova_kill_one_then_retreat is not None
        else bool(profile.get('three_add_nova_kill_one_then_retreat', False))
    )
    try:
        addon_sync_check = check_addon_lua_sync()
    except Exception as exc:
        addon_sync_check = dict(
            status='error',
            ok=False,
            warning_code='addon_lua_sync_check_error',
            error=str(exc),
            warnings=[],
            files={},
        )
    marched = []
    report = dict(profile=profile['name'], route=profile['route'], task_result='not_started',
                  three_add_nova_kill_one_then_retreat=three_add_enabled,
                  parity_gate=parity_result,
                  live_char_parity=None,
                  resolved_rotation=resolved_rot['summary'],
                  addon_sync_check=addon_sync_check,
                  durability_guard=durability_guard.snapshot(),
                  approach=[], patrol=[], recovery=None, safety=None,
                  safe_terminal=False, terminal_state=TerminalState.BLOCKED.value)
    if profile.get('withheld_route'):
        report.update(withheld_route=profile['withheld_route'], withheld_validation=profile['withheld_validation'])
    if isinstance(getattr(runtime, 'report', None), dict):
        runtime.report['field_session'] = report

    prefer_explicit_escape = bool(profile.get('prefer_explicit_escape_anchor', False))
    escape_continue_latched = [False]
    escape_continue_passed = [False]
    march_retreat_idx = [None]

    def escape(state):
        # Within the graveyard, including the last approach leg, use the
        # dedicated exit direction rather than turning back into the grave lanes.
        pos = xy(state)
        in_combat = bool(state.get('combat'))
        if not in_combat:
            escape_continue_latched[0] = False
            escape_continue_passed[0] = False
            march_retreat_idx[0] = None
        near_loop = isinstance(trail, PointRetreatTrail) and min(
            world_dist(pos, pt, ratio) for pt in route) <= yards_to_norm_radius(12, zone)
        target_anchor = escape_anchor
        if escape_via_norm is not None:
            wx, wy = zone_norm_to_world(*pos, zone)
            via_match = (
                ('when_wx_lt' not in escape_via or wx < float(escape_via['when_wx_lt']))
                and ('when_wx_gt' not in escape_via or wx > float(escape_via['when_wx_gt']))
                and ('when_wy_gt' not in escape_via or wy > float(escape_via['when_wy_gt']))
                and ('when_wy_lt' not in escape_via or wy < float(escape_via['when_wy_lt']))
            )
            if via_match and world_dist(pos, escape_via_norm, ratio) > yards_to_norm_radius(8, zone):
                target_anchor = escape_via_norm
        if escape_continue is not None and escape_anchor is not None:
            near_escape_anchor = world_dist(pos, escape_anchor, ratio) <= yards_to_norm_radius(8, zone)
            dx_seg = (escape_continue[0] - escape_anchor[0]) / ratio
            dy_seg = escape_continue[1] - escape_anchor[1]
            seg_len2 = dx_seg * dx_seg + dy_seg * dy_seg
            dx_from_anchor = (pos[0] - escape_anchor[0]) / ratio
            dy_from_anchor = pos[1] - escape_anchor[1]
            beyond_escape_anchor = (
                seg_len2 > 1e-12
                and (dx_from_anchor * dx_seg + dy_from_anchor * dy_seg) >= 0.0
            )
            use_explicit_continue = (
                prefer_explicit_escape and (near_escape_anchor or beyond_escape_anchor)
            )
            if near_escape_anchor or use_explicit_continue or escape_continue_latched[0]:
                if in_combat:
                    escape_continue_latched[0] = True
                dx_rel = (pos[0] - escape_continue[0]) / ratio
                dy_rel = pos[1] - escape_continue[1]
                passed_by_proj = seg_len2 > 1e-12 and (dx_rel * dx_seg + dy_rel * dy_seg) >= 0.0
                at_or_past_continue = (
                    escape_continue_passed[0]
                    or world_dist(pos, escape_continue, ratio) <= yards_to_norm_radius(6.0, zone)
                    or passed_by_proj
                )
                if at_or_past_continue:
                    if in_combat:
                        escape_continue_passed[0] = True
                    return heading_to(escape_anchor, escape_continue, ratio)
                if prefer_explicit_escape:
                    return heading_to(pos, escape_continue, ratio)
                target_anchor = escape_continue
        return march_escape_heading(
            state,
            () if near_loop else marched,
            target_anchor,
            zone,
            retreat_cursor=None if near_loop else march_retreat_idx,
        )

    escape.escape_continue_latched_ref = escape_continue_latched
    escape.escape_continue_passed_ref = escape_continue_passed
    escape.march_retreat_idx_ref = march_retreat_idx

    escape_world_goal = (
        tuple(map(float, profile['escape_world_xy'][:2]))
        if profile.get('escape_world_xy')
        else (tuple(zone_norm_to_world(*escape_anchor, zone)) if escape_anchor is not None else None)
    )
    escape_continue_world_goal = (
        tuple(map(float, profile['escape_continue_world_xy'][:2]))
        if profile.get('escape_continue_world_xy')
        else (tuple(zone_norm_to_world(*escape_continue, zone)) if escape_continue is not None else None)
    )

    escape_via_world_goal = (
        tuple(map(float, escape_via['world_xy'][:2]))
        if isinstance(escape_via, dict) and escape_via.get('world_xy')
        else None
    )

    def retreat_goal_world(state):
        pos = xy(state)
        if escape_continue is not None and escape_anchor is not None and escape_continue_world_goal is not None:
            near_escape_anchor = world_dist(pos, escape_anchor, ratio) <= yards_to_norm_radius(10.0, zone)
            dx_seg = (escape_continue[0] - escape_anchor[0]) / ratio
            dy_seg = escape_continue[1] - escape_anchor[1]
            seg_len2 = dx_seg * dx_seg + dy_seg * dy_seg
            dx_from_anchor = (pos[0] - escape_anchor[0]) / ratio
            dy_from_anchor = pos[1] - escape_anchor[1]
            beyond_escape_anchor = (
                seg_len2 > 1e-12
                and (dx_from_anchor * dx_seg + dy_from_anchor * dy_seg) >= 0.0
            )
            if escape_continue_latched[0] or near_escape_anchor or (prefer_explicit_escape and beyond_escape_anchor):
                return escape_continue_world_goal
        if escape_via_norm is not None and escape_via_world_goal is not None:
            wx, wy = zone_norm_to_world(*pos, zone)
            via_match = (
                ('when_wx_lt' not in escape_via or wx < float(escape_via['when_wx_lt']))
                and ('when_wx_gt' not in escape_via or wx > float(escape_via['when_wx_gt']))
                and ('when_wy_gt' not in escape_via or wy > float(escape_via['when_wy_gt']))
                and ('when_wy_lt' not in escape_via or wy < float(escape_via['when_wy_lt']))
            )
            if via_match and world_dist(pos, escape_via_norm, ratio) > yards_to_norm_radius(8, zone):
                return escape_via_world_goal
        return escape_world_goal

    retreat_cfg = RetreatPolicyConfig(
        prefer_explicit_escape_anchor=prefer_explicit_escape,
        **({'escape_path_max_entry_dist_yd': float(profile['escape_path_max_entry_dist_yd'])}
           if profile.get('escape_path_max_entry_dist_yd') is not None else {}),
    )
    _init_kite_rot_kw = dict(resolved_rot.get('effective_kite_kwargs') or {})
    combat_kite_cfg = CombatKiteConfig(
        max_target_level_delta=profile['pull_delta'],
        ambush_max_target_level_delta=profile['ambush_delta'],
        counterattack_max_hp=profile['ambush_hp'], max_adds_to_fight=2,
        enable_two_mob_kite=True, dense_mob_mode=profile.get('dense_mob_mode', False),
        three_add_nova_kill_one_then_retreat=three_add_enabled,
        three_add_max_attackers=profile.get('three_add_max_attackers', 3),
        three_add_min_hp_pct=profile.get('three_add_min_hp_pct', 40),
        three_add_min_mana=profile.get('three_add_min_mana', 180),
        three_add_continue_if_healthy=bool(profile.get('three_add_continue_if_healthy', False)),
        three_add_continue_min_hp_pct=profile.get('three_add_continue_min_hp_pct', 70),
        three_add_continue_min_mana_pct=profile.get('three_add_continue_min_mana_pct', 35),
        second_mob_engage_min_hp_pct=profile.get('second_mob_engage_min_hp_pct', 60),
        second_mob_engage_min_mana_pct=profile.get('second_mob_engage_min_mana_pct', 25),
        fire_blast_weave_enabled=bool(_init_kite_rot_kw.get('fire_blast_weave_enabled', getattr(bar, 'fire_blast_weave_enabled', False))),
        fire_blast_shatter_combo_enabled=bool(_init_kite_rot_kw.get('fire_blast_shatter_combo_enabled', getattr(bar, 'fire_blast_shatter_combo_enabled', True))),
    )
    _extra_kite_kw = {
        k: v for k, v in _init_kite_rot_kw.items()
        if k not in ('fire_blast_weave_enabled', 'fire_blast_shatter_combo_enabled')
    }
    if _extra_kite_kw:
        combat_kite_cfg = dc_replace(combat_kite_cfg, **_extra_kite_kw)

    def finish(kind, *, transition=False):
        skip_sel_ref = transition or (
            kind == 'guard'
            and bool(guard_no_logout)
            and getattr(runtime, 'command', None) != 'logout'
        )
        return ensure_safe_finish(
            runtime, after=kind, action_bar=bar,
            selection_reference=None if skip_sel_ref else selection_reference,
            guard_duration_s=0.5 if transition else guard_duration_s,
            escape_heading_fn=escape, escape_bounds_fn=active_bounds,
            combat_config=combat_kite_cfg,
            retreat_config=retreat_cfg,
            recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
            nav3d=nav, retreat_goal_world=retreat_goal_world,
            escape_paths=escape_paths, **shared,
        )

    def _active_stall_exclusions(now=None):
        t = runtime.clock() if now is None else now
        stall_exclusions[:] = [e for e in stall_exclusions if e['expires_at'] > t]
        return [
            dict(id=e['id'], map_id=e['map_id'], wx=e['wx'], wy=e['wy'], radius_yd=e['radius_yd'])
            for e in stall_exclusions
        ]

    def segment_allowed(a, b, *, ghost=False):
        now = runtime.clock()
        prune_dynamic_hazards(hazards, now)
        exclusions = (
            profile['exclusions']
            + ([] if ghost else dynamic_hazards_to_nav3d_exclusions(hazards, zone))
            + _active_stall_exclusions(now)
        )
        points = [zone_norm_to_world(*p, zone) for p in (a, b)]
        return not ((not ghost and _segment_hits_exclusion_boxes(a, b, boxes)) or path_exclusion_hits(points, map_id, exclusions))

    def planned_leg(start, target, *, ghost=False, bypass=False):
        now = runtime.clock()
        prune_dynamic_hazards(hazards, now)
        stall_ex = _active_stall_exclusions(now)
        extra_ex = ([] if ghost else dynamic_hazards_to_nav3d_exclusions(hazards, zone)) + stall_ex
        eff_slope = float(profile.get('max_slope_deg', MAX_SLOPE))
        result = nav.plan_path_norm(start, target, zone, max_slope_deg=eff_slope,
                                    epsilon_yd=0.55 if anchors else 2.0,
                                    allow_lateral_bypass=bypass or ghost or not anchors or bool(stall_ex),
                                    extra_exclusions=extra_ex,
                                    exclusions_override=([] if profile.get('skip_vmap_exclusions') else None),
                                    time_budget_s=(3.5 if bypass and not ghost else None))
        points = min_spacing_executable_waypoints(start, executable_waypoints(result), zone)
        # Verify actual endpoint connectors too, including Detour's initial snap.
        # On `bypass=True` (off-navmesh tree-root/rock rejoin), allow up to 4.5 yd initial snap
        # onto the adjacent walkable navmesh polygon instead of deadlocking in `guard_standby`.
        start_tol = yards_to_norm_radius(4.5 if (bypass or ghost) else 2.0, zone)
        end_tol = yards_to_norm_radius(5.0 if ghost else 2.0, zone)
        if (not points or world_dist(result['waypoints_norm'][0], start, ratio) > start_tol
                or world_dist(points[-1], target, ratio) > end_tol
                or not all(segment_allowed(a, b, ghost=ghost) for a, b in zip((start,) + points, points + (target,)))):
            return (), result.get('reason') if not result.get('ok') else 'unsafe_path_connector'
        return points, 'ok'

    def _multihop_rejoin_fallback(start, goal, *, corpse=False, require_origin=False, prefer_goal=False, fallback_why='no_path'):
        plan_mh = getattr(nav, 'plan_multihop_rejoin_world', None)
        if not callable(plan_mh):
            return (), fallback_why
        now = runtime.clock()
        prune_dynamic_hazards(hazards, now)
        extra_ex = ([] if corpse else dynamic_hazards_to_nav3d_exclusions(hazards, zone)) + _active_stall_exclusions(now)
        eff_slope = float(profile.get('max_slope_deg', MAX_SLOPE))
        start_w = zone_norm_to_world(*start, zone)
        route_world = profile.get('world') or ()
        if prefer_goal and not corpse:
            goal_r_idx = min(range(len(route)), key=lambda i: world_dist(goal, route[i], ratio)) if route else None
            if goal_r_idx is not None and world_dist(goal, route[goal_r_idx], ratio) <= yards_to_norm_radius(2.0, zone):
                goal_w_pt = route_world[goal_r_idx] if goal_r_idx < len(route_world) else zone_norm_to_world(*goal, zone)
            else:
                goal_w_pt = zone_norm_to_world(*goal, zone)
            wx_g, wy_g = float(goal_w_pt[0]), float(goal_w_pt[1])
            if math.isfinite(wx_g) and math.isfinite(wy_g):
                goal_cand = (
                    (wx_g, wy_g, float(goal_w_pt[2]))
                    if len(goal_w_pt) >= 3 and goal_w_pt[2] is not None and math.isfinite(float(goal_w_pt[2]))
                    else (wx_g, wy_g)
                )
                mh_goal_kw = dict(
                    map_id=map_id,
                    max_slope_deg=eff_slope,
                    epsilon_yd=0.55 if anchors else 2.0,
                    extra_exclusions=extra_ex,
                    forbidden_boxes_world=forbidden_boxes_world,
                )
                if math.hypot(wx_g - start_w[0], wy_g - start_w[1]) > 170.0:
                    mh_goal_kw['time_budget_s'] = 14.0
                mh_goal = plan_mh(start_w, [goal_cand], **mh_goal_kw)
                if isinstance(mh_goal, dict) and mh_goal.get('ok') is True and mh_goal.get('slope_ok') is True:
                    wps_w_g = mh_goal.get('waypoints_world') or ()
                    if (
                        len(wps_w_g) >= 2
                        and not any(
                            not isinstance(p, (tuple, list)) or len(p) < 2 or not all(map(math.isfinite, p[:2]))
                            for p in wps_w_g
                        )
                    ):
                        wps_n_g = tuple(world_to_zone_norm(float(p[0]), float(p[1]), zone) for p in wps_w_g)
                        if world_dist(wps_n_g[0], start, ratio) <= yards_to_norm_radius(2.5, zone):
                            pts_g = wps_n_g[1:]
                            if pts_g and all(segment_allowed(a, b, ghost=False) for a, b in zip((start,) + pts_g[:-1], pts_g)):
                                report.setdefault('multihop_rejoins', []).append(dict(
                                    corpse=False,
                                    start_world=[round(start_w[0], 2), round(start_w[1], 2)],
                                    goal_world=[round(float(v), 2) for v in (mh_goal.get('goal_world') or wps_w_g[-1])[:3]],
                                    landed_kind='resume_goal',
                                    hops=mh_goal.get('hops'),
                                    expansions=mh_goal.get('expansions'),
                                    length_yd=mh_goal.get('length_yd'),
                                    max_slope_deg=mh_goal.get('max_slope_deg'),
                                    elapsed_s=mh_goal.get('elapsed_s'),
                                    waypoints_count=len(pts_g),
                                ))
                                return pts_g, 'ok'
        cand_entries = []

        def _add_candidate(world_pt, kind, ref_idx):
            wx, wy = float(world_pt[0]), float(world_pt[1])
            if not (math.isfinite(wx) and math.isfinite(wy)):
                return
            for existing_pt, _, _ in cand_entries:
                if math.hypot(wx - existing_pt[0], wy - existing_pt[1]) <= 1.5:
                    return
            if len(world_pt) >= 3 and world_pt[2] is not None and math.isfinite(float(world_pt[2])):
                pt = (wx, wy, float(world_pt[2]))
            else:
                pt = (wx, wy)
            cand_entries.append((pt, kind, ref_idx))

        if corpse:
            _add_candidate(zone_norm_to_world(*goal, zone), 'corpse_goal', None)
            near_corpse_r = yards_to_norm_radius(25.0, zone)
            for r_idx in sorted(range(len(route)), key=lambda i: world_dist(goal, route[i], ratio)):
                if world_dist(goal, route[r_idx], ratio) > near_corpse_r:
                    break
                r_pt = route_world[r_idx] if r_idx < len(route_world) else zone_norm_to_world(*route[r_idx], zone)
                _add_candidate(r_pt, 'corpse_near_route', r_idx)
        else:
            sorted_route_indices = sorted(
                range(len(route)),
                key=lambda i: world_dist(start, route[i], ratio),
            )
            chosen_route_indices = list(sorted_route_indices[:5])
            for r_idx in sorted_route_indices[5:]:
                if len(chosen_route_indices) >= 8:
                    break
                if all(world_dist(route[r_idx], route[prev], ratio) >= yards_to_norm_radius(35.0, zone) for prev in chosen_route_indices):
                    chosen_route_indices.append(r_idx)
            for r_idx in chosen_route_indices:
                r_pt = route_world[r_idx] if r_idx < len(route_world) else zone_norm_to_world(*route[r_idx], zone)
                _add_candidate(r_pt, 'route', r_idx)
            if route:
                r0_pt = route_world[0] if route_world else zone_norm_to_world(*route[0], zone)
                _add_candidate(r0_pt, 'route', 0)
            _add_candidate(zone_norm_to_world(*goal, zone), 'goal', None)
            if (
                escape_world_goal is not None
                and math.hypot(
                    float(escape_world_goal[0]) - start_w[0],
                    float(escape_world_goal[1]) - start_w[1],
                ) > 25.0
            ):
                _add_candidate(escape_world_goal, 'escape', None)
            if (
                safe_anchor_world is not None
                and math.hypot(
                    float(safe_anchor_world[0]) - start_w[0],
                    float(safe_anchor_world[1]) - start_w[1],
                ) > 25.0
            ):
                _add_candidate(safe_anchor_world, 'escape', None)
            for a_idx, anc in enumerate(anchors):
                _add_candidate(zone_norm_to_world(*anc, zone), 'anchor', a_idx)
            cand_entries.sort(
                key=lambda item: math.hypot(item[0][0] - start_w[0], item[0][1] - start_w[1])
            )

        if not cand_entries:
            return (), fallback_why

        mh_kw = dict(
            map_id=map_id,
            max_slope_deg=eff_slope,
            epsilon_yd=0.55 if anchors else 2.0,
            extra_exclusions=extra_ex,
            forbidden_boxes_world=forbidden_boxes_world,
        )
        if math.hypot(cand_entries[0][0][0] - start_w[0], cand_entries[0][0][1] - start_w[1]) > 170.0:
            mh_kw['time_budget_s'] = 14.0
        mh = plan_mh(start_w, [c[0] for c in cand_entries], **mh_kw)
        if not isinstance(mh, dict) or mh.get('ok') is not True or mh.get('slope_ok') is not True:
            return (), fallback_why
        wps_w = mh.get('waypoints_world') or ()
        if (
            len(wps_w) < 2
            or any(not isinstance(p, (tuple, list)) or len(p) < 2 or not all(map(math.isfinite, p[:2])) for p in wps_w)
        ):
            return (), fallback_why
        wps_n = tuple(world_to_zone_norm(float(p[0]), float(p[1]), zone) for p in wps_w)
        if world_dist(wps_n[0], start, ratio) > yards_to_norm_radius(2.5, zone):
            return (), fallback_why
        pts = wps_n[1:]
        if not pts or not all(segment_allowed(a, b, ghost=corpse) for a, b in zip((start,) + pts[:-1], pts)):
            return (), fallback_why

        tol_norm = yards_to_norm_radius(2.0, zone)
        g_idx = mh.get('goal_index')
        landed_kind = None
        if not corpse and isinstance(g_idx, int) and 0 <= g_idx < len(cand_entries):
            landed_kind, ref_idx = cand_entries[g_idx][1], cand_entries[g_idx][2]
            if landed_kind == 'anchor':
                raw_tail = anchors[ref_idx + 1:] + (goal,)
                tail_targets = []
                prev_pt = pts[-1]
                for t_pt in raw_tail:
                    if world_dist(prev_pt, t_pt, ratio) > tol_norm:
                        tail_targets.append(t_pt)
                        prev_pt = t_pt
                if tail_targets:
                    tail_pts, _ = plan_anchored_path(pts[-1], tail_targets, planned_leg)
                    if not tail_pts:
                        return (), fallback_why
                    pts = pts + tail_pts
            elif landed_kind == 'escape':
                if world_dist(pts[-1], goal, ratio) > yards_to_norm_radius(4.0, zone):
                    tail_pts, _ = planned_leg(pts[-1], goal)
                    if not tail_pts:
                        return (), fallback_why
                    pts = pts + tail_pts
            elif (
                landed_kind == 'route'
                and require_origin
                and ref_idx is not None
                and ref_idx != 0
                and len(route) >= 4
                and world_dist(goal, route[0], ratio) <= yards_to_norm_radius(4.0, zone)
            ):
                arc = (
                    route[ref_idx + 1:] + (route[0],)
                    if ref_idx >= len(route) // 2
                    else tuple(reversed(route[:ref_idx]))
                )
                if arc and all(segment_allowed(a, b) for a, b in zip((pts[-1],) + arc[:-1], arc)):
                    pts = pts + arc

        report.setdefault('multihop_rejoins', []).append(dict(
            corpse=bool(corpse),
            start_world=[round(start_w[0], 2), round(start_w[1], 2)],
            goal_world=[round(float(v), 2) for v in (mh.get('goal_world') or wps_w[-1])[:3]],
            landed_kind=landed_kind,
            hops=mh.get('hops'),
            expansions=mh.get('expansions'),
            length_yd=mh.get('length_yd'),
            max_slope_deg=mh.get('max_slope_deg'),
            elapsed_s=mh.get('elapsed_s'),
            waypoints_count=len(pts),
        ))
        return pts, 'ok'

    def _try_graveyard_exit_3d(start, goal):
        gy_meta = {}
        eff_slope = float(profile.get('max_slope_deg', MAX_SLOPE))
        pts, why = _find_graveyard_exit_3d_path(
            start,
            goal,
            zone=zone,
            nav=nav,
            map_id=map_id,
            max_slope_deg=eff_slope,
            planned_leg_fn=lambda a, b: planned_leg(a, b, ghost=True),
            segment_allowed_fn=lambda a, b: segment_allowed(a, b, ghost=True),
            exclusions=_active_stall_exclusions(),
            meta_out=gy_meta,
        )
        if pts:
            report.setdefault('graveyard_exit_3d', []).append(gy_meta)
        return pts, why

    def _try_ghost_water_crossing(start, goal):
        """Plan 3D Detour + declarative ghost water-walk bridge for coastal/island graveyards."""
        crossings = profile.get('ghost_water_crossings') or ()
        if not crossings:
            return (), 'no_ghost_water_crossing'
        tol = yards_to_norm_radius(2.0, zone)
        for item in crossings:
            near_xy = item.get('from_near_world_xy')
            isl_xy = item.get('island_shore_world')
            main_xy = item.get('mainland_shore_world')
            if not (near_xy and isl_xy and main_xy):
                continue
            rad_yd = float(item.get('radius_yd', 80.0))
            near_n = world_to_zone_norm(float(near_xy[0]), float(near_xy[1]), zone)
            if world_dist(start, near_n, ratio) > yards_to_norm_radius(rad_yd, zone):
                continue
            isl_n = world_to_zone_norm(float(isl_xy[0]), float(isl_xy[1]), zone)
            main_n = world_to_zone_norm(float(main_xy[0]), float(main_xy[1]), zone)
            leg1 = ()
            d_start_isl = world_dist(start, isl_n, ratio)
            d_start_main = world_dist(start, main_n, ratio)
            start_w = zone_norm_to_world(*start, zone)
            on_open_water = (
                hasattr(nav, 'estimate_ground_z')
                and nav.estimate_ground_z(start_w[0], start_w[1], map_id=map_id) is None
            )
            already_crossing = on_open_water or (d_start_main <= d_start_isl)
            if not already_crossing and d_start_isl > tol:
                leg1, why1 = planned_leg(start, isl_n, ghost=True, bypass=True)
                if not leg1:
                    continue
            leg2, why2 = planned_leg(main_n, goal, ghost=True, bypass=True)
            if not leg2:
                # Corpse may sit on a small ridge; WoW triggers resurrect popup within ~35 yd.
                main_w = zone_norm_to_world(*main_n, zone)
                goal_w = zone_norm_to_world(*goal, zone)
                seg_d = math.hypot(goal_w[0] - main_w[0], goal_w[1] - main_w[1])
                if seg_d > 26.0:
                    ux = (main_w[0] - goal_w[0]) / seg_d
                    uy = (main_w[1] - goal_w[1]) / seg_d
                    for so_yd in (20.0, 26.0):
                        so_n = world_to_zone_norm(goal_w[0] + ux * so_yd, goal_w[1] + uy * so_yd, zone)
                        leg2, why2 = planned_leg(main_n, so_n, ghost=True, bypass=True)
                        if leg2:
                            break
            if not leg2:
                continue
            merged = list(leg1)
            bridge_pts = (main_n, *leg2) if already_crossing else (isl_n, main_n, *leg2)
            for pt_n in bridge_pts:
                if not merged or world_dist(merged[-1], pt_n, ratio) > tol:
                    merged.append(pt_n)
            report.setdefault('ghost_water_crossings', []).append(dict(
                name=item.get('name') or 'ghost_water_crossing',
                leg1_wps=len(leg1),
                leg2_wps=len(leg2),
                total_wps=len(merged),
            ))
            return tuple(merged), 'ok'
        return (), 'no_ghost_water_crossing'

    def _try_ghost_via_anchor_2hop(start, goal):
        """Generic 2-hop ghost routing via profile's escape/entry road anchors when a cliff/ridge
        blocks the straight graveyard->corpse line (e.g. Duskwood GY -> Darkshire road -> corpse)."""
        via_cands = []
        esc_w = profile.get('escape_world_xy')
        if isinstance(esc_w, (list, tuple)) and len(esc_w) >= 2:
            via_cands.append(world_to_zone_norm(float(esc_w[0]), float(esc_w[1]), zone))
        for ep in (escape_paths or ()):
            ep_pts = ep.get('waypoints_world') if isinstance(ep, dict) else ep
            if isinstance(ep_pts, (list, tuple)) and ep_pts:
                tail = ep_pts[-1]
                if isinstance(tail, (list, tuple)) and len(tail) >= 2:
                    via_cands.append(world_to_zone_norm(float(tail[0]), float(tail[1]), zone))
        for ep in (profile.get('entry_paths') or ()):
            ep_pts = ep.get('waypoints_world') if isinstance(ep, dict) else ep
            if isinstance(ep_pts, (list, tuple)):
                for pt in ep_pts:
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                        via_cands.append(world_to_zone_norm(float(pt[0]), float(pt[1]), zone))
        for ap in (anchors or ()):
            via_cands.append(ap)
        seen_via = []
        for cand in via_cands:
            if any(world_dist(cand, prev, ratio) <= yards_to_norm_radius(10.0, zone) for prev in seen_via):
                continue
            seen_via.append(cand)
            via_pts, via_why = plan_anchored_path(
                start, (cand, goal), lambda a, b: planned_leg(a, b, ghost=True)
            )
            if via_pts:
                return via_pts, via_why
        return (), 'no_ghost_via_anchor'

    def connector(start, goal, *, corpse=False, require_origin=False, prefer_goal=False, bypass=False):
        if not anchors:
            pts, why = planned_leg(start, goal, ghost=corpse, bypass=bypass)
            if pts:
                return pts, why
            if corpse:
                gw_pts, gw_why = _try_ghost_water_crossing(start, goal)
                if gw_pts:
                    return gw_pts, gw_why
                via_pts, via_why = _try_ghost_via_anchor_2hop(start, goal)
                if via_pts:
                    return via_pts, via_why
                gy_pts, gy_why = _try_graveyard_exit_3d(start, goal)
                if gy_pts:
                    return gy_pts, gy_why
            if not corpse and prefer_goal and hazards and not bypass:
                pts, why = planned_leg(start, goal, bypass=True)
                if pts:
                    return pts, why
            return _multihop_rejoin_fallback(
                start, goal, corpse=corpse, require_origin=require_origin,
                prefer_goal=prefer_goal, fallback_why=why,
            )
        road = profile.get('road_recovery')
        join = profile.get('road_join')
        tol = yards_to_norm_radius(2.0, zone)

        def _dedup_targets(raw_targets):
            unique_pts = []
            for pt in raw_targets:
                if world_dist(unique_pts[-1] if unique_pts else start, pt, ratio) > tol:
                    unique_pts.append(pt)
            return unique_pts

        # Prefer verified west-road `road_join` corridor whenever starting inside its capture radius
        # (e.g. after retreating to the west road) before attempting any direct diagonal cut.
        if not corpse and join and world_dist(start, world_to_zone_norm(*join['near_world_xy'], zone), ratio) <= yards_to_norm_radius(join['radius_yd'], zone):
            join_via = tuple(world_to_zone_norm(*pt, zone) for pt in join['via_world_xy'])
            if join_via:
                nearest_via = min(range(len(join_via)), key=lambda i: world_dist(start, join_via[i], ratio))
                candidates = []
                if prefer_goal:
                    nearest_goal_via = min(range(len(join_via)), key=lambda i: world_dist(goal, join_via[i], ratio))
                    if nearest_via <= nearest_goal_via < len(join_via) - 1:
                        candidates.append(join_via[nearest_via:nearest_goal_via + 1])
                        if nearest_goal_via > nearest_via:
                            candidates.append(join_via[nearest_via:nearest_goal_via])
                candidates.append(join_via[nearest_via:])
                if nearest_via > 0:
                    candidates.append(join_via)
                for cand_via in candidates:
                    cand_targets = _dedup_targets(cand_via + (goal,))
                    if cand_targets:
                        pts, why = plan_anchored_path(start, cand_targets, planned_leg)
                        if pts:
                            return pts, why
                        if prefer_goal:
                            pts, why = plan_anchored_path(start, cand_targets, lambda a, b: planned_leg(a, b, bypass=True))
                            if pts:
                                return pts, why
        if not corpse and prefer_goal:
            direct, why = planned_leg(start, goal, bypass=bypass)
            if direct:
                return direct, why
            if hazards and not bypass:
                direct, why = planned_leg(start, goal, bypass=True)
                if direct:
                    return direct, why
            mh_pts, mh_why = _multihop_rejoin_fallback(
                start, goal, corpse=False, require_origin=False, prefer_goal=True, fallback_why=why,
            )
            if mh_pts:
                return mh_pts, mh_why
        # From Chillwind/ghost start use Road then Point 15. Near the site try the
        # local connector first; if rejected, reattach via the known road anchors.
        if not corpse and world_dist(start, goal, ratio) < yards_to_norm_radius(95, zone):
            direct, why = planned_leg(start, goal, bypass=bypass)
            if direct:
                return direct, why
        if not corpse and len(route) >= 4 and world_dist(goal, route[0], ratio) <= yards_to_norm_radius(4, zone):
            nearest_idx = min(range(len(route)), key=lambda i: world_dist(start, route[i], ratio))
            if nearest_idx != 0 and world_dist(start, route[nearest_idx], ratio) <= yards_to_norm_radius(120, zone):
                arc = (
                    route[nearest_idx + 1:] + (route[0],)
                    if nearest_idx >= len(route) // 2
                    else tuple(reversed(route[:nearest_idx]))
                )
                lead = ()
                if world_dist(start, route[nearest_idx], ratio) > yards_to_norm_radius(2.0, zone):
                    lead, _ = planned_leg(start, route[nearest_idx], bypass=True)
                    if not lead and segment_allowed(start, route[nearest_idx]):
                        lead = (route[nearest_idx],)
                candidate_arc = lead + arc
                if candidate_arc and all(segment_allowed(a, b) for a, b in zip((start,) + candidate_arc[:-1], candidate_arc)):
                    return candidate_arc, 'ok'
        targets = anchors if world_dist(start, anchors[0], ratio) < world_dist(start, anchors[-1], ratio) else anchors[-1:]
        if road and world_dist(start, world_to_zone_norm(*road['near_world_xy'], zone), ratio) <= yards_to_norm_radius(road['radius_yd'], zone):
            via_raw = road['via_world_xy']
            if via_raw and isinstance(via_raw[0], (int, float)):
                via_raw = [via_raw]
            targets = tuple(world_to_zone_norm(*pt, zone) for pt in via_raw) + anchors[road.get('skip_anchors', 0):]
        corpse_reattach = profile.get('corpse_reattach')
        if corpse and corpse_reattach and world_dist(goal, world_to_zone_norm(*corpse_reattach['near_world_xy'], zone), ratio) <= yards_to_norm_radius(corpse_reattach['radius_yd'], zone):
            targets = anchors[:-1] + tuple(world_to_zone_norm(*pt, zone) for pt in corpse_reattach['via_world_xy'])
            return plan_anchored_path(start, targets, lambda a, b: planned_leg(a, b, ghost=True))
        if corpse:
            idx = min(range(len(route)), key=lambda i: world_dist(goal, route[i], ratio))
            arc = route[:idx + 1] if idx <= len(route) // 2 else (route[0],) + tuple(reversed(route[idx:]))
            nearest_arc = min(range(len(arc)), key=lambda i: world_dist(start, arc[i], ratio))
            if world_dist(start, arc[nearest_arc], ratio) <= yards_to_norm_radius(28, zone):
                targets = tuple(arc[nearest_arc:])
            else:
                targets = targets + tuple(arc)
        appended_corpse_goal = False
        corpse_dist = world_dist(targets[-1], goal, ratio) if corpse else None
        corpse_in_box = bool(corpse and _segment_hits_exclusion_boxes(goal, goal, boxes))
        if not corpse or (
            corpse_dist > yards_to_norm_radius(20, zone)
            and not (corpse_in_box and corpse_dist <= yards_to_norm_radius(33, zone))
        ):
            targets = targets + (goal,)
            appended_corpse_goal = bool(corpse)
        unique = _dedup_targets(targets)
        pts, why = plan_anchored_path(start, unique, lambda a, b: planned_leg(a, b, ghost=corpse))
        if (not pts and appended_corpse_goal and len(unique) >= 2
                and world_dist(unique[-2], goal, ratio) <= yards_to_norm_radius(33, zone)):
            pts, why = plan_anchored_path(start, unique[:-1], lambda a, b: planned_leg(a, b, ghost=True))
        if not pts and appended_corpse_goal and len(unique) >= 2:
            # Corpse may sit on a rock/tree-root navmesh hole; WoW triggers the resurrect popup
            # within ~35 yd, so try landing 22-28 yd short of `goal` toward `unique[-2]`.
            prev_w = zone_norm_to_world(*unique[-2], zone)
            goal_w = zone_norm_to_world(*goal, zone)
            seg_d = math.hypot(goal_w[0] - prev_w[0], goal_w[1] - prev_w[1])
            if seg_d > 24.0:
                ux = (prev_w[0] - goal_w[0]) / seg_d
                uy = (prev_w[1] - goal_w[1]) / seg_d
                for standoff_yd in (22.0, 28.0):
                    if standoff_yd >= seg_d - 2.0:
                        continue
                    standoff_pt = world_to_zone_norm(
                        goal_w[0] + ux * standoff_yd,
                        goal_w[1] + uy * standoff_yd,
                        zone,
                    )
                    pts, why = plan_anchored_path(
                        start, tuple(unique[:-1]) + (standoff_pt,), lambda a, b: planned_leg(a, b, ghost=True)
                    )
                    if pts:
                        break
        if not pts and corpse:
            direct_c, direct_why = planned_leg(start, goal, ghost=True)
            if direct_c:
                return direct_c, direct_why
            via_pts, via_why = _try_ghost_via_anchor_2hop(start, goal)
            if via_pts:
                return via_pts, via_why
        if not pts:
            mh_pts, mh_why = _multihop_rejoin_fallback(
                start, goal, corpse=corpse, require_origin=require_origin, fallback_why=why,
            )
            if mh_pts:
                return mh_pts, mh_why
            if corpse:
                gy_pts, gy_why = _try_graveyard_exit_3d(start, goal)
                if gy_pts:
                    return gy_pts, gy_why
            return mh_pts, mh_why
        return pts, why

    def config(points, bounds, *, laps, approach=False, route_leg_allowed=None, arrival_radius=None,
               bounds_exclusions=None):
        slow_push = bool(
            profile.get('slow_push_approach', False)
            if approach
            else profile.get('slow_push_patrol', False)
        )
        slow_step_s = float(
            profile.get('slow_push_approach_step_s', 1.05)
            if approach
            else profile.get('slow_push_step_s', 1.25)
        )
        eff_route_leg_allowed = segment_allowed if route_leg_allowed is None else route_leg_allowed
        eff_bounds_exclusions = boxes if bounds_exclusions is None else bounds_exclusions
        eff_arrival_radius = (
            yards_to_norm_radius(1.25 if approach and anchors else 4, zone)
            if arrival_radius is None
            else arrival_radius
        )
        _rest_hp = int(profile.get('rest_hp_pct', RestPolicyConfig.min_hp_pct))
        _rest_mp = int(profile.get('rest_mana_pct', RestPolicyConfig.min_mana_pct))
        _rest_min_mana = int(profile.get('rest_min_mana', RestPolicyConfig.min_mana))
        _rest_target_hp = int(profile.get('rest_target_hp_pct', max(RestPolicyConfig.target_hp_pct, _rest_hp)))
        _rest_target_mp = int(profile.get('rest_target_mana_pct', RestPolicyConfig.target_mana_pct))
        _rest_sync = str(profile.get('rest_sync_mode', RestPolicyConfig.rest_sync_mode))
        _rest_cfg = RestPolicyConfig(
            min_hp_pct=_rest_hp,
            min_mana=_rest_min_mana,
            min_mana_pct=_rest_mp,
            mp_trigger_pct=_rest_mp,
            target_hp_pct=_rest_target_hp,
            target_mana_pct=_rest_target_mp,
            rest_sync_mode=_rest_sync,
        )
        return PatrolConfig(
            waypoints=points, zone_hash=zone, bounds_box=bounds, bounds_exclusions=eff_bounds_exclusions,
            allowed_subzones=None, time_budget_s=max(0.01, deadline - runtime.clock()),
            no_gain_limit_s=420, return_to_field_radius=0.0, max_laps=laps,
            stop_at_level=stop_at_level, nav3d=nav, route_leg_allowed=eff_route_leg_allowed,
            route_leg_replan=lambda a, b: planned_leg(a, b, bypass=True)[0],
            arrival_radius=eff_arrival_radius,
            walk_y_rate=7 * yards_to_norm_radius(1, zone), action_bar=bar,
            wand_finisher_config=wand_cfg,
            counterspell_config=counterspell_cfg,
            enable_loot=True, loot_budget_s=profile['loot_budget_s'], skip_loot_when_bags_full=True,
            use_consumables=True, enable_nameplate_scan=True,
            nameplate_scan_interval_s=0.25 if slow_push else PatrolConfig.nameplate_scan_interval_s,
            tab_interval_s=0.45 if slow_push else PatrolConfig.tab_interval_s,
            enable_chase_rng0=not (profile.get('disable_chase') or (approach and anchors)),
            chase_rng0_budget_s=2.5, enable_cautious_scan=False,
            slow_push_clear=slow_push,
            slow_push_step_s=slow_step_s,
            slow_push_close_in_s=float(profile.get('slow_push_close_in_s', PatrolConfig.slow_push_close_in_s)),
            skip_arrival_settle=bool(not approach and profile.get('skip_arrival_settle', False)),
            cruise_heading_tolerance=float(
                profile.get('cruise_heading_tolerance', PatrolConfig.cruise_heading_tolerance)
            ),
            fight_budget_s=profile.get('fight_budget_s', PatrolConfig.fight_budget_s),
            hazard_avoid_s=profile.get('hazard_durations_s', (PatrolConfig.hazard_avoid_s,))[0],
            hazard_avoid_durations_s=tuple(profile.get('hazard_durations_s', PatrolConfig.hazard_avoid_durations_s)),
            hazard_avoid_radii_yd=tuple(profile.get('hazard_radii_yd', PatrolConfig.hazard_avoid_radii_yd)),
            severe_hazard_durations_s=tuple(profile.get('severe_hazard_durations_s') or ()),
            severe_hazard_radii_yd=tuple(profile.get('severe_hazard_radii_yd') or ()),
            retreat_reattach_dist_yd=float(
                profile.get('retreat_reattach_dist_yd', 30.0 if profile.get('road_join') else 0.0)
            ),
            mana_gem_sync=(
                bool(profile['sync_mana_gem'])
                if 'sync_mana_gem' in profile
                else bool(
                    getattr(bar, 'mana_gem_enabled', False)
                    and getattr(bar, 'mana_gem_key', None) is not None
                    and getattr(bar, 'conjure_mana_gem_key', None) is not None
                )
            ),
            policy_config=BotPolicyConfig(
                rest=_rest_cfg,
                combat=combat_kite_cfg,
                retreat=retreat_cfg,
            ),
            target_policy=TargetPolicy(
                min_level=profile['target_levels'][0], max_level=profile['target_levels'][1],
                max_health=profile['target_hp'], require_ordinary=True, allow_rare=True,
                excluded_name_hashes=(
                    frozenset(
                        set(TargetPolicy().excluded_name_hashes)
                        | {
                            name_hash(str(m))
                            for m in (profile.get('excluded_mob_names') or ())
                            if str(m).strip()
                        }
                    )
                    if profile.get('excluded_mob_names')
                    else TargetPolicy().excluded_name_hashes
                ),
                min_player_hp_pct=_rest_cfg.min_hp_pct,
                min_player_mana=_rest_cfg.min_mana,
                min_player_mana_pct=_rest_cfg.min_mana_pct,
                rest_sync_mode=_rest_cfg.rest_sync_mode,
                max_target_level_delta=profile['pull_delta']),
        )

    last_reconciled_level = [0]

    def _recompose_rotation_for_state(cur_st, *, reason):
        nonlocal bar, wand_cfg, counterspell_cfg, combat_kite_cfg, resolved_rot
        if not isinstance(cur_st, dict):
            return []
        raw_lvl = cur_st.get('level')
        cur_lvl = (
            int(raw_lvl)
            if (raw_lvl is not None and not isinstance(raw_lvl, bool) and int(raw_lvl) > 0)
            else None
        )
        has_known = ('known_spells' in cur_st and cur_st.get('known_spells') is not None)
        cur_known = cur_st.get('known_spells') if has_known else None

        from .parity_gate import SPELL_BITS_OBSERVABLE_IDS as _SPELL_BITS_OBS
        _known_set = {
            int(x)
            for x in (cur_known or ())
            if isinstance(x, (int, float)) and not isinstance(x, bool)
        }
        _known_partial = (
            cur_st.get('spell_bits') is not None
            and not bool(_known_set - _SPELL_BITS_OBS)
        )

        prev_bar = bar
        new_resolved = resolve_combat_rotation_config(
            level=cur_lvl,
            known_spells=cur_known,
            known_spells_partial=_known_partial,
            zone_profile=profile,
            overrides=cli_rotation_overrides or None,
        )
        new_bar = new_resolved['effective_bar']
        new_bar, _act = reconcile_action_bar_with_live_known_spells(
            new_bar, cur_st, profile=profile,
        )
        # Keep HR-039 tier/zone/known_spells disables authoritative after Iron Law #2 reconcile.
        _flags = new_resolved['effective_flags']
        _bar_fix = {}
        if not _flags.get('icy_veins_enabled', False) and new_bar.icy_veins_key is not None:
            _bar_fix['icy_veins_key'] = None
        if not _flags.get('ice_barrier_enabled', False) and new_bar.ice_barrier_key is not None:
            _bar_fix['ice_barrier_key'] = None
        if not _flags.get('cold_snap_enabled', False) and new_bar.cold_snap_key is not None:
            _bar_fix['cold_snap_key'] = None
        if not _flags.get('water_elemental_enabled', False) and new_bar.water_elemental_key is not None:
            _bar_fix['water_elemental_key'] = None
        if not _flags.get('counterspell_enabled', False) and new_bar.counterspell_key is not None:
            _bar_fix['counterspell_key'] = None
        if _bar_fix:
            new_bar = dc_replace(new_bar, **_bar_fix)

        # Record any spell keys promoted from None -> active across recomposition (e.g. level-up).
        _activated_list = list(_act)
        if prev_bar is not None:
            for _kf in (
                'blink_key',
                'icy_veins_key',
                'evocation_key',
                'cone_of_cold_key',
                'cold_snap_key',
                'water_elemental_key',
                'ice_block_key',
                'ice_barrier_key',
                'mage_armor_key',
                'counterspell_key',
                'mana_gem_key',
                'conjure_mana_gem_key',
            ):
                if getattr(prev_bar, _kf, None) is None and getattr(new_bar, _kf, None) is not None:
                    if _kf not in _activated_list:
                        _activated_list.append(_kf)

        bar = new_bar
        wand_cfg = new_resolved['effective_wand_cfg']
        counterspell_cfg = new_resolved['effective_counterspell_cfg']
        _kite_kw = dict(new_resolved.get('effective_kite_kwargs') or {})
        if _kite_kw:
            combat_kite_cfg = dc_replace(combat_kite_cfg, **_kite_kw)
        resolved_rot = new_resolved
        report['resolved_rotation'] = new_resolved['summary']
        if reason != 'startup':
            report.setdefault('resolved_rotation_events', []).append(dict(
                level=cur_lvl or 0,
                reason=reason,
                resolved_tier=new_resolved['resolved_tier'],
                applied_layers=list(new_resolved['applied_layers']),
                gated_unlearned_spells=list(new_resolved['gated_unlearned_spells']),
                flags=dict(_flags),
            ))
        return _activated_list

    def _reconcile_bar_ooc(cur_st, *, reason):
        if not isinstance(cur_st, dict) or cur_st.get('dead') or cur_st.get('combat'):
            return
        cur_lvl = int(cur_st.get('level') or 0)
        if reason != 'startup' and cur_lvl <= last_reconciled_level[0]:
            return
        _act = _recompose_rotation_for_state(cur_st, reason=reason)
        if cur_lvl > last_reconciled_level[0]:
            last_reconciled_level[0] = cur_lvl
        rec_box = report.setdefault('live_ability_reconcile', dict(activated=[]))
        existing = list(rec_box.get('activated') or ())
        for field_name in _act:
            if field_name not in existing:
                existing.append(field_name)
        rec_box['activated'] = existing
        if reason != 'startup':
            report.setdefault('live_ability_reconcile_events', []).append(dict(
                level=cur_lvl,
                reason=reason,
                activated=list(_act),
            ))

    def patrol(points, bounds, laps, *, approach=False, route_leg_allowed=None, arrival_radius=None,
               bounds_exclusions=None):
        try:
            result = run_patrol(
                runtime,
                config(
                    points,
                    bounds,
                    laps=laps,
                    approach=approach,
                    route_leg_allowed=route_leg_allowed,
                    arrival_radius=arrival_radius,
                    bounds_exclusions=bounds_exclusions,
                ),
                escape_heading_fn=escape,
                escape_bounds_fn=active_bounds, dynamic_hazards=hazards,
                shared_cast_timer=timer, retreat_goal_world=retreat_goal_world,
                escape_paths=escape_paths, atlas_reporter=eff_atlas_reporter, **shared,
            )
        except RuntimeError as exc:
            if 'waiting for advancing game frames' not in str(exc):
                raise
            # The patrol has released its input leases and persisted its partial
            # receipt. Only retry after live observation is restored.
            result = dict(runtime.report.get('patrol', {}), result='observation_retry', error=str(exc))
        pat_final_st = result.get('final') if isinstance(result, dict) else None
        if isinstance(pat_final_st, dict) and int(pat_final_st.get('level') or 0) > last_reconciled_level[0]:
            _reconcile_bar_ooc(pat_final_st, reason='level_up')
        report['approach' if approach else 'patrol'].append(result)
        if eff_atlas_reporter is not None and hasattr(eff_atlas_reporter, 'stats'):
            report['atlas_hazards'] = eff_atlas_reporter.stats()
        if isinstance(getattr(runtime, 'report', None), dict):
            runtime.persist(force=True)
        return result

    def task():
        nonlocal bar, active_bounds, marched
        if enforce_parity_gate and not parity_result['ok']:
            return 'parity_gate_failed'
        entry_info = (runtime.report.get('enter') if isinstance(getattr(runtime, 'report', None), dict) else None)
        entry_state = entry_info.get('state') if isinstance(entry_info, dict) else None
        initial_prev_hp = entry_state.get('health') if isinstance(entry_state, dict) else None
        initial_state = None
        # HR-005: First-frame combat self-defense BEFORE any 3D path planning, nav check, conjuring, or rest.
        if runtime.running and runtime.clock() < deadline:
            initial_state = runtime.wait_ready(allow_ui_open=True)
            if not initial_state.get('dead'):
                durability_guard.observe_alive_state(initial_state, runtime.clock())
                report['durability_guard'] = durability_guard.snapshot()
            _activated_spells = _recompose_rotation_for_state(
                initial_state, reason='startup',
            )
            _init_lvl = int(initial_state.get('level') or 0)
            if _init_lvl > last_reconciled_level[0]:
                last_reconciled_level[0] = _init_lvl
            report['live_ability_reconcile'] = dict(activated=list(_activated_spells))
            eff_expected_hp = (
                expected_max_health
                if expected_max_health is not None
                else durability_guard.baseline_max_health
            )
            _under_attack_initial = (
                not initial_state.get('dead')
                and is_under_attack(initial_state, prev_hp=initial_prev_hp)
            )
            _observed_action_slots = None
            if (
                not initial_state.get('dead')
                and not initial_state.get('combat')
                and not _under_attack_initial
                and initial_state.get('consumable_sync_telemetry') is True
                and hasattr(runtime, 'read')
            ):
                from .action_bar_sync import collect_live_action_slot_snapshot

                _slot_snap_aborted = [False]

                def _read_ooc_slot_frame():
                    if not runtime.running or runtime.clock() >= deadline:
                        _slot_snap_aborted[0] = True
                        return initial_state
                    try:
                        st_now = runtime.read()
                    except Exception:
                        _slot_snap_aborted[0] = True
                        return initial_state
                    if isinstance(st_now, dict) and (
                        st_now.get('dead')
                        or st_now.get('combat')
                        or is_under_attack(st_now, prev_hp=initial_state.get('health'))
                    ):
                        _slot_snap_aborted[0] = True
                    return st_now

                _snap_timeout_s = min(1.8, max(0.0, deadline - runtime.clock()))
                if _snap_timeout_s > 0.0:
                    _slot_snap = collect_live_action_slot_snapshot(
                        _read_ooc_slot_frame,
                        timeout_s=_snap_timeout_s,
                        clock=(lambda: (deadline + 1.0) if _slot_snap_aborted[0] else runtime.clock()),
                        sleep=runtime.sleep,
                    )
                    _observed_action_slots = _slot_snap.get('observed_slots') or None
                    report['live_action_slot_snapshot'] = dict(
                        ok=bool(_slot_snap.get('ok')),
                        complete=bool(_slot_snap.get('complete')),
                        aborted=bool(_slot_snap_aborted[0]),
                        observed_count=len(_slot_snap.get('observed_slots') or {}),
                        missing_slots=list(_slot_snap.get('missing_slots') or ()),
                        elapsed_s=float(_slot_snap.get('elapsed_s') or 0.0),
                    )
                    _latest_snap = _slot_snap.get('latest_state')
                    if isinstance(_latest_snap, dict) and _latest_snap:
                        initial_state = _latest_snap
                        _under_attack_initial = (
                            not initial_state.get('dead')
                            and is_under_attack(initial_state, prev_hp=initial_prev_hp)
                        )
            if (
                not _under_attack_initial
                and not initial_state.get('dead')
                and not initial_state.get('combat')
                and initial_state.get('nameplate_cvar_telemetry')
                and not initial_state.get('enemy_nameplates_on')
                and hasattr(runtime, 'tap_key')
                and getattr(runtime, 'allow_live_window_ops', True)
            ):
                from .constants import VK_V
                try:
                    runtime.tap_key(VK_V, duration=0.06)
                    runtime.sleep(0.25)
                    healed_np = runtime.wait_ready(timeout=2.0)
                    if isinstance(healed_np, dict) and healed_np:
                        initial_state = healed_np
                        report['startup_nameplate_v_auto_healed'] = bool(healed_np.get('enemy_nameplates_on'))
                except Exception:
                    pass
            live_parity = validate_live_character_parity(
                initial_state,
                profile_name=profile['name'],
                expected_max_health=eff_expected_hp,
                action_bar=bar,
                baseline_store_path=durability_guard.baseline_store_path,
                observed_action_slots=_observed_action_slots,
            )
            report['live_char_parity'] = live_parity
            if isinstance(live_parity, dict):
                report['milestone_mail_gate'] = (live_parity.get('checks') or {}).get('milestone_mail')
            if _under_attack_initial:
                guard_rec = finish('guard', transition=True)
                report['initial_combat_guard'] = guard_rec
                report['transition_guard'] = guard_rec
                initial_state = None
                if guard_rec.get('result') not in ('guard_completed', 'player_dead'):
                    return 'approach_combat_unresolved'
            elif (
                enforce_parity_gate
                and not recovery_only
                and not initial_state.get('dead')
                and not initial_state.get('combat')
                and isinstance(live_parity, dict)
                and live_parity.get('ok') is False
            ):
                if isinstance(getattr(runtime, 'report', None), dict):
                    runtime.persist(force=True)
                return 'live_char_parity_failed'
        if not nav.available():
            return 'navigation_unavailable'
        # C1-8: Pre-warm Detour3DNavigator._z_cache for retreat anchors while OOC so the
        # first in-combat 3D retreat hits the warm cache instead of cold-starting past timeout.
        if (runtime.running and runtime.clock() < deadline
                and not (isinstance(initial_state, dict) and initial_state.get('combat'))
                and hasattr(nav, 'estimate_ground_z')):
            seen_warm = set()
            for pt in (escape_world_goal, escape_continue_world_goal, escape_via_world_goal):
                if pt is None or len(pt) < 2:
                    continue
                wx, wy = float(pt[0]), float(pt[1])
                key = (round(wx, 2), round(wy, 2))
                if key in seen_warm:
                    continue
                seen_warm.add(key)
                try:
                    nav.estimate_ground_z(wx, wy, map_id=map_id, thorough=True)
                except Exception:
                    pass
        origin_reached = not start_at_origin
        resume_route_idx = None
        force_bypass_approach = False
        last_unsafe_leg_pos = None
        same_spot_unsafe_legs = 0
        recovery_count = 0
        ghost_death_recorded = False
        last_corpse_pos = None
        max_recoveries = max(1, int(profile.get('max_recoveries', 1)))
        approach_hazard_waits = 0
        approach_vmap_step_outs = 0
        approach_box_step_outs = 0

        def _try_wait_for_approach_hazards(cur_state, *, trigger, plan_reason=None):
            nonlocal approach_hazard_waits
            now_hz = runtime.clock()
            prune_dynamic_hazards(hazards, now_hz)
            player_dead = bool(cur_state and cur_state.get('dead'))
            remaining_budget = max(0.0, deadline - now_hz - 30.0)
            if not (runtime.running and not player_dead and hazards
                    and remaining_budget > 0.0
                    and approach_hazard_waits < MAX_APPROACH_HAZARD_WAITS):
                return None
            min_remaining_ttl = min(max(0.0, h.expires_at - now_hz) for h in hazards)
            wait_s = min(65.0, min_remaining_ttl + 1.0, remaining_budget)
            if wait_s <= 0.0:
                return None
            approach_hazard_waits += 1
            guard_rec = guard_standby(
                runtime,
                duration_s=wait_s,
                action_bar=bar,
                escape_heading_fn=escape,
                escape_bounds_fn=active_bounds,
                logout_on_exit=False,
                selection_reference=None,
                enable_loot=True,
                combat_config=combat_kite_cfg,
                retreat_config=retreat_cfg,
                recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
                nav3d=nav,
                retreat_goal_world=retreat_goal_world,
                escape_paths=escape_paths,
                **shared,
            )
            entry = dict(
                attempt=approach_hazard_waits,
                trigger=trigger,
                wait_s=round(wait_s, 2),
                min_remaining_ttl_s=round(min_remaining_ttl, 2),
                hazards_before=len(hazards),
                guard_result=guard_rec.get('result') if isinstance(guard_rec, dict) else None,
            )
            if plan_reason is not None:
                entry['plan_reason'] = plan_reason
            report.setdefault('approach_hazard_waits', []).append(entry)
            prune_dynamic_hazards(hazards, runtime.clock())
            if isinstance(getattr(runtime, 'report', None), dict):
                runtime.persist(force=True)
            if isinstance(guard_rec, dict) and guard_rec.get('result') == 'stopped_by_command':
                return 'stopped_by_command'
            return 'retry'

        last_route_stall_pos = None
        same_spot_route_stalls = 0
        stall_ex_seq = 0

        def _clear_route_stall_state():
            nonlocal last_route_stall_pos, same_spot_route_stalls
            last_route_stall_pos = None
            same_spot_route_stalls = 0

        def _handle_route_stalled_replan(outcome, fallback_state, *, fallback_goal=None, phase='approach'):
            nonlocal last_route_stall_pos, same_spot_route_stalls, stall_ex_seq
            stall_pos = None
            stall_goal = fallback_goal
            for inc in reversed(outcome.get('incidents') or ()):
                if isinstance(inc, dict) and inc.get('kind') == 'route_stalled':
                    st_pt = inc.get('start')
                    if st_pt and len(st_pt) == 2:
                        stall_pos = (float(st_pt[0]), float(st_pt[1]))
                    gl_pt = inc.get('goal')
                    if gl_pt and len(gl_pt) == 2:
                        stall_goal = (float(gl_pt[0]), float(gl_pt[1]))
                    break
            fin_st = outcome.get('final') if isinstance(outcome.get('final'), dict) else None
            if stall_pos is None:
                if fin_st and 'pos_x' in fin_st and 'pos_y' in fin_st:
                    stall_pos = xy(fin_st)
                elif isinstance(fallback_state, dict) and 'pos_x' in fallback_state and 'pos_y' in fallback_state:
                    stall_pos = xy(fallback_state)
            if stall_pos is None:
                return 'retry'
            same_spot_r = yards_to_norm_radius(ROUTE_STALL_SAME_SPOT_YD, zone)
            if last_route_stall_pos is not None and world_dist(stall_pos, last_route_stall_pos, ratio) < same_spot_r:
                same_spot_route_stalls += 1
            else:
                last_route_stall_pos = stall_pos
                same_spot_route_stalls = 1
            if same_spot_route_stalls < 2:
                return 'retry'
            if same_spot_route_stalls > MAX_SAME_SPOT_ROUTE_STALLS:
                report['route_stall_abort'] = dict(
                    phase=phase,
                    same_spot_stalls=same_spot_route_stalls,
                    pos_world=[round(v, 3) for v in zone_norm_to_world(*stall_pos, zone)],
                    goal_world=(
                        [round(v, 3) for v in zone_norm_to_world(*stall_goal, zone)]
                        if stall_goal is not None else None
                    ),
                )
                return 'abort'
            now_st = runtime.clock()
            _active_stall_exclusions(now_st)
            sx, sy = zone_norm_to_world(*stall_pos, zone)
            ux, uy, dist_yd = None, None, 0.0
            if stall_goal is not None:
                gx, gy = zone_norm_to_world(*stall_goal, zone)
                dx, dy = gx - sx, gy - sy
                dist_yd = math.hypot(dx, dy)
                if dist_yd > 0.35:
                    ux, uy = dx / dist_yd, dy / dist_yd
            if ux is None:
                ref_st = fin_st or fallback_state or {}
                facing = float(ref_st.get('facing') or 0.0)
                ux, uy = math.cos(facing), math.sin(facing)
                dist_yd = 4.0
            lead_yd = min(2.0, max(1.0, dist_yd * 0.45)) if dist_yd >= 2.0 else max(0.8, dist_yd * 0.5)
            extra_step = 0.45 * max(0, same_spot_route_stalls - 2)
            eff_lead = min(2.6, lead_yd + extra_step) if dist_yd >= 2.5 else lead_yd
            radius_yd = min(2.6, max(1.1, eff_lead - 0.25))
            ex, ey = sx + ux * eff_lead, sy + uy * eff_lead
            merged = False
            for existing in stall_exclusions:
                if math.hypot(existing['wx'] - ex, existing['wy'] - ey) <= 1.5:
                    existing['wx'] = round((existing['wx'] + ex) * 0.5, 3)
                    existing['wy'] = round((existing['wy'] + ey) * 0.5, 3)
                    existing['radius_yd'] = round(max(existing['radius_yd'], radius_yd), 3)
                    existing['expires_at'] = max(existing['expires_at'], now_st + ROUTE_STALL_EXCLUSION_TTL_S)
                    entry = existing
                    merged = True
                    break
            if not merged:
                stall_ex_seq += 1
                entry = dict(
                    id=f'route_stall_{stall_ex_seq}',
                    map_id=map_id,
                    wx=round(ex, 3),
                    wy=round(ey, 3),
                    radius_yd=round(radius_yd, 3),
                    expires_at=now_st + ROUTE_STALL_EXCLUSION_TTL_S,
                )
                stall_exclusions.append(entry)
                if len(stall_exclusions) > 8:
                    del stall_exclusions[:-8]
            report.setdefault('route_stall_exclusions', []).append(dict(
                phase=phase,
                strike=same_spot_route_stalls,
                pos_world=[round(sx, 3), round(sy, 3)],
                goal_world=(
                    [round(v, 3) for v in zone_norm_to_world(*stall_goal, zone)]
                    if stall_goal is not None else None
                ),
                exclusion=dict(id=entry['id'], wx=entry['wx'], wy=entry['wy'], radius_yd=entry['radius_yd']),
            ))
            return 'retry'

        max_transitions = max(16, int(budget_s // 150) + 12)
        for _ in range(max_transitions):  # initial pass plus bounded recovery/reattach/retreat resumptions
            if not runtime.running or runtime.clock() >= deadline:
                return 'stopped_by_command' if not runtime.running else 'time_budget_complete'
            if initial_state is not None:
                state = initial_state
                initial_state = None
            else:
                state = runtime.wait_ready(allow_ui_open=True)
            # Legacy clients report zero when GetPlayerMapID is unavailable. Zone remains mandatory.
            if state.get('zone_hash') != zone or state.get('map_id') not in (0, map_id):
                return 'unexpected_zone'
            if (last_route_stall_pos is not None
                    and world_dist(xy(state), last_route_stall_pos, ratio) >= yards_to_norm_radius(ROUTE_STALL_SAME_SPOT_YD, zone)):
                _clear_route_stall_state()
            if (last_unsafe_leg_pos is not None
                    and world_dist(xy(state), last_unsafe_leg_pos, ratio) >= yards_to_norm_radius(UNSAFE_LEG_SAME_SPOT_YD, zone)):
                last_unsafe_leg_pos = None
                same_spot_unsafe_legs = 0
            if state.get('dead'):
                if recovery_count >= max_recoveries:
                    return 'recovery_limit'
                now_dead = runtime.clock()
                durability_guard.observe_health(state, now_dead)
                if not ghost_death_recorded:
                    durability_guard.record_death(now_dead)
                    ghost_death_recorded = True
                report['durability_guard'] = durability_guard.snapshot()
                if durability_guard.tripped:
                    return durability_guard.tripped_reason
                recovery_count += 1
                report['recovery'] = {}
                report.setdefault('recoveries', []).append(report['recovery'])
                if not state.get('corpse_exists'):
                    released = release_spirit_servo(runtime)
                    report['recovery']['release'] = released
                    if released.get('result') != 'released_to_graveyard':
                        return 'release_failed'
                    state = runtime.wait_ready(allow_ui_open=True)
                if state.get('zone_hash') != zone or not state.get('corpse_exists'):
                    return 'corpse_not_in_route_zone'
                points = ()
                if state.get('corpse_popup_state') not in (1, 2):
                    points, why = connector(xy(state), (state['corpse_x'], state['corpse_y']), corpse=True)
                    if not points:
                        report['recovery']['plan_reason'] = why
                        return 'corpse_path_unavailable'
                if isinstance(trail, PointRetreatTrail):
                    trail.prefer_point = True
                special = profile.get('corpse_reattach') or {}
                live_exit = ()
                live_exit_from_escape_path = False
                live_exit_from_safe_anchor = False
                if special.get('reverse_exit') and world_dist(
                        (state['corpse_x'], state['corpse_y']),
                        world_to_zone_norm(*special['near_world_xy'], zone), ratio
                ) <= yards_to_norm_radius(special['radius_yd'], zone):
                    if points:
                        live_exit = tuple(reversed(points))
                    else:
                        exit_targets = (tuple(world_to_zone_norm(*pt, zone)
                                              for pt in reversed(special['via_world_xy'][:-1]))
                                        + tuple(reversed(anchors[:-1])))
                        idx = min(range(len(exit_targets)), key=lambda i: world_dist(xy(state), exit_targets[i], ratio))
                        live_exit, why = plan_anchored_path(xy(state), exit_targets[idx:], planned_leg)
                        if not live_exit:
                            report['recovery']['plan_reason'] = why
                            return 'live_exit_path_unavailable'
                revive_ref = (
                    xy(state)
                    if state.get('corpse_popup_state') in (1, 2)
                    else (points[-1] if points else (state['corpse_x'], state['corpse_y']))
                )
                ref_wx, ref_wy = zone_norm_to_world(*revive_ref, zone)
                if not live_exit and escape_paths:
                    norm_eps = _normalize_escape_paths_world(escape_paths)
                    max_ep_entry_yd = float(getattr(retreat_cfg, 'escape_path_max_entry_dist_yd', 95.0))
                    ep_cands = []
                    ep_cand_map = {}
                    ep_per_path = {}
                    for p_idx, (p_name, p_pts) in enumerate(norm_eps):
                        if not is_safe_live_exit_path(
                            (ref_wx, ref_wy),
                            p_pts,
                            safe_anchor_world=safe_anchor_world,
                            patrol_world=patrol_world,
                        ):
                            report['recovery'].setdefault('rejected_escape_paths', []).append(dict(
                                name=p_name,
                                reason='hr030_unsafe_direction',
                                endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                            ))
                            continue
                        for k, pt in enumerate(p_pts):
                            d_k = math.hypot(pt[0] - ref_wx, pt[1] - ref_wy)
                            if d_k > max_ep_entry_yd:
                                continue
                            pt_n = world_to_zone_norm(pt[0], pt[1], zone)
                            if _segment_hits_exclusion_boxes(pt_n, pt_n, boxes):
                                continue
                            item = (d_k, p_idx, k)
                            ep_cands.append(item)
                            ep_cand_map[(p_idx, k)] = item
                            if p_idx not in ep_per_path or d_k < ep_per_path[p_idx][0]:
                                ep_per_path[p_idx] = item
                    if ep_cands:
                        ep_cands.sort(key=lambda it: (it[0], it[1], -it[2]))
                        ordered_ep = []
                        seen_ep = set()
                        def _push_ep(pi, ki):
                            pair = (pi, ki)
                            if pair in ep_cand_map and pair not in seen_ep:
                                seen_ep.add(pair)
                                ordered_ep.append(ep_cand_map[pair])
                        _, p0, k0 = ep_cands[0]
                        _push_ep(p0, k0)
                        _push_ep(p0, k0 + 1)
                        for oth in sorted((it for pid, it in ep_per_path.items() if pid != p0), key=lambda it: it[0]):
                            _push_ep(oth[1], oth[2])
                            _push_ep(oth[1], oth[2] + 1)
                        for it in ep_cands:
                            _push_ep(it[1], it[2])
                            if len(ordered_ep) >= 6:
                                break
                        dedup_tol = yards_to_norm_radius(1.0, zone)
                        for d_k, p_idx, k in ordered_ep:
                            p_name, p_pts = norm_eps[p_idx]
                            rail_tail_norm = tuple(world_to_zone_norm(pt[0], pt[1], zone) for pt in p_pts[k:])
                            if any(_segment_hits_exclusion_boxes(a, b, boxes) for a, b in zip(rail_tail_norm[:-1], rail_tail_norm[1:])):
                                continue
                            if d_k <= 5.0:
                                live_exit = rail_tail_norm[1:] if len(rail_tail_norm) > 1 else rail_tail_norm
                                live_exit_from_escape_path = True
                                report['recovery']['live_exit_escape_path'] = dict(
                                    name=p_name, entry_index=int(k), entry_mode='on_rail',
                                    lead_in_3d=False, entry_dist_yd=round(d_k, 2),
                                    waypoint_count=len(live_exit),
                                    endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                                )
                                break
                            # Plan 3D obstacle-avoiding lead-in to the escape_path entry using static
                            # exclusions (ghost=True skips stale death-spot dynamic hazards while still
                            # avoiding VMAP obstacles & strategic exclusion boxes).
                            lead_pts, _lead_why = planned_leg(revive_ref, rail_tail_norm[0], ghost=True, bypass=True)
                            if lead_pts:
                                merged_exit = list(lead_pts)
                                for pt_n in rail_tail_norm[1:]:
                                    if world_dist(merged_exit[-1], pt_n, ratio) > dedup_tol:
                                        merged_exit.append(pt_n)
                                live_exit = tuple(merged_exit)
                                live_exit_from_escape_path = True
                                report['recovery']['live_exit_escape_path'] = dict(
                                    name=p_name, entry_index=int(k), entry_mode='nav3d_lead_in',
                                    lead_in_3d=True, entry_dist_yd=round(d_k, 2),
                                    waypoint_count=len(live_exit),
                                    endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                                )
                                break
                        if not live_exit:
                            # Never fall back to reversing the ghost path when a nearby escape_path exists.
                            for d_k, p_idx, k in ordered_ep:
                                p_name, p_pts = norm_eps[p_idx]
                                rail_tail_norm = tuple(world_to_zone_norm(pt[0], pt[1], zone) for pt in p_pts[k:])
                                if (_segment_hits_exclusion_boxes(revive_ref, rail_tail_norm[0], boxes)
                                        or any(_segment_hits_exclusion_boxes(a, b, boxes) for a, b in zip(rail_tail_norm[:-1], rail_tail_norm[1:]))):
                                    continue
                                live_exit = rail_tail_norm
                                live_exit_from_escape_path = True
                                report['recovery']['live_exit_escape_path'] = dict(
                                    name=p_name, entry_index=int(k), entry_mode='2d_rail_fallback',
                                    lead_in_3d=False, entry_dist_yd=round(d_k, 2),
                                    waypoint_count=len(live_exit),
                                    endpoint_world=[round(p_pts[-1][0], 2), round(p_pts[-1][1], 2)],
                                )
                                break
                if not live_exit and profile.get('point_retreat') and anchors:
                    corpse_pt = (state['corpse_x'], state['corpse_y'])
                    if world_dist(corpse_pt, escape_anchor, ratio) <= world_dist(corpse_pt, anchors[-1], ratio):
                        esc_idx = min(range(len(route)), key=lambda i: world_dist(escape_anchor, route[i], ratio))
                        c_idx = min(range(len(route)), key=lambda i: world_dist(corpse_pt, route[i], ratio))
                        if esc_idx == 0:
                            arc_exit = (
                                tuple(reversed(route[:c_idx + 1]))
                                if c_idx <= len(route) // 2
                                else route[c_idx:] + (route[0],)
                            )
                        else:
                            use_forward_arc = (c_idx < esc_idx) or (c_idx == esc_idx and c_idx <= len(route) // 2)
                            arc_exit = route[:esc_idx + 1] if use_forward_arc else tuple(reversed(route[esc_idx:]))
                        live_exit = arc_exit if world_dist(arc_exit[-1], escape_anchor, ratio) <= yards_to_norm_radius(4, zone) else arc_exit + (escape_anchor,)
                    elif points:
                        live_exit = tuple(reversed(points))
                    else:
                        live_exit, _ = plan_anchored_path(xy(state), (anchors[-1],), planned_leg)
                if not live_exit and safe_anchor_world is not None and safe_anchor_norm is not None:
                    d_safe = math.hypot(safe_anchor_world[0] - ref_wx, safe_anchor_world[1] - ref_wy)
                    if d_safe > 10.0:
                        ux = (safe_anchor_world[0] - ref_wx) / d_safe
                        uy = (safe_anchor_world[1] - ref_wy) / d_safe
                        step_candidates = []
                        for raw_step in (min(d_safe, 80.0), min(d_safe, 50.0), min(d_safe, 30.0)):
                            if raw_step > 8.0 and all(abs(raw_step - prev) > 1.0 for prev in step_candidates):
                                step_candidates.append(raw_step)
                        for step_yd in step_candidates:
                            step_norm = world_to_zone_norm(ref_wx + ux * step_yd, ref_wy + uy * step_yd, zone)
                            step_pts, _step_why = planned_leg(revive_ref, step_norm, ghost=True, bypass=True)
                            if step_pts:
                                live_exit = step_pts
                                live_exit_from_safe_anchor = True
                                report['recovery']['live_exit_safe_anchor'] = dict(
                                    mode='nav3d_safe_anchor_leg',
                                    step_yd=round(step_yd, 2),
                                    safe_anchor_world=[round(safe_anchor_world[0], 2), round(safe_anchor_world[1], 2)],
                                    waypoint_count=len(live_exit),
                                )
                                break
                revive_exit_heading = escape
                if safe_anchor_norm is not None and not live_exit_from_escape_path and (live_exit_from_safe_anchor or not live_exit):
                    revive_exit_heading = lambda st, _sa=safe_anchor_norm, _r=ratio: heading_to(xy(st), _sa, _r)
                    report['recovery'].setdefault('live_exit_safe_anchor', dict(
                        mode='heading_fallback',
                        safe_anchor_world=[round(safe_anchor_world[0], 2), round(safe_anchor_world[1], 2)],
                    ))
                cur_corpse_pos = (state['corpse_x'], state['corpse_y'])
                revived = recover_corpse_and_revive(
                    runtime, waypoints=points, exit_waypoints=live_exit, direct_corpse_approach=False,
                    expected_zone_hash=zone, expected_corpse=cur_corpse_pos,
                    expected_max_health=durability_guard.baseline_max_health,
                    exit_heading_fn=revive_exit_heading, in_bounds=active_bounds, action_bar=bar,
                    ghost_detour_strafe=True, ghost_xy_ratio=ratio,
                    live_exit_segment_allowed=(None if (live_exit_from_escape_path or live_exit_from_safe_anchor) else (segment_allowed if live_exit else None)),
                    ghost_timeout=min(260.0, max(0.0, deadline - runtime.clock())),
                    escape_paths=escape_paths, nav3d=nav,
                    retreat_goal_world=retreat_goal_world,
                    retreat_config=retreat_cfg, combat_config=combat_kite_cfg,
                    cleared_trail=trail,
                    nova_tracker=shared['nova_tracker'],
                    blink_tracker=shared['blink_tracker'],
                    previous_corpse=last_corpse_pos,
                    pre_revive_clear_wait_s=(12.0 if last_corpse_pos is not None else 0.0),
                    pre_revive_abort_fn=lambda s: durability_guard.observe_health(s, runtime.clock()))
                last_corpse_pos = cur_corpse_pos
                report['recovery']['revive'] = revived
                report['durability_guard'] = durability_guard.snapshot()
                if durability_guard.tripped or revived.get('result') == 'death_loop_repair_required':
                    return durability_guard.tripped_reason or 'death_loop_repair_required'
                rev_final = revived.get('final') if isinstance(revived.get('final'), dict) else {}
                revived_alive_ooc_timeout = bool(
                    revived.get('result') == 'live_exit_timeout'
                    and rev_final
                    and not rev_final.get('dead')
                    and not rev_final.get('combat')
                )
                if revived.get('result') in ('revived_safe', 'died_after_ambush', 'died_on_live_exit') or revived_alive_ooc_timeout:
                    ghost_death_recorded = False
                if revived.get('result') != 'revived_safe' and not revived_alive_ooc_timeout:
                    if (
                        recovery_count < max_recoveries
                        and runtime.running
                        and runtime.clock() < deadline
                        and revived.get('result') in ('died_after_ambush', 'died_on_live_exit', 'corpse_approach_timeout', 'alive_not_confirmed', 'certification_timeout')
                    ):
                        continue
                    return 'recovery_failed'
                resume_route_idx = None
                force_bypass_approach = False
                last_unsafe_leg_pos = None
                same_spot_unsafe_legs = 0
                approach_vmap_step_outs = 0
                if recovery_only:
                    return 'recovery_completed'
                continue
            ghost_death_recorded = False
            if recovery_only:
                return 'recovery_completed'
            hr028_hp_trip = durability_guard.observe_alive_state(state, runtime.clock())
            report['durability_guard'] = durability_guard.snapshot()
            if hr028_hp_trip is not None:
                return hr028_hp_trip
            if is_under_attack(state):
                report['transition_guard'] = finish('guard', transition=True)
                if report['transition_guard'].get('result') == 'player_dead':
                    continue
                if report['transition_guard'].get('result') != 'guard_completed':
                    return 'approach_combat_unresolved'
                state = runtime.wait_ready(allow_ui_open=True)
                if state.get('dead') or is_under_attack(state):
                    continue
                if state.get('zone_hash') != zone or state.get('map_id') not in (0, map_id):
                    return 'unexpected_zone'
            if resume_route_idx is not None:
                prune_dynamic_hazards(hazards, runtime.clock())
                idx = resume_route_idx % len(route)
                if hazards:
                    for k in range(len(route)):
                        cand = (resume_route_idx + k) % len(route)
                        if not point_in_any_hazard(route[cand], hazards, ratio):
                            idx = cand
                            break
                reattach_via = ()
            else:
                idx = min(range(len(route)), key=lambda i: world_dist(xy(state), route[i], ratio))
                reattach = profile.get('reattach')
                bank = profile.get('bank_reattach')
                if bank and world_dist(xy(state), world_to_zone_norm(*bank['near_world_xy'], zone), ratio) <= yards_to_norm_radius(bank['radius_yd'], zone):
                    reattach = bank
                reattach_via = ()
                last = profile.get('last_reattach')
                at_last = last and world_dist(xy(state), world_to_zone_norm(*last['near_world_xy'], zone), ratio) <= yards_to_norm_radius(last['radius_yd'], zone)
                if at_last:
                    reattach = last
                if anchors and (at_last or world_dist(xy(state), route[idx], ratio) > yards_to_norm_radius(95, zone)):
                    idx = 0
                    if reattach and world_dist(xy(state), world_to_zone_norm(*reattach['near_world_xy'], zone), ratio) <= yards_to_norm_radius(reattach['radius_yd'], zone):
                        idx = reattach['route_index']
                        reattach_via = tuple(world_to_zone_norm(*p, zone) for p in reattach['via_world_xy'])
                        nearest_via = min(range(len(reattach_via)), key=lambda i: world_dist(xy(state), reattach_via[i], ratio))
                        reattach_via = reattach_via[nearest_via:]
                        if world_dist(xy(state), reattach_via[0], ratio) <= yards_to_norm_radius(1.25, zone):
                            reattach_via = reattach_via[1:]
                if not origin_reached:
                    idx = 0
                    reattach_via = ()
            goal = route[idx]
            if force_bypass_approach or world_dist(xy(state), goal, ratio) > yards_to_norm_radius(4, zone):
                if (resume_route_idx is None
                        and profile.get('entry_path_passive_transit') and entry_paths):
                    cur_w = zone_norm_to_world(*xy(state), zone)
                    entry_pts = plan_entry_path_transit(
                        cur_w,
                        entry_paths,
                        profile['world'],
                        zone=zone,
                        nav3d=nav,
                        capture_radius_yd=float(profile.get('entry_path_capture_radius_yd', 140.0)),
                        road_recovery=profile.get('road_recovery'),
                    )
                    if entry_pts:
                        if isinstance(trail, PointRetreatTrail):
                            trail.prefer_point = False
                        corridor = _box((xy(state),) + entry_pts, yards_to_norm_radius(50, zone))
                        active_bounds = make_box_bounds(corridor, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
                        transit = walk_route_guarded(
                            runtime,
                            entry_pts,
                            action_bar=bar,
                            cast_armor=True,
                            arrival_radius=yards_to_norm_radius(3.5, zone),
                            timeout=max(1.0, deadline - runtime.clock()),
                            exit_heading_fn=escape,
                            in_bounds=active_bounds,
                            max_stalls=3,
                            detour_strafe=True,
                            max_step_s=1.25,
                            trim_start=True,
                            rest_after_ambush=True,
                            allow_water_transit=bool(profile.get('entry_path_allow_water', False)),
                            nav3d=None,
                            escape_paths=escape_paths,
                            retreat_goal_world=retreat_goal_world,
                            retreat_config=retreat_cfg,
                            combat_config=combat_kite_cfg,
                            xy_ratio=ratio,
                        )
                        t_res = transit.get('result')
                        report['approach'].append(dict(
                            kind='entry_path_passive_transit',
                            allow_water=bool(profile.get('entry_path_allow_water', False)),
                            waypoint_count=len(entry_pts),
                            result=t_res,
                            ambushes=len(transit.get('ambushes') or ()),
                        ))
                        if t_res == 'completed':
                            marched.extend(entry_pts)
                            origin_reached = True
                            continue
                        if t_res == 'died_on_route':
                            continue
                        if t_res == 'interrupted':
                            return 'stopped_by_command' if not runtime.running else 'approach_interrupted'
                        return 'approach_' + str(t_res or 'failed')
                if isinstance(trail, PointRetreatTrail):
                    trail.prefer_point = False
                marched = [xy(state)]
                march_retreat_idx[0] = None
                if resume_route_idx is not None:
                    if force_bypass_approach:
                        points, why = planned_leg(xy(state), goal, bypass=True)
                        if not points:
                            points, why = connector(xy(state), goal, require_origin=False, prefer_goal=True, bypass=True)
                    else:
                        points, why = connector(xy(state), goal, require_origin=False, prefer_goal=True)
                    if not points and why in ('unsafe_path', 'unsafe_path_connector', 'no_path', 'no_low_slope_3d_path', 'hazard_corridor_blocked'):
                        for step_fwd in range(1, min(len(route), 4)):
                            cand_idx = (idx + step_fwd) % len(route)
                            if hazards and point_in_any_hazard(route[cand_idx], hazards, ratio):
                                continue
                            if force_bypass_approach:
                                cand_pts, cand_why = planned_leg(xy(state), route[cand_idx], bypass=True)
                                if not cand_pts:
                                    cand_pts, cand_why = connector(
                                        xy(state), route[cand_idx], require_origin=False, prefer_goal=True, bypass=True,
                                    )
                            else:
                                cand_pts, cand_why = connector(xy(state), route[cand_idx], require_origin=False, prefer_goal=True)
                            if cand_pts:
                                idx = cand_idx
                                goal = route[cand_idx]
                                points, why = cand_pts, cand_why
                                break
                    if not points:
                        reattach = profile.get('reattach')
                        bank = profile.get('bank_reattach')
                        if bank and world_dist(xy(state), world_to_zone_norm(*bank['near_world_xy'], zone), ratio) <= yards_to_norm_radius(bank['radius_yd'], zone):
                            reattach = bank
                        last = profile.get('last_reattach')
                        if last and world_dist(xy(state), world_to_zone_norm(*last['near_world_xy'], zone), ratio) <= yards_to_norm_radius(last['radius_yd'], zone):
                            reattach = last
                        if reattach and world_dist(xy(state), world_to_zone_norm(*reattach['near_world_xy'], zone), ratio) <= yards_to_norm_radius(reattach['radius_yd'], zone):
                            fb_idx = reattach['route_index']
                            fb_goal = route[fb_idx]
                            fb_via = tuple(world_to_zone_norm(*p, zone) for p in reattach['via_world_xy'])
                            if fb_via:
                                nearest_via = min(range(len(fb_via)), key=lambda i: world_dist(xy(state), fb_via[i], ratio))
                                fb_via = fb_via[nearest_via:]
                                if fb_via and world_dist(xy(state), fb_via[0], ratio) <= yards_to_norm_radius(1.25, zone):
                                    fb_via = fb_via[1:]
                            fb_pts, fb_why = plan_anchored_path(xy(state), fb_via + (fb_goal,), planned_leg)
                            if not fb_pts:
                                fb_pts, fb_why = plan_anchored_path(xy(state), fb_via + (fb_goal,), lambda a, b: planned_leg(a, b, bypass=True))
                            if fb_pts:
                                idx = fb_idx
                                goal = fb_goal
                                points, why = fb_pts, fb_why
                elif reattach_via:
                    points, why = plan_anchored_path(xy(state), reattach_via + (goal,), planned_leg)
                else:
                    points, why = (), 'no_local_candidate'
                    if (origin_reached and route and segment_allowed(xy(state), xy(state))
                            and (not anchors or world_dist(xy(state), goal, ratio) <= yards_to_norm_radius(95, zone))):
                        near_radius = yards_to_norm_radius(95 if anchors else 180, zone)
                        for cand_idx in sorted(range(len(route)), key=lambda i: world_dist(xy(state), route[i], ratio))[:5]:
                            if world_dist(xy(state), route[cand_idx], ratio) > near_radius:
                                break
                            if hazards and point_in_any_hazard(route[cand_idx], hazards, ratio):
                                continue
                            cand_pts, cand_why = planned_leg(xy(state), route[cand_idx])
                            if cand_pts:
                                idx = cand_idx
                                goal = route[cand_idx]
                                points, why = cand_pts, cand_why
                                break
                    if not points:
                        points, why = connector(xy(state), goal, require_origin=not origin_reached)
                if (not points and route
                        and segment_allowed(xy(state), xy(state))
                        and why in ('unsafe_path', 'unsafe_path_connector', 'no_path', 'no_low_slope_3d_path', 'hazard_corridor_blocked')):
                    near_fallback_r = yards_to_norm_radius(150 if anchors else 750, zone)
                    fallback_indices = []
                    for ci in sorted(range(len(route)), key=lambda i: world_dist(xy(state), route[i], ratio)):
                        if world_dist(xy(state), route[ci], ratio) > near_fallback_r:
                            break
                        if len(fallback_indices) < 5:
                            fallback_indices.append(ci)
                        elif not anchors and len(fallback_indices) < 8:
                            if all(
                                world_dist(route[ci], route[prev], ratio) >= yards_to_norm_radius(35, zone)
                                for prev in fallback_indices
                            ):
                                fallback_indices.append(ci)
                        if len(fallback_indices) >= (5 if anchors else 8):
                            break
                    if not anchors and 0 not in fallback_indices and world_dist(xy(state), route[0], ratio) <= near_fallback_r:
                        fallback_indices.append(0)
                    for cand_idx in fallback_indices:
                        if hazards and point_in_any_hazard(route[cand_idx], hazards, ratio):
                            continue
                        cand_pts, cand_why = planned_leg(xy(state), route[cand_idx], bypass=True)
                        if cand_pts:
                            if not origin_reached and cand_idx != 0 and len(route) >= 4:
                                arc = (
                                    route[cand_idx + 1:] + (route[0],)
                                    if cand_idx >= len(route) // 2
                                    else tuple(reversed(route[:cand_idx]))
                                )
                                if arc and all(segment_allowed(a, b) for a, b in zip((cand_pts[-1],) + arc[:-1], arc)):
                                    cand_pts = cand_pts + arc
                                    cand_idx = 0
                            idx = cand_idx
                            goal = route[cand_idx]
                            points, why = cand_pts, cand_why
                            break
                if not points:
                    if why in ('unsafe_path', 'unsafe_path_connector', 'no_path', 'no_low_slope_3d_path', 'hazard_corridor_blocked'):
                        if approach_vmap_step_outs < MAX_APPROACH_VMAP_STEP_OUTS:
                            start_world = zone_norm_to_world(*xy(state), zone)

                            def _check_vmap_step_out_replan(cand_norm):
                                if world_dist(cand_norm, goal, ratio) <= yards_to_norm_radius(4, zone):
                                    return True
                                c_pts, _ = planned_leg(cand_norm, goal, bypass=True)
                                if c_pts:
                                    return True
                                if route:
                                    near_idx = min(range(len(route)), key=lambda i: world_dist(cand_norm, route[i], ratio))
                                    if world_dist(cand_norm, route[near_idx], ratio) <= yards_to_norm_radius(4, zone):
                                        return True
                                    if route[near_idx] != goal:
                                        n_pts, _ = planned_leg(cand_norm, route[near_idx], bypass=True)
                                        if n_pts:
                                            return True
                                if anchors:
                                    near_anc = min(anchors, key=lambda a: world_dist(cand_norm, a, ratio))
                                    a_pts, _ = planned_leg(cand_norm, near_anc, bypass=True)
                                    if a_pts:
                                        return True
                                return False

                            step_out = _find_static_vmap_step_out_point(
                                start_world,
                                profile['exclusions'],
                                map_id,
                                zone=zone,
                                boxes=boxes,
                                hazards=hazards,
                                ratio=ratio,
                                check_replan_fn=_check_vmap_step_out_replan,
                            )
                            if step_out is not None:
                                approach_vmap_step_outs += 1
                                cand_norm = step_out['cand_norm']
                                hit_idx_set = set(step_out.get('hit_exclusion_indices') or ())
                                other_static_ex = [
                                    e for idx_e, e in enumerate(profile['exclusions'])
                                    if idx_e not in hit_idx_set
                                ]

                                def _step_out_leg_allowed(a, b, *, ghost=False):
                                    now_so = runtime.clock()
                                    prune_dynamic_hazards(hazards, now_so)
                                    ex_so = (
                                        other_static_ex
                                        + ([] if ghost else dynamic_hazards_to_nav3d_exclusions(hazards, zone))
                                        + _active_stall_exclusions(now_so)
                                    )
                                    pts_so = [zone_norm_to_world(*p, zone) for p in (a, b)]
                                    return not (
                                        _segment_hits_exclusion_boxes(a, b, boxes)
                                        or path_exclusion_hits(pts_so, map_id, ex_so)
                                    )

                                corridor = _box((xy(state), cand_norm), yards_to_norm_radius(35, zone))
                                active_bounds = make_box_bounds(
                                    corridor, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes,
                                )
                                step_leg = patrol(
                                    (cand_norm,),
                                    corridor,
                                    1,
                                    approach=True,
                                    route_leg_allowed=_step_out_leg_allowed,
                                    arrival_radius=yards_to_norm_radius(1.0, zone),
                                )
                                step_res = step_leg.get('result')
                                report.setdefault('vmap_step_out_events', []).append(dict(
                                    attempt=approach_vmap_step_outs,
                                    plan_reason=why,
                                    exclusion_id=step_out['exclusion_id'],
                                    hit_exclusion_ids=list(step_out.get('hit_exclusion_ids') or [step_out['exclusion_id']]),
                                    step_yd=step_out['step_yd'],
                                    offset_deg=step_out.get('offset_deg'),
                                    start_world=step_out['start_world'],
                                    cand_world=step_out['cand_world'],
                                    leg_result=step_res,
                                ))
                                if isinstance(getattr(runtime, 'report', None), dict):
                                    runtime.persist(force=True)
                                if step_res in ('target_level_reached', 'stopped_by_command'):
                                    return step_res
                                if step_res == 'max_laps_complete':
                                    marched.append(cand_norm)
                                    continue
                                if step_res == 'route_stalled_replan_required':
                                    if _handle_route_stalled_replan(step_leg, state, fallback_goal=cand_norm, phase='approach') == 'abort':
                                        return 'approach_route_stalled'
                                    continue
                                if step_res == 'retreat_reattach_required':
                                    force_bypass_approach = False
                                    continue
                                if step_res in ('player_dead', 'combat_pause', 'unsafe_route_leg', 'observation_retry'):
                                    continue
                                if step_res == 'hazard_corridor_blocked':
                                    cur_state = step_leg.get('final') if isinstance(step_leg.get('final'), dict) else None
                                    if cur_state is None:
                                        latest = getattr(runtime, 'latest', None)
                                        if isinstance(latest, dict):
                                            cur_state = latest
                                    wait_action = _try_wait_for_approach_hazards(
                                        cur_state,
                                        trigger='hazard_corridor_blocked',
                                    )
                                    if wait_action == 'stopped_by_command':
                                        return 'stopped_by_command'
                                    if wait_action == 'retry':
                                        continue
                                return 'approach_' + str(step_res)
                        if (approach_box_step_outs < MAX_APPROACH_VMAP_STEP_OUTS
                                and boxes
                                and _segment_hits_exclusion_boxes(xy(state), xy(state), boxes)):
                            now_bso = runtime.clock()
                            prune_dynamic_hazards(hazards, now_bso)
                            extra_ex_bso = (
                                dynamic_hazards_to_nav3d_exclusions(hazards, zone)
                                + _active_stall_exclusions(now_bso)
                            )
                            nearest_route_pt = (
                                min(route, key=lambda pt: world_dist(xy(state), pt, ratio))
                                if route
                                else goal
                            )
                            eff_slope_bso = float(profile.get('max_slope_deg', MAX_SLOPE))

                            def _check_box_step_out_replan(cand_norm):
                                if route:
                                    for c_idx in sorted(range(len(route)), key=lambda i: world_dist(cand_norm, route[i], ratio))[:5]:
                                        if world_dist(cand_norm, route[c_idx], ratio) <= yards_to_norm_radius(4, zone):
                                            return True
                                        c_pts, _ = planned_leg(cand_norm, route[c_idx], bypass=True)
                                        if c_pts:
                                            return True
                                c_pts_g, _ = planned_leg(cand_norm, goal, bypass=True)
                                return bool(c_pts_g)

                            sx_b, sy_b = xy(state)
                            hit_box_count = sum(
                                1 for bx0, bx1, by0, by1 in boxes
                                if bx0 <= sx_b <= bx1 and by0 <= sy_b <= by1
                            )
                            bso_kw = (
                                dict(max_penetration_yd=60.0, max_step_yd=66.0)
                                if hit_box_count >= 2
                                else {}
                            )
                            box_step_out = _find_exclusion_box_step_out_point(
                                xy(state),
                                boxes,
                                zone=zone,
                                ratio=ratio,
                                exclusions=profile['exclusions'],
                                map_id=map_id,
                                hazards=hazards,
                                nav=nav,
                                max_slope_deg=eff_slope_bso,
                                extra_exclusions=extra_ex_bso,
                                check_replan_fn=_check_box_step_out_replan,
                                nearest_goal_norm=nearest_route_pt,
                                **bso_kw,
                            )
                            if box_step_out is not None:
                                approach_box_step_outs += 1
                                b_wps = tuple(box_step_out['waypoints'])
                                b_other_boxes = box_step_out['other_boxes']
                                b_other_ex = (
                                    box_step_out['other_exclusions']
                                    if box_step_out.get('other_exclusions') is not None
                                    else profile['exclusions']
                                )
                                b_cand = box_step_out['cand_norm']

                                def _box_step_out_leg_allowed(a, b, *, ghost=False):
                                    now_bl = runtime.clock()
                                    prune_dynamic_hazards(hazards, now_bl)
                                    ex_bl = (
                                        list(b_other_ex)
                                        + ([] if ghost else dynamic_hazards_to_nav3d_exclusions(hazards, zone))
                                        + _active_stall_exclusions(now_bl)
                                    )
                                    pts_bl = [zone_norm_to_world(*p, zone) for p in (a, b)]
                                    return not (
                                        (not ghost and bool(b_other_boxes) and _segment_hits_exclusion_boxes(a, b, b_other_boxes))
                                        or path_exclusion_hits(pts_bl, map_id, ex_bl)
                                    )

                                corridor = _box((xy(state),) + b_wps, yards_to_norm_radius(35, zone))
                                active_bounds = make_box_bounds(
                                    corridor, zone_hash=zone, allowed_subzones=None, exclusion_boxes=b_other_boxes,
                                )
                                b_leg = None
                                for b_pt in b_wps:
                                    if not runtime.running or runtime.clock() >= deadline:
                                        return 'approach_interrupted'
                                    b_leg = patrol(
                                        (b_pt,),
                                        corridor,
                                        1,
                                        approach=True,
                                        route_leg_allowed=_box_step_out_leg_allowed,
                                        arrival_radius=yards_to_norm_radius(1.5, zone),
                                        bounds_exclusions=b_other_boxes,
                                    )
                                    if b_leg['result'] != 'max_laps_complete':
                                        break
                                    marched.append(b_pt)
                                else:
                                    b_leg = None
                                b_res = 'max_laps_complete' if b_leg is None else b_leg.get('result')
                                report.setdefault('box_step_out_events', []).append(dict(
                                    attempt=approach_box_step_outs,
                                    plan_reason=why,
                                    hit_box_indices=box_step_out['hit_box_indices'],
                                    penetration_yd=box_step_out['penetration_yd'],
                                    step_yd=box_step_out['step_yd'],
                                    max_slope_deg=box_step_out['max_slope_deg'],
                                    start_world=box_step_out['start_world'],
                                    cand_world=box_step_out['cand_world'],
                                    waypoints_count=len(b_wps),
                                    leg_result=b_res,
                                ))
                                if isinstance(getattr(runtime, 'report', None), dict):
                                    runtime.persist(force=True)
                                if b_res in ('target_level_reached', 'stopped_by_command'):
                                    return b_res
                                if b_res == 'max_laps_complete':
                                    if route:
                                        resume_route_idx = min(range(len(route)), key=lambda i: world_dist(b_cand, route[i], ratio))
                                    continue
                                if b_res == 'route_stalled_replan_required':
                                    if _handle_route_stalled_replan(b_leg, state, fallback_goal=b_cand, phase='approach') == 'abort':
                                        return 'approach_route_stalled'
                                    continue
                                if b_res == 'retreat_reattach_required':
                                    force_bypass_approach = False
                                    continue
                                if b_res in ('player_dead', 'combat_pause', 'unsafe_route_leg', 'observation_retry'):
                                    continue
                                return 'approach_' + str(b_res)
                        wait_action = _try_wait_for_approach_hazards(
                            state,
                            trigger='connector_hazard_blocked',
                            plan_reason=why,
                        )
                        if wait_action == 'stopped_by_command':
                            return 'stopped_by_command'
                        if wait_action == 'retry':
                            continue
                    if profile.get('entry_path_allow_water'):
                        water_pts = ()
                        reattach_w = profile.get('reattach')
                        if (isinstance(reattach_w, dict) and reattach_w.get('near_world_xy')
                                and world_dist(xy(state), world_to_zone_norm(*reattach_w['near_world_xy'], zone), ratio)
                                <= yards_to_norm_radius(reattach_w.get('radius_yd', 95.0), zone)):
                            fb_via_w = tuple(world_to_zone_norm(*p, zone) for p in (reattach_w.get('via_world_xy') or ()))
                            fb_idx_w = int(reattach_w.get('route_index', 0)) % len(route)
                            water_pts = fb_via_w + (route[fb_idx_w],)
                        if not water_pts and entry_paths:
                            water_pts = plan_entry_path_transit(
                                zone_norm_to_world(*xy(state), zone),
                                entry_paths,
                                profile['world'],
                                zone=zone,
                                nav3d=nav,
                                capture_radius_yd=float(profile.get('entry_path_capture_radius_yd', 140.0)),
                                road_recovery=profile.get('road_recovery'),
                            )
                        if water_pts:
                            if isinstance(trail, PointRetreatTrail):
                                trail.prefer_point = False
                            corridor = _box((xy(state),) + water_pts, yards_to_norm_radius(50, zone))
                            active_bounds = make_box_bounds(corridor, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
                            transit = walk_route_guarded(
                                runtime,
                                water_pts,
                                action_bar=bar,
                                cast_armor=True,
                                arrival_radius=yards_to_norm_radius(3.5, zone),
                                timeout=max(1.0, deadline - runtime.clock()),
                                exit_heading_fn=escape,
                                in_bounds=active_bounds,
                                max_stalls=3,
                                detour_strafe=True,
                                max_step_s=1.25,
                                trim_start=True,
                                rest_after_ambush=True,
                                allow_water_transit=True,
                                nav3d=None,
                                escape_paths=escape_paths,
                                retreat_goal_world=retreat_goal_world,
                                retreat_config=retreat_cfg,
                                combat_config=combat_kite_cfg,
                                xy_ratio=ratio,
                            )
                            t_res = transit.get('result')
                            report['approach'].append(dict(
                                kind='water_reattach_transit',
                                allow_water=True,
                                waypoint_count=len(water_pts),
                                result=t_res,
                                ambushes=len(transit.get('ambushes') or ()),
                            ))
                            if t_res == 'completed':
                                marched.extend(water_pts)
                                origin_reached = True
                                resume_route_idx = None
                                force_bypass_approach = False
                                continue
                            if t_res == 'died_on_route':
                                continue
                            if t_res == 'interrupted':
                                return 'stopped_by_command' if not runtime.running else 'approach_interrupted'
                            return 'approach_' + str(t_res or 'failed')
                    report['plan_reason'] = why
                    return 'approach_path_unavailable'
                corridor = _box((xy(state),) + points, yards_to_norm_radius(50, zone))
                active_bounds = make_box_bounds(corridor, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
                for point in points:
                    if not runtime.running or runtime.clock() >= deadline:
                        return 'approach_interrupted'
                    leg = patrol((point,), corridor, 1, approach=True)
                    if leg['result'] == 'target_level_reached':
                        return leg['result']
                    if leg['result'] != 'max_laps_complete':
                        break
                    marched.append(point)
                else:
                    leg = None
                if leg is not None:
                    if leg['result'] == 'route_stalled_replan_required':
                        if _handle_route_stalled_replan(leg, state, fallback_goal=point, phase='approach') == 'abort':
                            return 'approach_route_stalled'
                        continue
                    if leg['result'] == 'unsafe_route_leg' and force_bypass_approach:
                        fin_leg = leg.get('final') if isinstance(leg.get('final'), dict) else None
                        cur_leg_pos = (
                            xy(fin_leg)
                            if (fin_leg and 'pos_x' in fin_leg and 'pos_y' in fin_leg)
                            else xy(state)
                        )
                        same_spot_r = yards_to_norm_radius(UNSAFE_LEG_SAME_SPOT_YD, zone)
                        if last_unsafe_leg_pos is not None and world_dist(cur_leg_pos, last_unsafe_leg_pos, ratio) < same_spot_r:
                            same_spot_unsafe_legs += 1
                        else:
                            last_unsafe_leg_pos = cur_leg_pos
                            same_spot_unsafe_legs = 1
                        if same_spot_unsafe_legs > MAX_SAME_SPOT_UNSAFE_LEGS:
                            report['unsafe_route_leg_abort'] = dict(
                                phase='approach',
                                same_spot_count=same_spot_unsafe_legs,
                                rejected_route_idx=idx,
                                pos_world=[round(v, 3) for v in zone_norm_to_world(*cur_leg_pos, zone)],
                            )
                            return 'patrol_unsafe_route_leg'
                        resume_route_idx = (idx + 1) % len(route)
                        continue
                    if leg['result'] == 'retreat_reattach_required':
                        force_bypass_approach = False
                        continue
                    if leg['result'] in ('player_dead', 'combat_pause', 'unsafe_route_leg',
                                         'outside_patrol_bounds', 'out_of_bounds',
                                         'observation_retry'):
                        continue
                    if leg['result'] == 'hazard_corridor_blocked':
                        cur_state = leg.get('final') if isinstance(leg.get('final'), dict) else None
                        if cur_state is None:
                            latest = getattr(runtime, 'latest', None)
                            if isinstance(latest, dict):
                                cur_state = latest
                        wait_action = _try_wait_for_approach_hazards(
                            cur_state,
                            trigger='hazard_corridor_blocked',
                        )
                        if wait_action == 'stopped_by_command':
                            return 'stopped_by_command'
                        if wait_action == 'retry':
                            continue
                    return 'approach_' + leg['result']
                _clear_route_stall_state()
                if points and world_dist(points[-1], route[idx], ratio) > yards_to_norm_radius(4, zone):
                    landed_idx = min(range(len(route)), key=lambda i: world_dist(points[-1], route[i], ratio))
                    if world_dist(points[-1], route[landed_idx], ratio) <= yards_to_norm_radius(4, zone):
                        idx = landed_idx
            origin_reached = True
            resume_route_idx = None
            force_bypass_approach = False
            approach_hazard_waits = 0
            approach_vmap_step_outs = 0
            approach_box_step_outs = 0
            marched = []
            march_retreat_idx[0] = None
            if isinstance(trail, PointRetreatTrail):
                trail.prefer_point = True
            active_bounds = make_box_bounds(field_box, zone_hash=zone, allowed_subzones=None, exclusion_boxes=boxes)
            result = patrol(route[idx:] + route[:idx], field_box, max_laps)
            pat_final = result.get('final') if isinstance(result, dict) else None
            if isinstance(pat_final, dict) and not pat_final.get('dead'):
                hr028_pat_trip = durability_guard.observe_alive_state(pat_final, runtime.clock())
                report['durability_guard'] = durability_guard.snapshot()
                if hr028_pat_trip is not None:
                    return hr028_pat_trip
            if result['result'] == 'retreat_reattach_required':
                _clear_route_stall_state()
                force_bypass_approach = False
                last_corner = result.get('last_corner_idx')
                if isinstance(last_corner, (int, float)) and not isinstance(last_corner, bool):
                    resume_route_idx = (idx + int(last_corner)) % len(route)
                else:
                    ref_pos = None
                    origin_pos = result.get('retreat_origin_pos')
                    if (isinstance(origin_pos, (list, tuple)) and len(origin_pos) >= 2
                            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in origin_pos[:2])):
                        ref_pos = (float(origin_pos[0]), float(origin_pos[1]))
                    elif isinstance(result.get('legs'), list) and result['legs']:
                        last_leg = result['legs'][-1]
                        sp = last_leg.get('start_pos') if isinstance(last_leg, dict) else None
                        if (isinstance(sp, (list, tuple)) and len(sp) >= 2
                                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in sp[:2])):
                            ref_pos = (float(sp[0]), float(sp[1]))
                    if ref_pos is not None:
                        from .patrol_graph import select_forward_reanchor_idx
                        resume_route_idx = select_forward_reanchor_idx(
                            ref_pos,
                            route,
                            idx,
                            dist_fn=lambda a, b: world_dist(a, b, ratio),
                        )
                    else:
                        resume_route_idx = idx
                continue
            if result['result'] == 'unsafe_route_leg':
                _clear_route_stall_state()
                fin_st = result.get('final') if isinstance(result.get('final'), dict) else None
                cur_pos = (
                    xy(fin_st)
                    if (fin_st and 'pos_x' in fin_st and 'pos_y' in fin_st)
                    else xy(state)
                )
                same_spot_r = yards_to_norm_radius(UNSAFE_LEG_SAME_SPOT_YD, zone)
                if last_unsafe_leg_pos is not None and world_dist(cur_pos, last_unsafe_leg_pos, ratio) < same_spot_r:
                    same_spot_unsafe_legs += 1
                else:
                    last_unsafe_leg_pos = cur_pos
                    same_spot_unsafe_legs = 1
                last_corner = result.get('last_corner_idx')
                has_corner = isinstance(last_corner, (int, float)) and not isinstance(last_corner, bool)
                rejected_idx = (idx + int(last_corner)) % len(route) if has_corner else idx
                if same_spot_unsafe_legs > MAX_SAME_SPOT_UNSAFE_LEGS:
                    report['unsafe_route_leg_abort'] = dict(
                        phase='patrol',
                        same_spot_count=same_spot_unsafe_legs,
                        rejected_route_idx=rejected_idx,
                        pos_world=[round(v, 3) for v in zone_norm_to_world(*cur_pos, zone)],
                    )
                    return 'patrol_unsafe_route_leg'
                if (same_spot_unsafe_legs == 1
                        and has_corner
                        and world_dist(cur_pos, route[rejected_idx], ratio) > yards_to_norm_radius(4, zone)):
                    target_idx = rejected_idx
                else:
                    target_idx = (rejected_idx + same_spot_unsafe_legs) % len(route)
                if world_dist(cur_pos, route[target_idx], ratio) <= yards_to_norm_radius(4, zone):
                    for extra in range(1, len(route)):
                        cand = (target_idx + extra) % len(route)
                        if world_dist(cur_pos, route[cand], ratio) > yards_to_norm_radius(4, zone):
                            target_idx = cand
                            break
                resume_route_idx = target_idx
                force_bypass_approach = True
                report.setdefault('unsafe_route_leg_recoveries', []).append(dict(
                    strike=same_spot_unsafe_legs,
                    rejected_route_idx=rejected_idx,
                    target_route_idx=target_idx,
                    pos_world=[round(v, 3) for v in zone_norm_to_world(*cur_pos, zone)],
                ))
                continue
            if result['result'] == 'route_stalled_replan_required':
                if _handle_route_stalled_replan(result, state, fallback_goal=route[idx], phase='patrol') == 'abort':
                    return 'patrol_route_stalled'
                continue
            if result['result'] in ('outside_patrol_bounds', 'out_of_bounds'):
                if (pat_final and 'pos_x' in pat_final and 'pos_y' in pat_final and route):
                    from .patrol_graph import select_forward_reanchor_idx
                    fin_pos = xy(pat_final)
                    last_c = result.get('last_corner_idx')
                    cur_route_idx = (
                        (idx + int(last_c)) % len(route)
                        if isinstance(last_c, (int, float)) and not isinstance(last_c, bool)
                        else idx
                    )
                    resume_route_idx = select_forward_reanchor_idx(
                        fin_pos,
                        route,
                        cur_route_idx,
                        dist_fn=lambda a, b: world_dist(a, b, ratio),
                    )
                continue
            if result['result'] in ('player_dead', 'combat_pause', 'observation_retry'):
                continue
            return result['result']
        return 'transition_limit'

    combat_error_recovery = None
    try:
        report['task_result'] = task()
    except Exception as exc:
        err_text = str(exc) or repr(exc)
        report.update(task_result='task_error', error=err_text)
        # HR-036 / HR-041 Layer 2: NEVER abandon active/pending combat on capture or task errors!
        handed_off_now = bool(getattr(runtime, 'handed_off', False))
        force_stopped_now = (getattr(runtime, 'command', None) == 'force_stop')
        if _runtime_in_active_combat(runtime) and not handed_off_now and not force_stopped_now:
            fg_restored = _emergency_reclaim_foreground(runtime)
            combat_error_recovery = dict(
                triggered=True,
                reason=err_text,
                foreground_restored=bool(fg_restored),
                safe_finish_result=None,
            )
            report['combat_error_recovery'] = combat_error_recovery
            if hasattr(runtime, 'report') and isinstance(runtime.report, dict):
                runtime.report.setdefault('alerts', []).append(
                    dict(
                        kind='combat_error_recovery_triggered',
                        reason=err_text,
                        foreground_restored=bool(fg_restored),
                        at=round(runtime.clock() - getattr(runtime, 'started', runtime.clock()), 2),
                    )
                )
        elif not handed_off_now and not force_stopped_now and err_text in (
            'capture interrupted',
            'waiting for advancing game frames',
        ):
            _emergency_reclaim_foreground(runtime)
    finally:
        report['durability_guard'] = durability_guard.snapshot()
        if eff_atlas_reporter is not None and hasattr(eff_atlas_reporter, 'stats'):
            report['atlas_hazards'] = eff_atlas_reporter.stats()
        try:
            report['safety'] = finish(after)
        except Exception as exc:
            report['safety'] = dict(result='safe_finish_error', error=str(exc))
        if (combat_error_recovery is not None
                and isinstance(report.get('safety'), dict)
                and report['safety'].get('result') in ('telemetry_unavailable', 'safe_finish_error')
                and not bool(getattr(runtime, 'handed_off', False))
                and getattr(runtime, 'command', None) != 'force_stop'):
            fg_retry = _emergency_reclaim_foreground(runtime)
            if fg_retry:
                combat_error_recovery['foreground_restored'] = True
                try:
                    report['safety'] = finish(after)
                except Exception as exc:
                    report['safety'] = dict(result='safe_finish_error', error=str(exc))
        if combat_error_recovery is not None:
            safety_now = report.get('safety') if isinstance(report.get('safety'), dict) else {}
            combat_error_recovery['safe_finish_result'] = safety_now.get('result')
            report['combat_error_recovery'] = combat_error_recovery
        safety = report['safety']
        final = safety.get('final') or {}
        handed_off = bool(getattr(runtime, 'handed_off', False))
        if handed_off:
            report['handed_off'] = True
        latest_snap = getattr(runtime, 'latest', None)
        report['safe_terminal'] = safety.get('result') in (
            'character_selection_confirmed', 'already_on_character_selection',
        ) or (safety.get('result') == 'guard_completed' and bool(final)
              and not final.get('combat') and not final.get('dead') and final.get('speed') == 0)
        classify_payload = dict(report)
        if not final and isinstance(latest_snap, dict):
            classify_payload['final'] = latest_snap
        report['terminal_state'] = classify_field_terminal_state(
            classify_payload,
            after=after,
            handed_off=handed_off,
        ).value
    return report
