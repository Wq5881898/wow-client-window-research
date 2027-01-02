"""Phase 3A: Live single-ClientRuntime adapter for Unified 1-60 Campaign (`campaign-run`).

Wires the pure `run_campaign_loop` state machine (`campaign_runner.py`) on top of
Phase 1+2 modules with ONE shared `ClientRuntime` session (never spawning nested
`ClientRuntime.live()` windows or duplicating SSOT route/NPC/stage definitions):

- `campaign.py` / `campaign_stages_v1.json`: SSOT 1-60 stage index & planner (HR-033)
- `campaign_runner.py`: unified entry gate, return-to-hub, town, transit, grind, circuit breaker
- `town_executors.py`: single-runtime `build_town_handlers(rt, ...)` (HR-004 zero-chat)
- `travel/router.py`: multi-hop & cross-continent `execute_transit_plan` / `plan_return_to_hub`
- `field_session.py`: single-runtime `run_field_session(rt, profile, ..., after='none')`
- `char_progress.py`: per-GUID atomic persistence (`.cache/wowclient/char_progress_v1.json`)
- `recovery.py` / `transit_guard.py` / `owner.py`: HR-005 / HR-011 / HR-027 / HR-036 safety

Canary & Safety Guards:
- `--dry-run` (live read-only desktop OR `--offline-level` / `--offline-zone-hash` without
  acquiring `ClientRuntime.live()`): emits full planned decision, stage, town & transit plans
  with zero game input and zero disk writes.
- `--allow-zone-transition` (default `False`): single-zone canary gate; gracefully exits with
  `TerminalState.SAFE_OWNED` / `reason='zone_transition_gated'` instead of crossing zones.
- `--handoff-margin-s` (default `180`): stops starting new field legs or town trips when
  remaining session budget `<= handoff_margin_s`, persists `char_progress`, and transitions
  cleanly into `--after guard` / `HANDOFF_CONFIRMED` with zero hard-kill risk.
- `--max-consecutive-failures` (default `2`): circuit breaker passed directly to `run_campaign_loop`.
- `--allow-unverified` (default `False`): blocks live grinding of stages whose SSOT status is
  not `'verified'` unless explicitly opted in.
- `ledger_hook`: optional non-blocking observability callback for Phase 3B `metrics_ledger.py`.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping

from .campaign import (
    CampaignConfig,
    CampaignDecision,
    plan_next_campaign_action,
    resolve_stage_for_level,
)
from .campaign_runner import run_campaign_loop
from .char_progress import (
    CharacterProgressStore,
    DEFAULT_CHAR_PROGRESS_PATH,
    normalize_player_guid,
)
from .constants import (
    ActionBarConfig,
    HASH_ZONE_ELWYNN_FOREST,
    VK_B,
    VK_ESCAPE,
    VK_RETURN,
    ZONE_MAP_ID,
    ZONE_WORLD_MAP_BOUNDS,
    load_live_action_bar_config,
    world_to_zone_norm,
    zone_map_id,
    zone_norm_to_world,
    zone_xy_ratio,
)
from .field_session import load_field_profile, run_field_session
from .navigation import xy
from .owner import ClientRuntime, compute_xp_gain, has_active_or_pending_combat
from .receipts import (
    ActionReceipt,
    SubcheckReceipt,
    TerminalState,
    classify_field_terminal_state,
)
from .recovery import (
    cast_hearthstone_guarded,
    ensure_safe_finish,
    enter_world_from_selection,
    recover_corpse_and_revive,
    release_spirit_servo,
    walk_route_guarded,
)
from .route_library import compute_route_timeout_s
from .run_context import RunContext
from .town_executors import build_town_handlers, resolve_zone_escape_context
from .town_registry import find_town_hub_for_zone, get_town_hub
from .town_service import FlightUnlockTracker
from .transit_guard import enforce_step0_combat_guard
from .travel.router import (
    TRANSIT_NODES,
    TransitLeg,
    TransitPlan,
    execute_transit_plan,
)
from .zone_registry import get_zone_spec


DEFAULT_CAMPAIGN_BUDGET_S: float = 6900.0
DEFAULT_HANDOFF_MARGIN_S: float = 180.0
DEFAULT_SLICE_BUDGET_S: float = 1800.0
DEFAULT_MAX_STEPS: int = 50
DEFAULT_MAX_CONSECUTIVE_FAILURES: int = 2
HEARTHSTONE_ITEM_ID: int = 6948
_ROUTES_DIR: Path = Path(__file__).resolve().parent / 'routes'

_CLEAN_GRIND_RESULTS: frozenset[str] = frozenset({
    'time_budget_complete',
    'target_level_reached',
    'max_laps_complete',
    'recovery_completed',
    'bag_full',
    'stopped_by_command',
    'ok',
    'completed',
    'task_completed',
})

_RECOVERY_GRIND_RESULTS: frozenset[str] = frozenset({
    'player_dead',
    'death_loop_repair_required',
    'recovery_failed',
    'corpse_recovery_failed',
    'release_failed',
    'durability_breaker_tripped',
    'combat_unresolved_timeout',
    'stopped_during_combat_drain',
})


@dataclass(frozen=True)
class LiveCampaignConfig:
    """Runtime & safety configuration for `run_live_campaign` (`wow_cli.py campaign-run`)."""

    target_level: int = 60
    budget_s: float = DEFAULT_CAMPAIGN_BUDGET_S
    handoff_margin_s: float = DEFAULT_HANDOFF_MARGIN_S
    slice_budget_s: float = DEFAULT_SLICE_BUDGET_S
    max_steps: int = DEFAULT_MAX_STEPS
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES
    enter_first: bool = False
    allow_zone_transition: bool = False
    enable_riding: bool = True
    allow_unverified: bool = False
    dry_run: bool = False
    offline_level: int | None = None
    offline_zone_hash: int | None = None
    progress_file: Path | str | None = DEFAULT_CHAR_PROGRESS_PATH
    after: str = 'guard'
    guard_seconds: float = 120.0
    guard_no_logout: bool = False
    logout_reference: str = ''
    player_guid: str | int | None = None
    port: int | None = None
    restore_foreground: bool = True
    prefer_duskwood_20_30: bool = True
    align_zone_transition_to_even_level: bool = True


def _serialize_value(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, TerminalState):
        return val.value
    if isinstance(val, Path):
        return str(val)
    if hasattr(val, 'to_dict') and callable(val.to_dict):
        return _serialize_value(val.to_dict())
    if is_dataclass(val) and not isinstance(val, type):
        return _serialize_value(asdict(val))
    if isinstance(val, Mapping):
        return {str(k): _serialize_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple, set, frozenset)):
        return [_serialize_value(v) for v in val]
    return str(val)


def _normalize_snapshot(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Normalize a raw telemetry snapshot into the canonical fields expected by Campaign modules."""
    if not isinstance(raw, Mapping) or not raw:
        return None
    snap: dict[str, Any] = dict(raw)

    # Mirror money <-> copper so optional riding & town policies always see both.
    if snap.get('copper') is None and snap.get('money') is not None:
        try:
            snap['copper'] = int(snap['money'])
        except (TypeError, ValueError):
            pass
    if snap.get('money') is None and snap.get('copper') is not None:
        try:
            snap['money'] = int(snap['copper'])
        except (TypeError, ValueError):
            pass

    zh = snap.get('zone_hash')
    if zh is not None and not isinstance(zh, bool):
        try:
            zh_int = int(zh)
            snap['zone_hash'] = zh_int
            if snap.get('map_id') is None:
                try:
                    snap['map_id'] = int(zone_map_id(zh_int))
                except (KeyError, ValueError):
                    pass
            if (
                snap.get('world_xyz') is None
                and snap.get('pos_x') is not None
                and snap.get('pos_y') is not None
            ):
                try:
                    wx, wy = zone_norm_to_world(float(snap['pos_x']), float(snap['pos_y']), zh_int)
                    wz = float(snap.get('pos_z', 0.0) or 0.0)
                    snap['world_xyz'] = [round(wx, 3), round(wy, 3), round(wz, 3)]
                except (KeyError, ValueError, TypeError):
                    pass
        except (TypeError, ValueError):
            pass

    if 'has_unspent_talents' not in snap and 'unspent_talents' in snap:
        snap['has_unspent_talents'] = bool(snap['unspent_talents'])

    return snap


def read_live_snapshot(rt: Any) -> dict[str, Any] | None:
    """Read and normalize a fresh snapshot from a single `ClientRuntime` without spawning windows.

    On a newly opened `ClientRuntime.live()` (or right after a loading screen / Hearthstone),
    `FrameGuard` is not yet primed (`telemetry.is_fresh() == False`) and a bare `rt.read()`
    would immediately raise `RuntimeError('waiting for advancing game frames')`. Prime via
    `rt.wait_ready(count=2, timeout=5.0, allow_ui_open=True)` whenever telemetry is not fresh.
    """
    if rt is None:
        return None
    raw = None
    read_state_fn = getattr(rt, 'read_state', None)
    if callable(read_state_fn):
        raw = read_state_fn()
    else:
        wait_ready_fn = getattr(rt, 'wait_ready', None)
        tel = getattr(rt, 'telemetry', None)
        is_fresh_fn = getattr(tel, 'is_fresh', None) if tel is not None else None
        needs_prime = callable(wait_ready_fn) and (
            not callable(is_fresh_fn) or not bool(is_fresh_fn())
        )
        if needs_prime:
            try:
                raw = wait_ready_fn(count=2, timeout=5.0, allow_ui_open=True)
            except TypeError:
                raw = wait_ready_fn()
            except RuntimeError:
                # Character-select screen or loading screen where world telemetry is absent.
                return None
        else:
            read_fn = getattr(rt, 'read', None)
            if callable(read_fn):
                try:
                    raw = read_fn(allow_ui_open=True)
                except TypeError:
                    raw = read_fn()
                except RuntimeError as exc:
                    if callable(wait_ready_fn) and str(exc) in (
                        'waiting for advancing game frames',
                        'capture interrupted',
                    ):
                        try:
                            raw = wait_ready_fn(count=2, timeout=5.0, allow_ui_open=True)
                        except TypeError:
                            raw = wait_ready_fn()
                        except RuntimeError:
                            return None
                    else:
                        raise
            else:
                raw = getattr(rt, 'latest', None)
    return _normalize_snapshot(raw)


def read_readonly_desktop_snapshot() -> dict[str, Any] | None:
    """Read-only live telemetry snapshot for `--dry-run` without acquiring input mutex or sending input."""
    from client_capture import grab_desktop
    from .telemetry import decode_live_frame

    image = grab_desktop()
    raw = decode_live_frame(image)
    return _normalize_snapshot(raw)


def build_offline_snapshot(
    *,
    offline_level: int | None,
    offline_zone_hash: int | None = None,
    player_guid: str | int | None = None,
    hearth_ready: bool = True,
) -> dict[str, Any]:
    """Construct a deterministic offline snapshot for `--dry-run --offline-level ...`."""
    level = int(offline_level) if offline_level is not None else 1
    snap: dict[str, Any] = {
        'level': level,
        'xp': 0,
        'xp_max': 1000,
        'health': 100,
        'max_health': 100,
        'bag_items': 0,
        'money': 0,
        'copper': 0,
        'dead': False,
        'combat': False,
        'casting': False,
        'corpse_exists': False,
        'chat_open': False,
        'game_menu': False,
        'on_selection_screen': False,
        'has_unspent_talents': False,
        'min_durability_pct': 100.0,
        'hearth_ready': bool(hearth_ready),
    }
    if offline_zone_hash is not None:
        snap['zone_hash'] = int(offline_zone_hash)
    norm_guid = normalize_player_guid(player_guid)
    if norm_guid is not None:
        snap['player_guid'] = norm_guid
    return _normalize_snapshot(snap) or snap


def _zone_mode_from_hash(zone_hash: int | None) -> str:
    if zone_hash is None:
        return 'elwynn'
    try:
        spec = get_zone_spec(int(zone_hash))
        return spec.key
    except KeyError:
        return 'elwynn'


def _escape_context_for_snapshot(snap: Mapping[str, Any] | None) -> tuple[Callable, Callable]:
    zh = snap.get('zone_hash') if isinstance(snap, Mapping) else None
    zone_mode = _zone_mode_from_hash(zh)
    bounds_fn, heading_fn, _ratio = resolve_zone_escape_context(zone_mode, zone_hash=zh)
    return heading_fn, bounds_fn


def _load_optional_reference_images(logout_reference: str = '') -> Any:
    """Load optional character-select reference PNG(s) without crashing if absent."""
    try:
        from PIL import Image
    except Exception:
        return None
    cache_dir = Path(__file__).resolve().parents[2] / '.cache' / 'desktop-check'
    candidates: list[Path] = []
    if logout_reference:
        p = Path(logout_reference)
        candidates.append(p if p.is_absolute() else (cache_dir / p))
    else:
        candidates.append(cache_dir / 'park_before.png')
        candidates.append(cache_dir / 'ghost_char_select.png')
    imgs = []
    for path in candidates:
        if path.is_file():
            try:
                with Image.open(path) as raw:
                    imgs.append(raw.convert('RGB'))
            except Exception:
                continue
    if not imgs:
        return None
    return imgs[0] if len(imgs) == 1 else imgs


def _tap_runtime_key(
    rt: Any,
    vk: int,
    *,
    hold_s: float = 0.05,
    wait_s: float = 0.15,
    require_fresh: bool = True,
) -> bool:
    """Tap a single virtual key via `ClientRuntime` external input primitives (HR-004).

    When `require_fresh=False`, follows `town._tap_key_unoccluded` so open UI panels
    (e.g. Backpack occluding the telemetry strip) do not block toggling bags cleanly,
    while preserving compatibility with minimal mocked runtimes.
    """
    tap_fn = getattr(rt, 'tap_key', None)
    send_fn = getattr(rt, 'send_key', None)
    sleep_fn = getattr(rt, 'sleep', time.sleep)
    if not require_fresh:
        if callable(tap_fn):
            try:
                tap_fn(vk, duration=hold_s, require_fresh=False)
                sleep_fn(wait_s)
                return True
            except TypeError:
                try:
                    tap_fn(vk, require_fresh=False)
                    sleep_fn(wait_s)
                    return True
                except TypeError:
                    pass
        if callable(send_fn):
            try:
                send_fn(vk, True, require_fresh=False)
                sleep_fn(hold_s)
                send_fn(vk, False, require_fresh=False)
                sleep_fn(wait_s)
                return True
            except TypeError:
                pass
    if callable(tap_fn):
        tap_fn(vk)
        sleep_fn(wait_s)
        return True
    if callable(send_fn):
        send_fn(vk, True)
        sleep_fn(hold_s)
        send_fn(vk, False)
        sleep_fn(wait_s)
        return True
    return False


def build_live_entry_handlers(
    rt: Any,
    *,
    enter_first: bool = False,
    ctx: RunContext | None = None,
    action_bar: ActionBarConfig | None = None,
    enter_world_fn: Callable[[], Any] | None = None,
    corpse_recover_fn: Callable[[], Any] | None = None,
    guard_fn: Callable[..., Any] | None = None,
    popup_fn: Callable[[], Any] | None = None,
    logout_reference: str = '',
) -> dict[str, Callable]:
    """Bind `run_campaign_loop` entry/recovery/popup/combat-guard hooks onto ONE `ClientRuntime`."""
    bar = action_bar if action_bar is not None else load_live_action_bar_config()

    def _enter_fn() -> dict[str, Any]:
        if enter_world_fn is not None:
            res = enter_world_fn()
            return res if isinstance(res, dict) else {'ok': bool(res)}
        ref = _load_optional_reference_images(logout_reference)
        res = enter_world_from_selection(
            rt,
            reference_image=ref,
            allow_ghost_or_alive=True,
        )
        ok = isinstance(res, dict) and str(res.get('result', '')).startswith('entered_')
        return {'ok': ok, **(res if isinstance(res, dict) else {'raw': res})}

    def _close_ui_fn(state: dict | None = None) -> dict[str, Any]:
        if popup_fn is not None:
            res = popup_fn()
            return res if isinstance(res, dict) else {'ok': bool(res)}
        _tap_runtime_key(rt, VK_ESCAPE)
        if isinstance(state, Mapping) and state.get('chat_open'):
            cur = read_live_snapshot(rt)
            if cur and cur.get('chat_open'):
                _tap_runtime_key(rt, VK_RETURN)
        return {'ok': True, 'action': 'close_ui'}

    def _esc_fn() -> dict[str, Any]:
        _tap_runtime_key(rt, VK_ESCAPE)
        return {'ok': True, 'key': 'escape'}

    def _popup_enter_fn() -> dict[str, Any]:
        _tap_runtime_key(rt, VK_RETURN)
        return {'ok': True, 'key': 'return'}

    def _menu_relog_fn() -> dict[str, Any]:
        if popup_fn is not None:
            res = popup_fn()
            return res if isinstance(res, dict) else {'ok': bool(res)}
        ref = _load_optional_reference_images(logout_reference)
        fin = ensure_safe_finish(
            rt,
            after='logout',
            selection_reference=ref if not isinstance(ref, list) else ref[0],
            action_bar=bar,
        )
        ok = isinstance(fin, dict) and fin.get('result') in (
            'character_selection_confirmed',
            'already_on_character_selection',
        )
        return {'ok': ok, 'safe_finish': fin}

    def _release_fn() -> dict[str, Any]:
        res = release_spirit_servo(rt)
        ok = isinstance(res, dict) and res.get('result') == 'released_to_graveyard'
        return {'ok': ok, **(res if isinstance(res, dict) else {'raw': res})}

    def _corpse_run_fn() -> dict[str, Any]:
        if corpse_recover_fn is not None:
            res = corpse_recover_fn()
            return res if isinstance(res, dict) else {'ok': bool(res)}
        snap = read_live_snapshot(rt) or {}
        zh = snap.get('zone_hash') or (ctx.zone_hash if ctx is not None else None)
        heading_fn, bounds_fn = _escape_context_for_snapshot(snap)
        kwargs: dict[str, Any] = {
            'action_bar': bar,
            'exit_heading_fn': heading_fn,
            'in_bounds': bounds_fn,
            'flee_only': True,
        }
        if zh is not None:
            zh_int = int(zh)
            kwargs['expected_zone_hash'] = zh_int
            kwargs['ghost_xy_ratio'] = zone_xy_ratio(zh_int)
            if zh_int != HASH_ZONE_ELWYNN_FOREST:
                # Never fall back to hardcoded Eastvale (Elwynn) graveyard waypoints outside Elwynn.
                kwargs['waypoints'] = ()
                kwargs['exit_waypoints'] = ()
                kwargs['direct_corpse_approach'] = True
        try:
            from .nav3d import Detour3DNavigator
            _nav = Detour3DNavigator()
            if _nav.available():
                kwargs['nav3d'] = _nav
        except Exception:
            pass
        if ctx is not None:
            bmh = getattr(ctx, 'baseline_max_health', None)
            if bmh is not None:
                kwargs['expected_max_health'] = int(bmh)
        res = recover_corpse_and_revive(rt, **kwargs)
        ok = isinstance(res, dict) and res.get('result') in (
            'revived_and_certified',
            'recovered',
            'already_alive',
            'ok',
        )
        return {'ok': ok, **(res if isinstance(res, dict) else {'raw': res})}

    def _combat_guard_fn(*_args: Any) -> dict[str, Any]:
        if guard_fn is not None:
            res = guard_fn()
            return res if isinstance(res, dict) else {'ok': bool(res)}
        snap = read_live_snapshot(rt) or {}
        heading_fn, bounds_fn = _escape_context_for_snapshot(snap)
        res = enforce_step0_combat_guard(
            rt,
            snap,
            origin='campaign_entry_guard',
            action_bar=bar,
            heading_fn=heading_fn,
            in_bounds=bounds_fn,
            nova_tracker=(ctx.nova_tracker if ctx is not None else None),
            blink_tracker=(ctx.blink_tracker if ctx is not None else None),
        )
        post = read_live_snapshot(rt) or (res.get('state') if isinstance(res, dict) else {}) or {}
        if not post.get('dead') and has_active_or_pending_combat(post):
            fin = ensure_safe_finish(
                rt,
                after='none',
                action_bar=bar,
                escape_heading_fn=heading_fn,
                escape_bounds_fn=bounds_fn,
            )
            post = (fin.get('final') if isinstance(fin, dict) else None) or read_live_snapshot(rt) or post
        ok = bool(res.get('ok', True)) if isinstance(res, dict) else bool(res)
        ok = ok and not bool(post.get('dead')) and not bool(post.get('combat'))
        return {
            'ok': ok,
            'dead': bool(post.get('dead')),
            'combat': bool(post.get('combat')),
            'result': (res.get('result') if isinstance(res, dict) else ('ok' if ok else 'combat_guard_failed')),
            'state': post,
        }

    handlers: dict[str, Callable] = {
        'close_ui_fn': _close_ui_fn,
        'esc_fn': _esc_fn,
        'popup_enter_fn': _popup_enter_fn,
        'menu_relog_fn': _menu_relog_fn,
        'release_fn': _release_fn,
        'corpse_run_fn': _corpse_run_fn,
        'combat_guard_fn': _combat_guard_fn,
    }
    if enter_first or enter_world_fn is not None:
        handlers['enter_fn'] = _enter_fn
    return handlers


def cast_hearthstone_zero_chat(rt: Any) -> dict[str, Any]:
    """Cast Hearthstone (item 6948) via read-only addon bag scan + external right-click (HR-004).

    Uses the live-verified `ReadOnlyLuaMerchantScanner` (`scan_bag` -> `frame_idx`, `item_idx`,
    `raw_x`, `raw_y`) + `click_named_button(..., button='right', coord_space='raw')` primitives
    from `wowclient.town`. Zero chat typing (`/use` / `/run` is NEVER invoked), uses unoccluded
    `VK_B` taps (`require_fresh=False`), catches `builtin_town_strip_timeout` / scanner
    `RuntimeError` cleanly, and NEVER sends `VK_ESCAPE` in cleanup so an active 10s Hearthstone
    cast is never cancelled.
    """
    from .town import (
        ReadOnlyLuaMerchantScanner,
        _is_builtin_strip_timeout_error,
        _toggle_bag_via_bar,
        click_named_button,
    )

    latest = getattr(rt, 'latest', None)
    if isinstance(latest, Mapping):
        if latest.get('dead'):
            return {'ok': False, 'reason': 'hearth_player_dead'}
        if latest.get('combat'):
            return {'ok': False, 'reason': 'hearth_in_combat'}

    sleep_fn = getattr(rt, 'sleep', time.sleep)
    scanner = ReadOnlyLuaMerchantScanner(rt, scanner_mode='builtin_addon', builtin_detect_timeout=2.5)
    toggled_bag0 = False
    opened_extra_bag: int | None = None
    bag_bar_coords: dict[int, tuple[int, int]] = {}
    try:
        try:
            setup_res = scanner.setup()
        except RuntimeError as exc:
            return {
                'ok': False,
                'reason': (
                    'hearth_scanner_strip_timeout'
                    if _is_builtin_strip_timeout_error(exc)
                    else 'hearth_scanner_setup_error'
                ),
                'error': str(exc),
            }
        if not setup_res.get('ok'):
            _tap_runtime_key(rt, VK_B, wait_s=0.65, require_fresh=False)
            toggled_bag0 = True
            try:
                setup_res = scanner.setup()
            except RuntimeError as exc:
                return {
                    'ok': False,
                    'reason': (
                        'hearth_scanner_strip_timeout'
                        if _is_builtin_strip_timeout_error(exc)
                        else 'hearth_scanner_setup_error'
                    ),
                    'error': str(exc),
                }
        if not setup_res.get('ok'):
            # Recovery tap in case Backpack was already open during initial lag and tap #1 closed it.
            _tap_runtime_key(rt, VK_B, wait_s=0.65, require_fresh=False)
            toggled_bag0 = not toggled_bag0
            try:
                setup_res = scanner.setup()
            except RuntimeError as exc:
                return {
                    'ok': False,
                    'reason': (
                        'hearth_scanner_strip_timeout'
                        if _is_builtin_strip_timeout_error(exc)
                        else 'hearth_scanner_setup_error'
                    ),
                    'error': str(exc),
                }
        if not setup_res.get('ok'):
            return {'ok': False, 'reason': 'hearth_scanner_' + str(setup_res.get('reason', 'setup_failed'))}

        try:
            mstatus = scanner.read_merchant_status()
        except RuntimeError as exc:
            return {
                'ok': False,
                'reason': (
                    'hearth_scanner_strip_timeout'
                    if _is_builtin_strip_timeout_error(exc)
                    else 'hearth_scanner_status_error'
                ),
                'error': str(exc),
            }
        open_mask = int(mstatus.get('open_bags_mask', 0) or 0)
        bag_slots = mstatus.get('bag_slots', [16, 0, 0, 0, 0]) or [16, 0, 0, 0, 0]
        if hasattr(scanner, 'read_bag_bar_coords'):
            try:
                bag_bar_coords = scanner.read_bag_bar_coords() or {}
            except RuntimeError as exc:
                return {
                    'ok': False,
                    'reason': (
                        'hearth_scanner_strip_timeout'
                        if _is_builtin_strip_timeout_error(exc)
                        else 'hearth_scanner_bag_bar_error'
                    ),
                    'error': str(exc),
                }

        target_bag: int | None = None
        target_item: dict[str, Any] | None = None
        target_scan: dict[str, Any] | None = None
        for bag_idx in range(min(5, len(bag_slots))):
            if int(bag_slots[bag_idx] or 0) <= 0:
                continue
            try:
                scan = scanner.scan_bag(bag_idx)
            except RuntimeError as exc:
                return {
                    'ok': False,
                    'reason': (
                        'hearth_scanner_strip_timeout'
                        if _is_builtin_strip_timeout_error(exc)
                        else 'hearth_scanner_bag_error'
                    ),
                    'bag': bag_idx,
                    'error': str(exc),
                }
            for item in (scan.get('items', ()) or ()):
                if int(item.get('item_id', 0) or 0) == HEARTHSTONE_ITEM_ID:
                    target_bag = bag_idx
                    target_item = dict(item)
                    target_scan = dict(scan)
                    break
            if target_bag is not None:
                break
        if target_bag is None or target_item is None:
            return {'ok': False, 'reason': 'hearthstone_not_found_in_bags'}

        target_slot = int(target_item.get('slot', 0) or 0)
        frame_idx = int((target_scan or {}).get('frame_idx', 0) or 0)
        raw_x = int(target_item.get('raw_x', 0) or 0)
        raw_y = int(target_item.get('raw_y', 0) or 0)
        item_idx = int(target_item.get('item_idx', 0) or 0)

        # Ensure the bag holding Hearthstone is visibly open so ContainerFrameNItemM coords populate.
        if not frame_idx or (raw_x == 0 and raw_y == 0) or not (open_mask & (1 << target_bag)):
            if not (open_mask & (1 << target_bag)):
                if target_bag == 0:
                    _tap_runtime_key(rt, VK_B, wait_s=0.45, require_fresh=False)
                    toggled_bag0 = not toggled_bag0
                elif bag_bar_coords.get(target_bag) and bag_bar_coords[target_bag] != (0, 0):
                    try:
                        open_res = _toggle_bag_via_bar(rt, target_bag, bag_bar_coords, budget=4.5)
                    except RuntimeError as exc:
                        return {
                            'ok': False,
                            'reason': 'hearthstone_bag_open_error',
                            'bag': target_bag,
                            'slot': target_slot,
                            'error': str(exc),
                        }
                    if not open_res or not open_res.get('ok'):
                        return {
                            'ok': False,
                            'reason': 'hearthstone_bag_open_failed',
                            'bag': target_bag,
                            'slot': target_slot,
                        }
                    opened_extra_bag = target_bag
                else:
                    return {
                        'ok': False,
                        'reason': 'hearthstone_bag_bar_coord_unavailable',
                        'bag': target_bag,
                        'slot': target_slot,
                    }
                sleep_fn(0.20)
            try:
                target_scan = scanner.scan_bag(target_bag)
            except RuntimeError as exc:
                return {
                    'ok': False,
                    'reason': (
                        'hearth_scanner_strip_timeout'
                        if _is_builtin_strip_timeout_error(exc)
                        else 'hearth_scanner_bag_error'
                    ),
                    'bag': target_bag,
                    'slot': target_slot,
                    'error': str(exc),
                }
            frame_idx = int((target_scan or {}).get('frame_idx', 0) or 0)
            target_item = next(
                (
                    dict(it)
                    for it in ((target_scan or {}).get('items', ()) or ())
                    if int(it.get('item_id', 0) or 0) == HEARTHSTONE_ITEM_ID
                ),
                target_item,
            )
            raw_x = int(target_item.get('raw_x', 0) or 0)
            raw_y = int(target_item.get('raw_y', 0) or 0)
            item_idx = int(target_item.get('item_idx', 0) or 0)

        if not frame_idx or not item_idx or (raw_x == 0 and raw_y == 0):
            return {
                'ok': False,
                'reason': 'hearthstone_slot_coord_unavailable',
                'bag': target_bag,
                'slot': target_slot,
                'frame_idx': frame_idx,
                'item_idx': item_idx,
            }

        btn_name = f'ContainerFrame{frame_idx}Item{item_idx}'
        try:
            click_res = click_named_button(
                rt,
                (raw_x, raw_y),
                btn_name,
                button='right',
                coord_space='raw',
                budget=4.5,
                tolerance=5.0,
            )
        except RuntimeError as exc:
            return {
                'ok': False,
                'reason': 'hearthstone_click_error',
                'bag': target_bag,
                'slot': target_slot,
                'button': btn_name,
                'error': str(exc),
            }
        if not click_res or not click_res.get('ok'):
            return {
                'ok': False,
                'reason': 'hearthstone_click_' + str((click_res or {}).get('reason', 'failed')),
                'bag': target_bag,
                'slot': target_slot,
                'button': btn_name,
            }
        sleep_fn(0.35)
        return {
            'ok': True,
            'reason': 'hearthstone_clicked',
            'bag': target_bag,
            'slot': target_slot,
            'button': btn_name,
        }
    finally:
        if opened_extra_bag is not None and bag_bar_coords.get(opened_extra_bag):
            try:
                _toggle_bag_via_bar(rt, opened_extra_bag, bag_bar_coords, budget=2.5)
            except Exception:
                pass
        if toggled_bag0:
            try:
                _tap_runtime_key(rt, VK_B, wait_s=0.15, require_fresh=False)
            except Exception:
                pass


_EXTRA_OVERLAND_ZONE_BOUNDS: dict[int, tuple[float, float, float, float]] = {
    208: (-866.6666, -4466.6665, -133.3333, -2533.3333),     # Arathi Highlands (map 0)
    13454: (1066.6666, -2133.3333, 400.0000, -1733.3333),    # Hillsbrad Foothills (map 0)
    40915: (2622.9165, -7510.4165, 1612.4999, -5143.7500),   # The Barrens (map 1)
    30955: (-433.3333, -4833.3330, -3966.6665, -6899.9995),  # Thousand Needles (map 1)
    12808: (2941.6665, -3608.3333, 8333.3330, 3966.6665),    # Darkshore (map 1)
    31228: (1699.9999, -4066.6665, 4672.9165, 829.1666),     # Ashenvale (map 1)
    49173: (1641.6666, -4108.3330, 7133.3330, 3299.9998),    # Felwood (map 1)
    24859: (-1381.2500, -3689.5833, 8491.6660, 6952.0830),   # Moonglade (map 1)
}
_EXTRA_OVERLAND_ZONE_MAP_ID: dict[int, int] = {
    208: 0,
    13454: 0,
    40915: 1,
    30955: 1,
    12808: 1,
    31228: 1,
    49173: 1,
    24859: 1,
}

_NODE_FALLBACK_WORLD_XY: dict[str, tuple[float, float]] = {
    'goldshire': (-9462.7, 94.0),
    'elwynn_field': (-9650.8, -79.7),
    'westfall_field': (-10435.0, 995.0),
    'duskwood_field': (-10489.7, -958.9),
    'nesingwary': (-11609.3, -53.0),
    'wetlands_field': (-2805.0, -2035.0),
    'wpl_field': (1832.1, -2004.7),
    'dustwallow': (-3549.5, -2978.3),
    'tanaris_field': (-7310.0, -3765.0),
    'winterspring_field': (7485.8, -4976.5),
}


def _overland_zone_bounds(zone_hash: int | None) -> tuple[float, float, float, float] | None:
    if zone_hash is None:
        return None
    zh = int(zone_hash)
    if zh in ZONE_WORLD_MAP_BOUNDS:
        return ZONE_WORLD_MAP_BOUNDS[zh]
    return _EXTRA_OVERLAND_ZONE_BOUNDS.get(zh)


def _overland_world_to_norm(wx: float, wy: float, zone_hash: int) -> tuple[float, float]:
    zh = int(zone_hash)
    if zh in ZONE_WORLD_MAP_BOUNDS:
        nx, ny = world_to_zone_norm(wx, wy, zh)
        return (float(nx), float(ny))
    left, right, top, bottom = _EXTRA_OVERLAND_ZONE_BOUNDS[zh]
    return (
        float((float(wy) - left) / (right - left)),
        float((float(wx) - top) / (bottom - top)),
    )


def _overland_norm_to_world(pos_x: float, pos_y: float, zone_hash: int) -> tuple[float, float]:
    zh = int(zone_hash)
    if zh in ZONE_WORLD_MAP_BOUNDS:
        wx, wy = zone_norm_to_world(pos_x, pos_y, zh)
        return (float(wx), float(wy))
    left, right, top, bottom = _EXTRA_OVERLAND_ZONE_BOUNDS[zh]
    return (
        float(top + float(pos_y) * (bottom - top)),
        float(left + float(pos_x) * (right - left)),
    )


def _overland_xy_ratio(zone_hash: int | None) -> float | None:
    if zone_hash is None:
        return None
    zh = int(zone_hash)
    if zh in ZONE_WORLD_MAP_BOUNDS:
        return float(zone_xy_ratio(zh))
    bounds = _EXTRA_OVERLAND_ZONE_BOUNDS.get(zh)
    if bounds is None:
        return None
    left, right, top, bottom = bounds
    return float(abs(top - bottom) / max(1.0, abs(left - right)))


def _node_anchor_world_xy(node_key: str | None) -> tuple[float, float] | None:
    if not node_key:
        return None
    norm = str(node_key).strip().lower()
    if norm in _NODE_FALLBACK_WORLD_XY:
        return _NODE_FALLBACK_WORLD_XY[norm]
    spec = TRANSIT_NODES.get(norm)
    fm_key = spec.flight_master_key if spec is not None else norm
    if fm_key:
        from .town import FLIGHT_MASTER_PROFILES

        fm = FLIGHT_MASTER_PROFILES.get(fm_key)
        if fm is not None and fm.world_xyz and len(fm.world_xyz) >= 2:
            return (float(fm.world_xyz[0]), float(fm.world_xyz[1]))
    return None


def _extract_xyz_point(item: Any) -> tuple[float, float, float] | None:
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        try:
            wx = float(item[0])
            wy = float(item[1])
            wz = float(item[2]) if len(item) >= 3 and item[2] is not None else 0.0
            return (wx, wy, wz)
        except (TypeError, ValueError):
            return None
    if isinstance(item, Mapping):
        for key in ('xyz', 'world_xyz', 'world', 'pos'):
            val = item.get(key)
            if isinstance(val, (list, tuple)) and len(val) >= 2:
                return _extract_xyz_point(val)
        if 'x' in item and 'y' in item:
            try:
                return (float(item['x']), float(item['y']), float(item.get('z', 0.0) or 0.0))
            except (TypeError, ValueError):
                return None
    return None


def _append_world_points(dst: list[tuple[float, float, float]], items: Any) -> None:
    if not isinstance(items, (list, tuple)):
        return
    for item in items:
        pt = _extract_xyz_point(item)
        if pt is None:
            continue
        if dst and math.hypot(pt[0] - dst[-1][0], pt[1] - dst[-1][1]) < 1e-3 and abs(pt[2] - dst[-1][2]) < 1e-3:
            continue
        dst.append(pt)


def _extract_route_plan_v2_routes(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    candidates: Any = None
    data_blk = raw.get('data')
    if isinstance(data_blk, Mapping) and isinstance(data_blk.get('routes'), list):
        candidates = data_blk.get('routes')
    elif isinstance(raw.get('routes'), list):
        candidates = raw.get('routes')
    if not isinstance(candidates, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in candidates:
        if not isinstance(entry, Mapping):
            continue
        pts: list[tuple[float, float, float]] = []
        for field in ('waypoints', 'waypoints_world', 'waypoints_annotated'):
            if isinstance(entry.get(field), list) and entry[field]:
                _append_world_points(pts, entry[field])
                if pts:
                    break
        if pts:
            out.append({
                'name': str(entry.get('name') or ''),
                'type': str(entry.get('type') or '').strip().lower(),
                'pts': pts,
            })
    return out


def _select_v2_subroutes(
    routes: list[dict[str, Any]],
    *,
    from_node: str | None = None,
    to_node: str | None = None,
) -> list[tuple[float, float, float]]:
    if not routes:
        return []
    travel_only = [r for r in routes if r.get('type') == 'travel']
    pool = travel_only if travel_only else routes

    def _concat(sub: list[dict[str, Any]]) -> list[tuple[float, float, float]]:
        merged: list[tuple[float, float, float]] = []
        for r in sub:
            _append_world_points(merged, r['pts'])
        return merged

    if len(pool) > 1 and from_node and to_node:
        from_xy = _node_anchor_world_xy(from_node)
        to_xy = _node_anchor_world_xy(to_node)
        if from_xy is not None and to_xy is not None:
            best_score: float | None = None
            best_pts: list[tuple[float, float, float]] | None = None
            for i in range(len(pool)):
                for j in range(i, len(pool)):
                    cand = _concat(pool[i : j + 1])
                    if not cand:
                        continue
                    s_pt, e_pt = cand[0], cand[-1]
                    fwd = math.hypot(s_pt[0] - from_xy[0], s_pt[1] - from_xy[1]) + math.hypot(e_pt[0] - to_xy[0], e_pt[1] - to_xy[1])
                    rev = math.hypot(e_pt[0] - from_xy[0], e_pt[1] - from_xy[1]) + math.hypot(s_pt[0] - to_xy[0], s_pt[1] - to_xy[1])
                    score = min(fwd, rev)
                    if best_score is None or score < best_score - 1.0:
                        best_score = score
                        best_pts = cand
            if best_pts is not None:
                return best_pts

    return _concat(pool)


def load_overland_waypoints_world(
    route_ref: str,
    *,
    from_node: str | None = None,
    to_node: str | None = None,
    reverse_hint: bool = False,
) -> tuple[tuple[float, float, float], ...]:
    """Load world-XYZ waypoint sequence from any SSOT repo route schema.

    Supports:
      - `waypoints_world`
      - `waypoints_annotated` (`world_xyz` / `xyz`)
      - `patrol_route` (list or dict with `waypoints` / `waypoints_world` / `waypoints_annotated`)
      - `route-plan/v2` (`data.routes[].waypoints[].xyz` and top-level `routes[].waypoints[].xyz`)
      - nested corridor payloads (`goldshire_to_sw_tram_portal_world`, `if_tram_exit_to_if_gates_world`)
    """
    route_path = Path(route_ref)
    if not route_path.is_absolute():
        route_path = _ROUTES_DIR / route_ref
    if not route_path.is_file():
        return ()
    raw = json.loads(route_path.read_text(encoding='utf-8'))
    if not isinstance(raw, Mapping):
        return ()

    world_pts: list[tuple[float, float, float]] = []

    if isinstance(raw.get('waypoints_world'), list) and raw['waypoints_world']:
        _append_world_points(world_pts, raw['waypoints_world'])
    elif isinstance(raw.get('waypoints_annotated'), list) and raw['waypoints_annotated']:
        _append_world_points(world_pts, raw['waypoints_annotated'])
    elif raw.get('patrol_route') is not None:
        pr = raw['patrol_route']
        if isinstance(pr, list):
            _append_world_points(world_pts, pr)
        elif isinstance(pr, Mapping):
            for field in ('waypoints_world', 'waypoints_annotated', 'waypoints'):
                if isinstance(pr.get(field), list) and pr[field]:
                    _append_world_points(world_pts, pr[field])
                    if world_pts:
                        break
    else:
        v2_routes = _extract_route_plan_v2_routes(raw)
        if v2_routes:
            world_pts = _select_v2_subroutes(v2_routes, from_node=from_node, to_node=to_node)
        else:
            # Nested corridor schemas such as `elwynn_goldshire_to_ironforge_v1.json`.
            node_pair = {str(from_node or '').strip().lower(), str(to_node or '').strip().lower()}
            if 'ironforge' in node_pair and not ({'goldshire', 'stormwind'} & node_pair):
                if_blk = raw.get('if_tram_exit_to_if_gates_world')
                if isinstance(if_blk, Mapping):
                    _append_world_points(world_pts, if_blk.get('waypoints_world'))
            if not world_pts:
                sw_blk = raw.get('goldshire_to_sw_tram_portal_world')
                if isinstance(sw_blk, Mapping):
                    _append_world_points(world_pts, sw_blk.get('waypoints_world'))

    if not world_pts:
        return ()

    # Slice corridor cleanly if `from_node` or `to_node` matches an explicit
    # `start_anchor` / `intermediate_anchors` / `end_anchor` (e.g. Auberdine <->
    # Talonbranch Glade <-> Everlook sharing `auberdine_to_everlook_v1.json`).
    if from_node and to_node and len(world_pts) >= 2:
        anchor_indices: dict[str, int] = {}
        sa = raw.get('start_anchor')
        if isinstance(sa, Mapping) and sa.get('node_key'):
            anchor_indices[str(sa['node_key']).strip().lower()] = 0
        ea = raw.get('end_anchor')
        if isinstance(ea, Mapping) and ea.get('node_key'):
            anchor_indices[str(ea['node_key']).strip().lower()] = len(world_pts) - 1
        ia_list = raw.get('intermediate_anchors')
        if isinstance(ia_list, list):
            for entry in ia_list:
                if isinstance(entry, Mapping) and entry.get('node_key') and entry.get('waypoint_index') is not None:
                    idx_val = max(0, min(len(world_pts) - 1, int(entry['waypoint_index'])))
                    anchor_indices[str(entry['node_key']).strip().lower()] = idx_val
        fn_key = str(from_node).strip().lower()
        tn_key = str(to_node).strip().lower()
        if fn_key in anchor_indices and tn_key in anchor_indices and fn_key != tn_key:
            i_from = anchor_indices[fn_key]
            i_to = anchor_indices[tn_key]
            if i_from < i_to:
                world_pts = world_pts[i_from : i_to + 1]
            else:
                world_pts = list(reversed(world_pts[i_to : i_from + 1]))
            return tuple(world_pts)

    if reverse_hint:
        world_pts.reverse()
    elif from_node and to_node and len(world_pts) >= 2:
        from_xy = _node_anchor_world_xy(from_node)
        to_xy = _node_anchor_world_xy(to_node)
        if from_xy is not None and to_xy is not None:
            fwd = (
                math.hypot(world_pts[0][0] - from_xy[0], world_pts[0][1] - from_xy[1])
                + math.hypot(world_pts[-1][0] - to_xy[0], world_pts[-1][1] - to_xy[1])
            )
            rev = (
                math.hypot(world_pts[-1][0] - from_xy[0], world_pts[-1][1] - from_xy[1])
                + math.hypot(world_pts[0][0] - to_xy[0], world_pts[0][1] - to_xy[1])
            )
            if rev + 1.0 < fwd:
                world_pts.reverse()

    return tuple(world_pts)


def load_overland_timbermaw_policy(route_ref: str | None) -> dict[str, Any] | None:
    """Return Timbermaw Hold tunnel sprint/GY fallback metadata if present on an overland route."""
    if not route_ref:
        return None
    route_path = Path(route_ref)
    if not route_path.is_absolute():
        route_path = _ROUTES_DIR / route_ref
    if not route_path.is_file():
        return None
    try:
        raw = json.loads(route_path.read_text(encoding='utf-8'))
    except Exception:
        return None
    seg = raw.get('timbermaw_tunnel_segment') if isinstance(raw, Mapping) else None
    if not isinstance(seg, Mapping):
        return None
    return {
        'sprint_mode': str(seg.get('sprint_mode') or 'ice_barrier_blink_nova'),
        'forward_escape': bool(seg.get('forward_escape', True)),
        'winterspring_gy_fallback': bool(seg.get('winterspring_gy_fallback', True)),
        'winterspring_gy_world': list(seg.get('winterspring_gy_world') or ()),
        'entry_world': list(seg.get('entry_world') or ()),
        'exit_world': list(seg.get('exit_world') or ()),
        'start_index': seg.get('start_index'),
        'end_index': seg.get('end_index'),
    }


def _point_inside_zone_bounds(wx: float, wy: float, zone_hash: int, *, margin: float = 0.0) -> bool:
    bounds = _overland_zone_bounds(zone_hash)
    if bounds is None:
        return False
    nx, ny = _overland_world_to_norm(wx, wy, zone_hash)
    return (-margin <= nx <= 1.0 + margin) and (-margin <= ny <= 1.0 + margin)


def _infer_zone_hash_for_world_xy(
    wx: float,
    wy: float,
    *,
    map_id: int | None = None,
    prefer_zone_hash: int | None = None,
) -> int | None:
    if prefer_zone_hash is not None and _point_inside_zone_bounds(wx, wy, int(prefer_zone_hash)):
        return int(prefer_zone_hash)

    all_bounds: dict[int, tuple[float, float, float, float]] = dict(ZONE_WORLD_MAP_BOUNDS)
    all_bounds.update(_EXTRA_OVERLAND_ZONE_BOUNDS)
    all_maps: dict[int, int] = dict(ZONE_MAP_ID)
    all_maps.update(_EXTRA_OVERLAND_ZONE_MAP_ID)

    best_zh: int | None = None
    best_area: float | None = None
    for zh, (left, right, top, bottom) in all_bounds.items():
        if map_id is not None and all_maps.get(zh) != int(map_id):
            continue
        nx = (float(wy) - left) / (right - left)
        ny = (float(wx) - top) / (bottom - top)
        if 0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0:
            area = abs(right - left) * abs(bottom - top)
            if best_area is None or area < best_area:
                best_area = area
                best_zh = int(zh)
    return best_zh


def classify_world_route_zones(
    world_pts: tuple[tuple[float, float, float], ...] | list[tuple[float, float, float]],
    *,
    map_id: int | None = None,
    initial_zone_hash: int | None = None,
) -> tuple[list[int | None], tuple[int, ...]]:
    """Classify each world-XYZ point to a `zone_hash` and return `(per_point_zones, unique_zones_in_order)`."""
    per_pt: list[int | None] = []
    ordered_unique: list[int] = []
    cur_zh = int(initial_zone_hash) if initial_zone_hash is not None else None
    for pt in world_pts:
        zh = _infer_zone_hash_for_world_xy(pt[0], pt[1], map_id=map_id, prefer_zone_hash=cur_zh)
        per_pt.append(zh)
        if zh is not None:
            cur_zh = zh
            if zh not in ordered_unique:
                ordered_unique.append(zh)
    return per_pt, tuple(ordered_unique)


def _load_overland_waypoints_norm(
    route_ref: str,
    *,
    zone_hash: int | None,
    cur_pos: tuple[float, float] | None = None,
    reverse_hint: bool = False,
    from_node: str | None = None,
    to_node: str | None = None,
) -> tuple[tuple[float, float], ...]:
    """Load SSOT route waypoints as normalized `(pos_x, pos_y)` for a single `zone_hash`."""
    route_path = Path(route_ref)
    if not route_path.is_absolute():
        route_path = _ROUTES_DIR / route_ref
    if not route_path.is_file():
        return ()
    raw = json.loads(route_path.read_text(encoding='utf-8'))
    if not isinstance(raw, Mapping):
        return ()
    eff_zh = zone_hash if zone_hash is not None else raw.get('zone_hash')

    norm_pts: list[tuple[float, float]] = []
    oriented_from_world = False
    if isinstance(raw.get('waypoints_norm'), list) and raw['waypoints_norm']:
        for pt in raw['waypoints_norm']:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                norm_pts.append((float(pt[0]), float(pt[1])))
    elif isinstance(raw.get('points'), list) and raw['points']:
        for pt in raw['points']:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                norm_pts.append((float(pt[0]), float(pt[1])))
    else:
        world_pts = load_overland_waypoints_world(
            route_ref,
            from_node=from_node,
            to_node=to_node,
            reverse_hint=reverse_hint,
        )
        oriented_from_world = bool(reverse_hint or (from_node and to_node))
        if world_pts and eff_zh is not None and _overland_zone_bounds(int(eff_zh)) is not None:
            for pt in world_pts:
                nx, ny = _overland_world_to_norm(pt[0], pt[1], int(eff_zh))
                norm_pts.append((float(nx), float(ny)))

    if not norm_pts:
        return ()
    if reverse_hint and not oriented_from_world:
        norm_pts.reverse()
    elif not oriented_from_world and cur_pos is not None and len(norm_pts) >= 2:
        d_start = math.hypot(cur_pos[0] - norm_pts[0][0], cur_pos[1] - norm_pts[0][1])
        d_end = math.hypot(cur_pos[0] - norm_pts[-1][0], cur_pos[1] - norm_pts[-1][1])
        if d_end < d_start:
            norm_pts.reverse()
    return tuple(norm_pts)


def _compute_overland_timeout_s(
    world_pts: Sequence[Sequence[float]],
    *,
    run_speed_yd_s: float = 7.0,
    multiplier: float = 2.0,
    margin_s: float = 60.0,
) -> float:
    """Compute overland leg timeout as `multiplier` * actual route run duration (+ margin)."""
    return compute_route_timeout_s(
        world_pts,
        run_speed_yd_s=run_speed_yd_s,
        multiplier=multiplier,
        margin_s=margin_s,
    )


def build_live_transit_handlers(
    rt: Any,
    *,
    ctx: RunContext | None = None,
    action_bar: ActionBarConfig | None = None,
    combat_guard_fn: Callable[..., Any] | None = None,
    send_hearth_fn: Callable[[Any], Any] | None = None,
    on_hearth_result: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Callable]:
    """Bind `travel.router.execute_transit_plan` legs onto ONE live `ClientRuntime`."""
    bar = action_bar if action_bar is not None else load_live_action_bar_config()

    def _exec_hearth(leg: TransitLeg) -> dict[str, Any]:
        dest_node = TRANSIT_NODES.get(leg.to_node)
        dest_zh = dest_node.zone_hash if dest_node is not None else None
        start_snap = read_live_snapshot(rt) or {}
        start_zh = start_snap.get('zone_hash')
        start_xy = xy(start_snap) if ('pos_x' in start_snap and 'pos_y' in start_snap) else None
        heading_fn, bounds_fn = _escape_context_for_snapshot(start_snap)

        def _arrived(st: dict) -> bool:
            if not isinstance(st, Mapping) or st.get('dead'):
                return False
            if dest_zh is not None:
                if st.get('zone_hash') != dest_zh:
                    return False
                if start_zh == dest_zh and start_xy is not None:
                    return (
                        abs(float(st.get('pos_x', 0.0)) - start_xy[0]) > 0.04
                        or abs(float(st.get('pos_y', 0.0)) - start_xy[1]) > 0.04
                    )
                return True
            return start_zh is not None and st.get('zone_hash') != start_zh

        hearth_sender = send_hearth_fn if send_hearth_fn is not None else cast_hearthstone_zero_chat
        rec = cast_hearthstone_guarded(
            rt,
            arrived_fn=_arrived,
            action_bar=bar,
            escape_heading_fn=heading_fn,
            escape_bounds_fn=bounds_fn,
            send_hearth_fn=hearth_sender,
        )
        res = {
            'ok': bool(rec.get('ok')),
            'reason': str(rec.get('reason') or ('arrived' if rec.get('ok') else 'hearth_failed')),
            'dead': bool((rec.get('state') or {}).get('dead')),
            'raw': rec,
        }
        if on_hearth_result is not None:
            try:
                on_hearth_result(res)
            except Exception:
                pass
        return res

    def _exec_flight(leg: TransitLeg) -> dict[str, Any]:
        from .town import fly_to_taxi_node

        if leg.flight_leg is not None:
            from_key = leg.flight_leg.from_key
            dest_target: Any = leg.flight_leg.to_key
        else:
            from_node = TRANSIT_NODES.get(leg.from_node)
            to_node = TRANSIT_NODES.get(leg.to_node)
            from_key = (from_node.flight_master_key if from_node else None) or leg.from_node
            dest_target = (to_node.flight_master_key if to_node else None) or leg.to_node

        rec = fly_to_taxi_node(
            rt,
            dest_target,
            from_node=from_key,
            wait_for_arrival=True,
            walk_to_origin=True,
            allow_chat_probe=False,  # HR-004: strictly zero-chat Protocol v21
        )
        res_str = str(rec.get('result') or '')
        ok = res_str in ('arrival_confirmed', 'takeoff_confirmed', 'already_at_destination', 'ok')
        return {
            'ok': ok,
            'reason': res_str or ('ok' if ok else 'flight_failed'),
            'raw': rec,
        }

    def _exec_tram(leg: TransitLeg) -> dict[str, Any]:
        from .deeprun_tram import navigate_deeprun_tram

        direction = leg.direction or ('sw_to_if' if leg.to_node == 'ironforge' else 'if_to_sw')
        rec = navigate_deeprun_tram(rt, direction=direction)
        ok = bool(rec.get('ok'))
        return {
            'ok': ok,
            'reason': str(rec.get('result') or rec.get('reason') or ('ok' if ok else 'tram_failed')),
            'raw': rec,
        }

    def _exec_boat(leg: TransitLeg) -> dict[str, Any]:
        from .boat_transit import run_boat_transit

        if leg.direction:
            direction = leg.direction
        elif leg.to_node == 'auberdine':
            direction = 'stormwind_to_auberdine'
        elif leg.from_node == 'auberdine':
            direction = 'auberdine_to_stormwind'
        elif leg.to_node == 'theramore':
            direction = 'menethil_to_theramore'
        else:
            direction = 'theramore_to_menethil'
        rec = run_boat_transit(rt, direction=direction)
        ok = str(rec.get('result') or '') in ('completed', 'ok')
        return {
            'ok': ok,
            'reason': str(rec.get('result') or rec.get('reason') or ('ok' if ok else 'boat_failed')),
            'raw': rec,
        }

    def _exec_overland(leg: TransitLeg) -> dict[str, Any]:
        if (
            leg.route_ref == 'theramore_to_gadgetzan_via_dustwallow_v1.json'
            and leg.to_node == 'gadgetzan'
        ):
            from .kalimdor_transit import run_dustwallow_to_gadgetzan_transit

            rec = run_dustwallow_to_gadgetzan_transit(rt, start_mode='auto')
            ok = bool(rec.get('ok'))
            return {
                'ok': ok,
                'reason': str(rec.get('result') or rec.get('reason') or ('ok' if ok else 'kalimdor_transit_failed')),
                'raw': rec,
            }

        if not leg.route_ref:
            return {'ok': False, 'reason': f'missing_overland_route_ref:{leg.from_node}->{leg.to_node}'}

        snap = read_live_snapshot(rt) or {}
        if snap.get('dead'):
            return {'ok': False, 'reason': 'player_dead', 'dead': True}

        dest_node = TRANSIT_NODES.get(leg.to_node)
        src_node = TRANSIT_NODES.get(leg.from_node)
        zh = snap.get('zone_hash') or (src_node.zone_hash if src_node else None) or (dest_node.zone_hash if dest_node else None)
        cur_pos = xy(snap) if ('pos_x' in snap and 'pos_y' in snap) else None
        route_map_id = (
            int(leg.map_id)
            if leg.map_id is not None
            else (int(src_node.map_id) if src_node is not None else (int(dest_node.map_id) if dest_node is not None else None))
        )
        reverse_hint = (
            leg.route_ref == 'theramore_to_gadgetzan_via_dustwallow_v1.json'
            and leg.from_node == 'gadgetzan'
            and leg.to_node == 'dustwallow'
        )
        allow_water = bool(
            'river' in str(leg.route_ref).lower()
            or 'swim' in str(leg.notes or '').lower()
            or {leg.from_node, leg.to_node} == {'rebel_camp', 'nesingwary'}
        )

        world_pts = load_overland_waypoints_world(
            leg.route_ref,
            from_node=leg.from_node,
            to_node=leg.to_node,
            reverse_hint=reverse_hint,
        )
        timbermaw_policy = load_overland_timbermaw_policy(leg.route_ref)

        if not world_pts:
            # Pure normalized-only route fallback (no world_xyz data in JSON).
            waypoints = _load_overland_waypoints_norm(
                leg.route_ref,
                zone_hash=zh,
                cur_pos=cur_pos,
                reverse_hint=reverse_hint,
                from_node=leg.from_node,
                to_node=leg.to_node,
            )
            if not waypoints:
                return {'ok': False, 'reason': f'overland_route_empty:{leg.route_ref}'}
            heading_fn, bounds_fn = _escape_context_for_snapshot(snap)
            rec = walk_route_guarded(
                rt,
                waypoints,
                action_bar=bar,
                exit_heading_fn=heading_fn,
                in_bounds=bounds_fn,
                allow_water_transit=allow_water,
                xy_ratio=_overland_xy_ratio(zh),
            )
            res_str = str(rec.get('result') or '')
            ok = res_str in ('arrived', 'completed', 'ok')
            post = rec.get('final') if isinstance(rec, dict) else None
            dead = bool(post.get('dead')) if isinstance(post, Mapping) else False
            return {
                'ok': ok and not dead,
                'reason': 'player_dead' if dead else (res_str or ('ok' if ok else 'overland_failed')),
                'dead': dead,
                'raw': rec,
            }

        per_pt_zones, unique_zones = classify_world_route_zones(
            world_pts,
            map_id=route_map_id,
            initial_zone_hash=zh,
        )
        all_in_current_zone = (
            zh is not None
            and _overland_zone_bounds(zh) is not None
            and all(_point_inside_zone_bounds(pt[0], pt[1], int(zh), margin=0.02) for pt in world_pts)
        )
        is_multi_zone = (not all_in_current_zone) and (
            len(unique_zones) > 1
            or (src_node is not None and dest_node is not None and src_node.zone_hash != dest_node.zone_hash)
        )

        if not is_multi_zone:
            eff_zh = zh
            if eff_zh is None or _overland_zone_bounds(eff_zh) is None:
                eff_zh = unique_zones[0] if unique_zones else None
            if eff_zh is None or _overland_zone_bounds(eff_zh) is None:
                return {'ok': False, 'reason': f'overland_unknown_zone_bounds:{eff_zh}'}
            norm_pts = [_overland_world_to_norm(pt[0], pt[1], int(eff_zh)) for pt in world_pts]
            if not reverse_hint and not (leg.from_node and leg.to_node) and cur_pos is not None and len(norm_pts) >= 2:
                d_start = math.hypot(cur_pos[0] - norm_pts[0][0], cur_pos[1] - norm_pts[0][1])
                d_end = math.hypot(cur_pos[0] - norm_pts[-1][0], cur_pos[1] - norm_pts[-1][1])
                if d_end < d_start:
                    norm_pts.reverse()
            heading_fn, bounds_fn = _escape_context_for_snapshot(snap)
            rec = walk_route_guarded(
                rt,
                tuple(norm_pts),
                action_bar=bar,
                timeout=_compute_overland_timeout_s(world_pts),
                exit_heading_fn=heading_fn,
                in_bounds=bounds_fn,
                allow_water_transit=allow_water,
                xy_ratio=_overland_xy_ratio(eff_zh),
            )
            res_str = str(rec.get('result') or '')
            ok = res_str in ('arrived', 'completed', 'ok')
            post = rec.get('final') if isinstance(rec, dict) else None
            dead = bool(post.get('dead')) if isinstance(post, Mapping) else False
            return {
                'ok': ok and not dead,
                'reason': 'player_dead' if dead else (res_str or ('ok' if ok else 'overland_failed')),
                'dead': dead,
                'multi_zone': False,
                'raw': rec,
            }

        # Multi-zone world-XYZ chunked execution: re-projects remaining world waypoints
        # whenever `zone_hash` transitions mid-route without crashing or distorting headings.
        total_pts = len(world_pts)
        wp_idx = 0
        chunk_records: list[dict[str, Any]] = []
        max_chunks = max(12, len(unique_zones) * 6 + 4)

        def _cur_world_xy(st: Mapping[str, Any], cur_zh_val: int | None) -> tuple[float, float] | None:
            wxyz = st.get('world_xyz')
            if isinstance(wxyz, (list, tuple)) and len(wxyz) >= 2:
                return (float(wxyz[0]), float(wxyz[1]))
            if (
                cur_zh_val is not None
                and _overland_zone_bounds(cur_zh_val) is not None
                and 'pos_x' in st
                and 'pos_y' in st
            ):
                return _overland_norm_to_world(float(st['pos_x']), float(st['pos_y']), int(cur_zh_val))
            return None

        for _chunk_i in range(max_chunks):
            if wp_idx >= total_pts:
                out_ok = {
                    'ok': True,
                    'reason': 'arrived',
                    'dead': False,
                    'multi_zone': True,
                    'zones_traversed': [c['zone_hash'] for c in chunk_records],
                    'chunks': chunk_records,
                }
                if timbermaw_policy is not None:
                    out_ok['timbermaw_tunnel_policy'] = timbermaw_policy
                return out_ok

            cur_snap = read_live_snapshot(rt) or {}
            if cur_snap.get('dead'):
                return {
                    'ok': False,
                    'reason': 'player_dead',
                    'dead': True,
                    'multi_zone': True,
                    'chunks': chunk_records,
                }

            cur_zh = cur_snap.get('zone_hash')
            if cur_zh is None or _overland_zone_bounds(cur_zh) is None:
                cur_zh = per_pt_zones[wp_idx]
            if cur_zh is None or _overland_zone_bounds(cur_zh) is None:
                return {
                    'ok': False,
                    'reason': f'overland_unknown_zone_bounds:{cur_snap.get("zone_hash")}',
                    'dead': False,
                    'multi_zone': True,
                    'chunks': chunk_records,
                }
            cur_zh = int(cur_zh)

            # Monotonically advance `wp_idx` to nearest forward waypoint in world yards.
            cur_wxy = _cur_world_xy(cur_snap, cur_zh)
            if cur_wxy is not None and wp_idx < total_pts - 1:
                best_i = wp_idx
                best_d = math.hypot(world_pts[wp_idx][0] - cur_wxy[0], world_pts[wp_idx][1] - cur_wxy[1])
                for cand_i in range(wp_idx + 1, total_pts):
                    d = math.hypot(world_pts[cand_i][0] - cur_wxy[0], world_pts[cand_i][1] - cur_wxy[1])
                    if d < best_d:
                        best_d = d
                        best_i = cand_i
                wp_idx = best_i

            # Build contiguous chunk inside `cur_zh` plus up to 2 border-crossing handoff points.
            chunk_end = wp_idx
            while chunk_end < total_pts and _point_inside_zone_bounds(
                world_pts[chunk_end][0],
                world_pts[chunk_end][1],
                cur_zh,
                margin=0.02,
            ):
                chunk_end += 1
            if chunk_end == wp_idx:
                chunk_end = min(total_pts, wp_idx + 4)
            elif chunk_end < total_pts:
                chunk_end = min(total_pts, chunk_end + 2)

            chunk_world = world_pts[wp_idx:chunk_end]
            chunk_norm = tuple(
                _overland_world_to_norm(pt[0], pt[1], cur_zh)
                for pt in chunk_world
            )
            dest_zh = dest_node.zone_hash if dest_node is not None else None
            has_more_after_chunk = (chunk_end < total_pts) or (
                dest_zh is not None and int(dest_zh) != cur_zh
            )

            def _stop_on_zone_change(st: Mapping[str, Any], _expected_zh: int = cur_zh) -> bool:
                z = st.get('zone_hash')
                return z is not None and int(z) != _expected_zh

            heading_fn, bounds_fn = _escape_context_for_snapshot(cur_snap)
            rec = walk_route_guarded(
                rt,
                chunk_norm,
                action_bar=bar,
                timeout=_compute_overland_timeout_s(chunk_world),
                detour_strafe=(leg.route_ref not in ('menethil_to_chillwind_v1.json', 'menethil_to_chillwind_8820_ref_v1.json')),
                exit_heading_fn=heading_fn,
                in_bounds=bounds_fn,
                stop_if=(_stop_on_zone_change if has_more_after_chunk else None),
                allow_water_transit=allow_water,
                xy_ratio=_overland_xy_ratio(cur_zh),
            )
            res_str = str(rec.get('result') or '')
            post = rec.get('final') if isinstance(rec, dict) and isinstance(rec.get('final'), Mapping) else (read_live_snapshot(rt) or {})
            dead = bool(post.get('dead')) if isinstance(post, Mapping) else False
            post_zh = post.get('zone_hash') if isinstance(post, Mapping) else None
            chunk_records.append({
                'zone_hash': cur_zh,
                'wp_start': wp_idx,
                'wp_end': chunk_end,
                'result': res_str,
                'post_zone_hash': post_zh,
            })

            if dead:
                return {
                    'ok': False,
                    'reason': 'player_dead',
                    'dead': True,
                    'multi_zone': True,
                    'chunks': chunk_records,
                    'raw': rec,
                }

            if res_str == 'stop_condition' and post_zh is not None and int(post_zh) != cur_zh:
                # Zone hash transitioned mid-chunk! Re-anchor monotonically into the new zone.
                new_zh = int(post_zh)
                new_wxy = _cur_world_xy(post, new_zh)
                next_idx = wp_idx
                if new_wxy is not None:
                    best_i = wp_idx
                    best_d = math.hypot(world_pts[wp_idx][0] - new_wxy[0], world_pts[wp_idx][1] - new_wxy[1])
                    for cand_i in range(wp_idx + 1, total_pts):
                        d = math.hypot(world_pts[cand_i][0] - new_wxy[0], world_pts[cand_i][1] - new_wxy[1])
                        if d < best_d:
                            best_d = d
                            best_i = cand_i
                    next_idx = best_i
                if next_idx <= wp_idx:
                    for cand_i in range(wp_idx + 1, total_pts):
                        if per_pt_zones[cand_i] == new_zh:
                            next_idx = cand_i
                            break
                    else:
                        next_idx = min(total_pts, chunk_end)
                wp_idx = next_idx
                continue

            if res_str in ('arrived', 'completed', 'ok'):
                wp_idx = chunk_end
                if wp_idx >= total_pts:
                    out_done = {
                        'ok': True,
                        'reason': 'arrived',
                        'dead': False,
                        'multi_zone': True,
                        'zones_traversed': [c['zone_hash'] for c in chunk_records],
                        'chunks': chunk_records,
                        'raw': rec,
                    }
                    if timbermaw_policy is not None:
                        out_done['timbermaw_tunnel_policy'] = timbermaw_policy
                    return out_done
                continue

            return {
                'ok': False,
                'reason': res_str or 'overland_failed',
                'dead': False,
                'multi_zone': True,
                'chunks': chunk_records,
                'raw': rec,
            }

        return {
            'ok': False,
            'reason': 'overland_multi_zone_chunk_limit',
            'dead': False,
            'multi_zone': True,
            'chunks': chunk_records,
        }

    handlers: dict[str, Callable] = {
        'hearth': _exec_hearth,
        'flight': _exec_flight,
        'tram': _exec_tram,
        'boat': _exec_boat,
        'overland': _exec_overland,
    }
    if combat_guard_fn is not None:
        handlers['combat_guard'] = combat_guard_fn
    return handlers


def build_live_town_handlers(
    rt: Any,
    *,
    default_hub_key: str = 'goldshire',
    include_riding: bool = True,
    ctx: RunContext | None = None,
    remaining_work_budget_fn: Callable[[], float] | None = None,
    gate_state: dict[str, Any] | None = None,
    town_handlers_factory: Callable[..., dict[str, Callable]] = build_town_handlers,
    ledger_emit: Callable[[dict[str, Any]], None] | None = None,
    **town_kwargs: Any,
) -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    """Wrap `town_executors.build_town_handlers(rt, ...)` with hub dispatch, riding toggle & handoff budget guard."""
    riding_skill = int(getattr(ctx, 'riding_skill_level', 0) or 0) if ctx is not None else 0
    cache: dict[str, dict[str, Callable]] = {}

    def _handlers_for_hub(hub_key: str) -> dict[str, Callable]:
        norm = str(hub_key or default_hub_key).strip().lower() or default_hub_key
        if norm not in cache:
            eff_town_kwargs = dict(town_kwargs)
            eff_town_kwargs.setdefault('walk_to_vendor', True)
            built = dict(
                town_handlers_factory(
                    rt,
                    hub_key=norm,
                    riding_skill_level=riding_skill,
                    **eff_town_kwargs,
                )
            )
            if not include_riding:
                built.pop('optional_riding', None)
            cache[norm] = built
        return cache[norm]

    base = _handlers_for_hub(default_hub_key)

    def _make_step_wrapper(step_name: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def _run_step(step: dict[str, Any]) -> dict[str, Any]:
            if remaining_work_budget_fn is not None and remaining_work_budget_fn() <= 0.0:
                if gate_state is not None:
                    gate_state['kind'] = 'handoff_margin_reached'
                    gate_state['blocked_step'] = step_name
                return {
                    'ok': False,
                    'reason': 'missing_handler:handoff_margin_reached',
                    'result': 'handoff_margin_reached',
                }
            step_hub = str(step.get('hub_key') or default_hub_key)
            hub_map = _handlers_for_hub(step_hub)
            fn = hub_map.get(step_name)
            if fn is None:
                return {'ok': False, 'reason': f'missing_handler:{step_name}'}
            res = fn(step)
            if ledger_emit is not None:
                ledger_emit({
                    'event': 'town_step',
                    'step': step_name,
                    'hub_key': step_hub,
                    'ok': bool(res.get('ok')) if isinstance(res, Mapping) else bool(res),
                    'result': (res.get('result') if isinstance(res, Mapping) else None),
                })
            return res

        return _run_step

    return {step_name: _make_step_wrapper(step_name) for step_name in base}


def _extract_grind_metrics(
    report: Mapping[str, Any],
    *,
    before_snap: Mapping[str, Any] | None,
    after_snap: Mapping[str, Any] | None,
    deaths_before: int,
    deaths_after: int,
) -> tuple[int, int, int]:
    """Extract `(kills, xp_gained, deaths)` cleanly from a `run_field_session` report."""
    patrol_entries = report.get('patrol')
    kills = report.get('kills')
    if kills is None:
        kills_sum = 0
        if isinstance(patrol_entries, (list, tuple)):
            for pat in patrol_entries:
                if not isinstance(pat, Mapping):
                    continue
                if pat.get('kills') is not None:
                    kills_sum += int(pat['kills'])
                elif isinstance(pat.get('gains'), (list, tuple)):
                    kills_sum += len(pat['gains'])
        kills = kills_sum

    xp_gained = report.get('xp_gained')
    if xp_gained is None:
        xp_gained = report.get('xp_gain')
    if xp_gained is None:
        xp_sum = 0
        if isinstance(patrol_entries, (list, tuple)):
            for pat in patrol_entries:
                if not isinstance(pat, Mapping):
                    continue
                for g in (pat.get('gains') or ()):
                    if isinstance(g, Mapping):
                        xp_sum += int(g.get('xp_gain', g.get('xp', 0)) or 0)
        if xp_sum > 0:
            xp_gained = xp_sum
        else:
            xp_gained = compute_xp_gain(before_snap, after_snap)

    deaths = report.get('deaths')
    if deaths is None:
        delta_d = max(0, int(deaths_after) - int(deaths_before))
        dur = report.get('durability_guard')
        if delta_d == 0 and isinstance(dur, Mapping) and int(dur.get('recent_deaths', 0) or 0) > 0:
            delta_d = int(dur['recent_deaths'])
        if delta_d == 0 and report.get('recovery') is not None:
            delta_d = 1
        deaths = delta_d

    return max(0, int(kills or 0)), max(0, int(xp_gained or 0)), max(0, int(deaths or 0))


def build_live_grind_fn(
    rt: Any,
    *,
    target_level: int = 60,
    slice_budget_s: float = DEFAULT_SLICE_BUDGET_S,
    remaining_work_budget_fn: Callable[[], float] | None = None,
    allow_unverified: bool = False,
    gate_state: dict[str, Any] | None = None,
    field_session_fn: Callable[..., dict[str, Any]] = run_field_session,
    load_profile_fn: Callable[[str], dict[str, Any]] = load_field_profile,
    ledger_emit: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[[CampaignDecision, RunContext], dict[str, Any]]:
    """Build the single-runtime `grind_fn(decision, ctx)` adapter over `field_session.run_field_session`."""

    def _grind(dec: CampaignDecision, ctx: RunContext) -> dict[str, Any]:
        # Guard: unverified stage gating (e.g. Lv1-3 `verified_offline`) unless --allow-unverified.
        if (
            not allow_unverified
            and dec.stage_status is not None
            and str(dec.stage_status).strip() not in ('', 'verified')
        ):
            if gate_state is not None:
                gate_state['kind'] = 'unverified_stage_gated'
                gate_state['decision'] = dec
                gate_state['stage_id'] = dec.stage_id
                gate_state['stage_status'] = dec.stage_status
            return {
                'ok': False,
                'terminal_state': TerminalState.BLOCKED.value,
                'result': f'unverified_stage_gated:{dec.stage_id}:{dec.stage_status}',
                'reason': 'missing_handler:unverified_stage_gated',
                'kills': 0,
                'xp_gained': 0,
                'deaths': 0,
                'receipt': ActionReceipt.build(
                    'grind',
                    [
                        SubcheckReceipt(
                            name='stage_verified_gate',
                            ok=False,
                            required=True,
                            reason=f'unverified_stage:{dec.stage_id}:{dec.stage_status}',
                        )
                    ],
                    terminal_state=TerminalState.BLOCKED,
                    reason=f'unverified_stage_gated:{dec.stage_id}',
                ).to_dict(),
            }

        # Guard: handoff margin enforcement before starting any new field leg.
        leg_budget = float(slice_budget_s)
        if remaining_work_budget_fn is not None:
            rem = float(remaining_work_budget_fn())
            if rem <= 0.0:
                if gate_state is not None:
                    gate_state['kind'] = 'handoff_margin_reached'
                    gate_state['decision'] = dec
                return {
                    'ok': False,
                    'terminal_state': TerminalState.SAFE_OWNED.value,
                    'result': 'handoff_margin_reached',
                    'reason': 'missing_handler:handoff_margin_reached',
                    'kills': 0,
                    'xp_gained': 0,
                    'deaths': 0,
                    'receipt': ActionReceipt.build(
                        'grind',
                        [
                            SubcheckReceipt(
                                name='handoff_margin_gate',
                                ok=True,
                                required=True,
                                reason='handoff_margin_reached',
                            )
                        ],
                        terminal_state=TerminalState.SAFE_OWNED,
                        reason='handoff_margin_reached',
                    ).to_dict(),
                }
            leg_budget = min(leg_budget, rem)

        if not dec.field_profile:
            return {
                'ok': False,
                'terminal_state': TerminalState.BLOCKED.value,
                'result': 'invalid_profile',
                'reason': 'invalid_profile',
                'kills': 0,
                'xp_gained': 0,
                'deaths': 0,
                'receipt': ActionReceipt.build(
                    'grind',
                    [SubcheckReceipt(name='resolve_profile', ok=False, required=True, reason='missing_field_profile')],
                    terminal_state=TerminalState.BLOCKED,
                    reason='invalid_profile',
                ).to_dict(),
            }

        try:
            profile = load_profile_fn(dec.field_profile)
        except (OSError, ValueError, KeyError) as exc:
            return {
                'ok': False,
                'terminal_state': TerminalState.BLOCKED.value,
                'result': 'invalid_profile',
                'reason': 'invalid_profile',
                'error': str(exc),
                'kills': 0,
                'xp_gained': 0,
                'deaths': 0,
                'receipt': ActionReceipt.build(
                    'grind',
                    [SubcheckReceipt(name='load_profile', ok=False, required=True, reason=str(exc))],
                    terminal_state=TerminalState.BLOCKED,
                    reason='invalid_profile',
                ).to_dict(),
            }

        before_snap = read_live_snapshot(rt)
        deaths_before = int(getattr(rt, 'deaths', 0) or 0)
        bmh = getattr(ctx, 'baseline_max_health', None)

        stage_stop_level = int(target_level)
        cur_lv = before_snap.get('level') if isinstance(before_snap, Mapping) else None
        if cur_lv is not None:
            try:
                cur_stage = resolve_stage_for_level(int(cur_lv))
                if cur_stage is not None:
                    stage_stop_level = min(stage_stop_level, int(cur_stage.level_max) + 1)
            except Exception:
                pass

        fs_report = field_session_fn(
            rt,
            profile,
            budget_s=leg_budget,
            stop_at_level=stage_stop_level,
            after='none',  # Keep single ClientRuntime in-world for multi-step campaign loop
            expected_max_health=(int(bmh) if bmh is not None else None),
        )
        after_snap = read_live_snapshot(rt)
        deaths_after = int(getattr(rt, 'deaths', 0) or 0)

        kills, xp_gained, deaths = _extract_grind_metrics(
            fs_report if isinstance(fs_report, Mapping) else {},
            before_snap=before_snap,
            after_snap=after_snap,
            deaths_before=deaths_before,
            deaths_after=deaths_after,
        )

        task_result = str(
            (fs_report.get('task_result') or fs_report.get('result') or 'unknown')
            if isinstance(fs_report, Mapping)
            else 'task_error'
        )
        raw_ts = fs_report.get('terminal_state') if isinstance(fs_report, Mapping) else None
        if isinstance(raw_ts, TerminalState):
            tstate = raw_ts
        elif isinstance(raw_ts, str) and raw_ts:
            try:
                tstate = TerminalState(raw_ts)
            except ValueError:
                tstate = classify_field_terminal_state(fs_report, after='none')
        else:
            tstate = classify_field_terminal_state(
                fs_report if isinstance(fs_report, Mapping) else None,
                after='none',
            )

        is_recovery = (
            tstate == TerminalState.RECOVERY_REQUIRED
            or task_result in _RECOVERY_GRIND_RESULTS
            or bool(after_snap and after_snap.get('dead'))
        )
        if is_recovery:
            tstate = TerminalState.RECOVERY_REQUIRED
            ok = False
        elif tstate == TerminalState.BLOCKED:
            ok = False
        else:
            ok = task_result in _CLEAN_GRIND_RESULTS or tstate in (
                TerminalState.TASK_COMPLETED,
                TerminalState.SAFE_OWNED,
                TerminalState.HANDOFF_CONFIRMED,
            )

        receipt = ActionReceipt.build(
            'grind',
            [
                SubcheckReceipt(
                    name=f'field_session:{dec.field_profile}',
                    ok=ok,
                    required=True,
                    reason=task_result,
                    detail={'kills': kills, 'xp_gained': xp_gained, 'deaths': deaths},
                )
            ],
            terminal_state=tstate,
            reason=task_result,
            details={'profile': dec.field_profile, 'budget_s': round(leg_budget, 2)},
        )

        out = {
            'ok': ok,
            'terminal_state': tstate.value,
            'result': task_result,
            'reason': task_result,
            'profile': dec.field_profile,
            'kills': kills,
            'xp_gained': xp_gained,
            'deaths': deaths,
            'receipt': receipt.to_dict(),
            'field_report': fs_report,
        }
        if ledger_emit is not None:
            ledger_emit({
                'event': 'grind_complete',
                'profile': dec.field_profile,
                'stage_id': dec.stage_id,
                'ok': ok,
                'result': task_result,
                'terminal_state': tstate.value,
                'kills': kills,
                'xp_gained': xp_gained,
                'deaths': deaths,
            })
        return out

    return _grind


def _is_cross_zone_hub_return(snap: Mapping[str, Any] | None, target_hub_key: str | None) -> bool:
    if not isinstance(snap, Mapping) or snap.get('zone_hash') is None or not target_hub_key:
        return False
    cur_zh = int(snap['zone_hash'])
    try:
        hub = get_town_hub(target_hub_key)
    except KeyError:
        return False
    return int(hub.zone_hash) != cur_zh


def _is_cross_zone_decision(snap: Mapping[str, Any] | None, dec: CampaignDecision) -> bool:
    if dec.action == 'travel_to_zone':
        if isinstance(snap, Mapping) and snap.get('zone_hash') is not None and dec.target_zone is not None:
            return int(snap['zone_hash']) != int(dec.target_zone.zone_hash)
        return True
    if dec.action == 'town_service' and dec.return_to_hub_required:
        return _is_cross_zone_hub_return(snap, dec.target_hub_key)
    return False


def _resolve_sibling_flight_unlocks_path(
    store: CharacterProgressStore | None,
    progress_file: Path | str | None,
) -> Path | None:
    """Resolve the sibling `flight_unlocks.json` alongside a configured progress store."""
    store_path = getattr(store, 'path', None) if store is not None else None
    base = store_path if store_path is not None else progress_file
    if base is None:
        return None
    return Path(base).parent / 'flight_unlocks.json'


def _load_synced_unlocked_flights(
    store: CharacterProgressStore | None,
    guid: str | None,
    *,
    progress_file: Path | str | None = None,
    bind_save_path: bool = False,
) -> FlightUnlockTracker | None:
    """Merge unlocked flight nodes from `CharacterProgressStore` and sibling `flight_unlocks.json`.

    Returns `None` when neither source tracks any unlocks for `guid` so untracked
    tests and characters keep existing behavior.
    """
    merged: set[str] = set()
    if store is not None and guid is not None:
        bucket = store.get(guid, create=False)
        if bucket:
            ms = bucket.get('milestones') or {}
            for fk in (ms.get('unlocked_flights') or ()):
                key = str(fk or '').strip().lower()
                if key:
                    merged.add(key)
    fu_path = _resolve_sibling_flight_unlocks_path(store, progress_file)
    if fu_path is not None and fu_path.is_file() and guid is not None:
        try:
            fu_tracker = FlightUnlockTracker.load(fu_path, player_guid=guid)
            for fk in fu_tracker:
                key = str(fk or '').strip().lower()
                if key:
                    merged.add(key)
        except Exception:
            pass
    if not merged:
        return None
    return FlightUnlockTracker(
        sorted(merged),
        path=(fu_path if (bind_save_path and fu_path is not None) else None),
        player_guid=guid,
    )


def _run_dry_run(
    cfg: LiveCampaignConfig,
    *,
    runtime: Any = None,
    snapshot_fn: Callable[[], dict[str, Any] | None] | None = None,
    progress_store: CharacterProgressStore | None = None,
) -> dict[str, Any]:
    """Execute read-only `--dry-run` planning with zero game input and zero disk mutations."""
    offline = cfg.offline_level is not None or cfg.offline_zone_hash is not None
    if offline:
        snap = build_offline_snapshot(
            offline_level=cfg.offline_level,
            offline_zone_hash=cfg.offline_zone_hash,
            player_guid=cfg.player_guid,
        )
    elif snapshot_fn is not None:
        snap = _normalize_snapshot(snapshot_fn())
    elif runtime is not None:
        snap = read_live_snapshot(runtime)
    else:
        snap = read_readonly_desktop_snapshot()

    if not snap:
        return {
            'ok': False,
            'dry_run': True,
            'offline': offline,
            'reason': 'telemetry_unavailable',
            'terminal_state': TerminalState.BLOCKED.value,
            'snapshot': None,
            'stage': None,
            'decision': None,
        }

    # Read-only hydration from persisted progress store + sibling flight_unlocks.json (never writes on dry-run).
    last_trained = None
    last_mail = None
    hearth_hub = None
    guid = normalize_player_guid(snap.get('player_guid') or cfg.player_guid)
    store = progress_store
    if store is None and cfg.progress_file is not None and Path(cfg.progress_file).is_file():
        try:
            store = CharacterProgressStore.load(cfg.progress_file)
        except Exception:
            store = None
    if store is not None and guid is not None:
        bucket = store.get(guid, create=False)
        if bucket:
            ms = bucket.get('milestones') or {}
            last_trained = ms.get('last_trained_level')
            last_mail = ms.get('last_mail_level')
            hearth_hub = ms.get('hearthstone_hub_key')
    unlocked_flights = _load_synced_unlocked_flights(
        store,
        guid,
        progress_file=cfg.progress_file,
        bind_save_path=False,
    )
    eff_hearth_ready = (
        bool(snap['hearth_ready'])
        if 'hearth_ready' in snap
        else (True if hearth_hub else None)
    )

    camp_cfg = CampaignConfig(
        target_level=int(cfg.target_level),
        align_zone_transition_to_even_level=bool(cfg.align_zone_transition_to_even_level),
        prefer_duskwood_20_30=bool(cfg.prefer_duskwood_20_30),
    )
    dec = plan_next_campaign_action(
        snap,
        camp_cfg,
        last_trained_level=last_trained,
        last_mail_level=last_mail,
        unlocked_flights=unlocked_flights,
        hearth_hub_key=hearth_hub,
        hearth_ready=eff_hearth_ready,
    )

    level = int(snap.get('level', 0) or 0)
    stage = resolve_stage_for_level(level)
    stage_dict = None
    if stage is not None:
        try:
            zspec = get_zone_spec(stage.zone_key)
            stage_zone_hash = zspec.zone_hash
        except KeyError:
            stage_zone_hash = None
        stage_dict = {
            'stage_id': stage.stage_id,
            'level_min': stage.level_min,
            'level_max': stage.level_max,
            'zone_key': stage.zone_key,
            'zone_hash': stage_zone_hash,
            'field_profile': stage.field_profile,
            'status': stage.status,
            'notes': stage.notes,
        }

    zone_gated = (not cfg.allow_zone_transition) and _is_cross_zone_decision(snap, dec)
    unverified_gated = (
        not cfg.allow_unverified
        and dec.action == 'grind'
        and dec.stage_status is not None
        and str(dec.stage_status).strip() not in ('', 'verified')
    )
    eff_work_budget = max(0.0, float(cfg.budget_s) - float(cfg.handoff_margin_s))

    return {
        'ok': True,
        'dry_run': True,
        'offline': offline,
        'reason': 'dry_run_planned',
        'terminal_state': TerminalState.SAFE_OWNED.value,
        'snapshot': _serialize_value(snap),
        'stage': stage_dict,
        'decision': _serialize_value(dec),
        'town_plan': _serialize_value(dec.town_plan),
        'transit_plan': _serialize_value(dec.transit_plan),
        'flight_plan': _serialize_value(dec.flight_plan),
        'guards': {
            'allow_zone_transition': bool(cfg.allow_zone_transition),
            'zone_transition_gated': bool(zone_gated),
            'allow_unverified': bool(cfg.allow_unverified),
            'unverified_stage_gated': bool(unverified_gated),
            'enable_riding': bool(cfg.enable_riding),
            'budget_s': float(cfg.budget_s),
            'handoff_margin_s': float(cfg.handoff_margin_s),
            'effective_work_budget_s': eff_work_budget,
            'max_steps': int(cfg.max_steps),
            'max_consecutive_failures': int(cfg.max_consecutive_failures),
        },
        'progress_file': str(cfg.progress_file) if cfg.progress_file is not None else None,
        'player_guid': guid,
    }


def _aggregate_history_totals(history: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> tuple[int, int, int]:
    total_kills = 0
    total_xp = 0
    total_deaths = 0
    for entry in history:
        if not isinstance(entry, Mapping):
            continue
        if entry.get('action') != 'grind':
            continue
        res = entry.get('result')
        if isinstance(res, Mapping):
            total_kills += int(res.get('kills', 0) or 0)
            total_xp += int(res.get('xp_gained', res.get('xp_gain', 0)) or 0)
            total_deaths += int(res.get('deaths', 0) or 0)
    return total_kills, total_xp, total_deaths


def _execute_live_with_runtime(
    rt: Any,
    cfg: LiveCampaignConfig,
    *,
    progress_store: CharacterProgressStore | None = None,
    ctx: RunContext | None = None,
    clock: Callable[[], float] | None = None,
    snapshot_fn: Callable[[], dict[str, Any] | None] | None = None,
    enter_world_fn: Callable[[], Any] | None = None,
    corpse_recover_fn: Callable[[], Any] | None = None,
    guard_fn: Callable[..., Any] | None = None,
    popup_fn: Callable[[], Any] | None = None,
    town_handlers: dict[str, Callable] | None = None,
    town_handlers_factory: Callable[..., dict[str, Callable]] = build_town_handlers,
    grind_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    field_session_fn: Callable[..., dict[str, Any]] = run_field_session,
    load_profile_fn: Callable[[str], dict[str, Any]] = load_field_profile,
    transit_handlers: dict[str, Callable] | None = None,
    transit_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    return_to_hub_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    safe_finish_fn: Callable[..., dict[str, Any]] | None = None,
    ledger_hook: Callable[[dict[str, Any]], Any] | None = None,
    send_hearth_fn: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Run the live campaign state machine bound to ONE already-open `ClientRuntime`."""
    eff_clock = clock if clock is not None else getattr(rt, 'clock', time.monotonic)
    started_at = float(eff_clock())
    total_budget_s = max(0.0, float(cfg.budget_s))
    handoff_margin_s = max(0.0, float(cfg.handoff_margin_s))
    effective_work_budget_s = max(0.0, total_budget_s - handoff_margin_s)

    def _remaining_total_budget() -> float:
        return max(0.0, total_budget_s - (float(eff_clock()) - started_at))

    def _remaining_work_budget() -> float:
        return max(0.0, effective_work_budget_s - (float(eff_clock()) - started_at))

    ledger_errors: list[str] = []

    def _emit_ledger(payload: dict[str, Any]) -> None:
        if ledger_hook is None:
            return
        try:
            ledger_hook(dict(payload))
        except Exception as exc:
            ledger_errors.append(repr(exc))

    # Load or initialize per-GUID CharacterProgressStore.
    if progress_store is not None:
        store = progress_store
    elif cfg.progress_file is not None:
        store = CharacterProgressStore.load(cfg.progress_file)
    else:
        store = CharacterProgressStore(path=None)

    run_ctx = ctx if ctx is not None else RunContext()
    action_bar = load_live_action_bar_config()
    hearth_cooldown_state: dict[str, float | None] = {'cooldown_until': None}

    def _read_snap() -> dict[str, Any] | None:
        raw_snap = (
            _normalize_snapshot(snapshot_fn())
            if snapshot_fn is not None
            else read_live_snapshot(rt)
        )
        if isinstance(raw_snap, dict) and 'hearth_ready' not in raw_snap:
            known_hs_hub = getattr(run_ctx, 'hearthstone_hub_key', None)
            if not known_hs_hub and store is not None:
                snap_guid = normalize_player_guid(
                    cfg.player_guid
                    or raw_snap.get('player_guid')
                    or getattr(run_ctx, 'player_guid', None)
                )
                if snap_guid is not None:
                    b = store.get(snap_guid, create=False)
                    if b:
                        known_hs_hub = (b.get('milestones') or {}).get('hearthstone_hub_key')
            if known_hs_hub:
                cd_until = hearth_cooldown_state.get('cooldown_until')
                raw_snap['hearth_ready'] = (
                    cd_until is None or float(eff_clock()) >= float(cd_until)
                )
        if (
            isinstance(raw_snap, dict)
            and not raw_snap.get('at_hub_key')
            and not raw_snap.get('in_field')
            and raw_snap.get('zone_hash') is not None
            and raw_snap.get('pos_x') is not None
            and raw_snap.get('pos_y') is not None
        ):
            try:
                zh_i = int(raw_snap['zone_hash'])
                local_hub = find_town_hub_for_zone(zh_i)
                if local_hub is not None and _overland_zone_bounds(zh_i) is not None:
                    cur_wx, cur_wy = _overland_norm_to_world(
                        float(raw_snap['pos_x']),
                        float(raw_snap['pos_y']),
                        zh_i,
                    )
                    if local_hub.key == 'theramore' and cur_wx >= -3920.0 and -4760.0 <= cur_wy <= -4280.0:
                        raw_snap['at_hub_key'] = 'theramore'
                    else:
                        hub_anchor = _node_anchor_world_xy(local_hub.key)
                        if hub_anchor is not None and math.hypot(cur_wx - hub_anchor[0], cur_wy - hub_anchor[1]) <= 65.0:
                            raw_snap['at_hub_key'] = local_hub.key
            except Exception:
                pass
        return raw_snap

    initial_snap = _read_snap()
    gate_state: dict[str, Any] = {}

    entry_handlers = build_live_entry_handlers(
        rt,
        enter_first=bool(cfg.enter_first),
        ctx=run_ctx,
        action_bar=action_bar,
        enter_world_fn=enter_world_fn,
        corpse_recover_fn=corpse_recover_fn,
        guard_fn=guard_fn,
        popup_fn=popup_fn,
        logout_reference=cfg.logout_reference,
    )

    if initial_snap is None and bool(cfg.enter_first):
        enter_fn_init = entry_handlers.get('enter_fn')
        if callable(enter_fn_init):
            try:
                enter_fn_init()
            except Exception:
                pass
            initial_snap = _read_snap()

    active_guid = normalize_player_guid(
        cfg.player_guid
        or (initial_snap.get('player_guid') if isinstance(initial_snap, Mapping) else None)
        or getattr(run_ctx, 'player_guid', None)
    )
    synced_unlocked_flights = _load_synced_unlocked_flights(
        store,
        active_guid,
        progress_file=cfg.progress_file,
        bind_save_path=bool(store is not None and store.path is not None),
    )

    def _on_hearth_result(res: dict[str, Any]) -> None:
        if not isinstance(res, Mapping):
            return
        reason_s = str(res.get('reason') or '')
        if res.get('ok') or (
            not res.get('dead')
            and reason_s not in (
                'stopped',
                'player_dead',
                'player_dead_before_cast',
                'player_dead_in_ambush',
            )
        ):
            hearth_cooldown_state['cooldown_until'] = float(eff_clock()) + 1800.0

    default_hub_key = 'goldshire'
    if isinstance(initial_snap, Mapping) and initial_snap.get('zone_hash') is not None:
        hub = find_town_hub_for_zone(initial_snap['zone_hash'])
        if hub is not None:
            default_hub_key = hub.key

    eff_town_handlers = (
        town_handlers
        if town_handlers is not None
        else build_live_town_handlers(
            rt,
            default_hub_key=default_hub_key,
            include_riding=bool(cfg.enable_riding),
            ctx=run_ctx,
            remaining_work_budget_fn=_remaining_work_budget,
            gate_state=gate_state,
            town_handlers_factory=town_handlers_factory,
            ledger_emit=_emit_ledger,
        )
    )

    eff_transit_handlers = (
        transit_handlers
        if transit_handlers is not None
        else build_live_transit_handlers(
            rt,
            ctx=run_ctx,
            action_bar=action_bar,
            combat_guard_fn=entry_handlers.get('combat_guard_fn'),
            send_hearth_fn=send_hearth_fn,
            on_hearth_result=_on_hearth_result,
        )
    )

    eff_grind_fn = (
        grind_fn
        if grind_fn is not None
        else build_live_grind_fn(
            rt,
            target_level=int(cfg.target_level),
            slice_budget_s=float(cfg.slice_budget_s),
            remaining_work_budget_fn=_remaining_work_budget,
            allow_unverified=bool(cfg.allow_unverified),
            gate_state=gate_state,
            field_session_fn=field_session_fn,
            load_profile_fn=load_profile_fn,
            ledger_emit=_emit_ledger,
        )
    )

    def _wrapped_travel_fn(dec: CampaignDecision, context: RunContext) -> Any:
        snap = _read_snap()
        if not cfg.allow_zone_transition and _is_cross_zone_decision(snap, dec):
            gate_state['kind'] = 'zone_transition_gated'
            gate_state['decision'] = dec
            gate_state['from_zone_hash'] = snap.get('zone_hash') if isinstance(snap, Mapping) else None
            gate_state['to_zone_hash'] = dec.target_zone.zone_hash if dec.target_zone is not None else None
            return {'ok': False, 'reason': 'missing_handler:zone_transition_gated'}

        if _remaining_work_budget() <= 0.0:
            gate_state['kind'] = 'handoff_margin_reached'
            gate_state['decision'] = dec
            return {'ok': False, 'reason': 'missing_handler:handoff_margin_reached'}

        if transit_fn is not None:
            res = transit_fn(dec, context)
        elif dec.transit_plan is not None:
            res = execute_transit_plan(
                dec.transit_plan,
                eff_transit_handlers,
                read_state_fn=_read_snap,
                combat_guard_fn=entry_handlers.get('combat_guard_fn'),
            )
        else:
            return {'ok': False, 'reason': 'missing_transit_plan'}

        _emit_ledger({
            'event': 'transit_complete',
            'action': dec.action,
            'target_hub_key': dec.target_hub_key,
            'ok': bool(res.ok) if isinstance(res, ActionReceipt) else bool(isinstance(res, Mapping) and res.get('ok')),
        })
        return res

    def _wrapped_return_to_hub_fn(dec: CampaignDecision, context: RunContext) -> Any:
        snap = _read_snap()
        if not cfg.allow_zone_transition and _is_cross_zone_hub_return(snap, dec.target_hub_key):
            gate_state['kind'] = 'zone_transition_gated'
            gate_state['decision'] = dec
            gate_state['from_zone_hash'] = snap.get('zone_hash') if isinstance(snap, Mapping) else None
            try:
                gate_state['to_zone_hash'] = get_town_hub(dec.target_hub_key).zone_hash if dec.target_hub_key else None
            except KeyError:
                gate_state['to_zone_hash'] = None
            return {'ok': False, 'reason': 'missing_handler:zone_transition_gated'}

        if _remaining_work_budget() <= 0.0:
            gate_state['kind'] = 'handoff_margin_reached'
            gate_state['decision'] = dec
            return {'ok': False, 'reason': 'missing_handler:handoff_margin_reached'}

        if return_to_hub_fn is not None:
            res = return_to_hub_fn(dec, context)
        elif dec.transit_plan is not None:
            res = execute_transit_plan(
                dec.transit_plan,
                eff_transit_handlers,
                read_state_fn=_read_snap,
                combat_guard_fn=entry_handlers.get('combat_guard_fn'),
            )
        else:
            return {'ok': True, 'reason': 'already_at_hub'}

        _emit_ledger({
            'event': 'return_to_hub_complete',
            'target_hub_key': dec.target_hub_key,
            'ok': bool(res.ok) if isinstance(res, ActionReceipt) else bool(isinstance(res, Mapping) and res.get('ok')),
        })
        return res

    camp_cfg = CampaignConfig(
        target_level=int(cfg.target_level),
        align_zone_transition_to_even_level=bool(cfg.align_zone_transition_to_even_level),
        prefer_duskwood_20_30=bool(cfg.prefer_duskwood_20_30),
    )

    _emit_ledger({
        'event': 'campaign_start',
        'player_guid': active_guid,
        'target_level': int(cfg.target_level),
        'budget_s': total_budget_s,
        'handoff_margin_s': handoff_margin_s,
        'allow_zone_transition': bool(cfg.allow_zone_transition),
    })

    def _safe_read_snap() -> dict[str, Any]:
        try:
            snap_val = _read_snap()
            if isinstance(snap_val, Mapping) and snap_val:
                return dict(snap_val)
        except Exception:
            pass
        latest_val = getattr(rt, 'latest', None)
        return dict(latest_val) if isinstance(latest_val, Mapping) else {}

    loop_res: dict[str, Any] | None = None
    loop_exc: BaseException | None = None
    safety_res: dict[str, Any] | None = None
    try:
        # Pass `travel_fn` & `return_to_hub_fn` (leaving `transit_handlers=None`) so EVERY
        # cross-zone transit & hub return flows through our canary & handoff-margin guards.
        loop_res = run_campaign_loop(
            _read_snap,
            cfg=camp_cfg,
            ctx=run_ctx,
            entry_handlers=entry_handlers,
            town_handlers=eff_town_handlers,
            grind_fn=eff_grind_fn,
            travel_fn=_wrapped_travel_fn,
            return_to_hub_fn=_wrapped_return_to_hub_fn,
            transit_handlers=None,
            flight_handlers=None,
            unlocked_flights=synced_unlocked_flights,
            progress_store=store,
            player_guid=active_guid,
            max_consecutive_failures=int(cfg.max_consecutive_failures),
            max_steps=int(cfg.max_steps),
            budget_s=effective_work_budget_s,
            clock=eff_clock,
        )
    except Exception as exc:
        loop_exc = exc
    finally:
        # HR-036: Always drain any active/pending combat and leave character safely guarded/parked.
        final_pre_snap = _safe_read_snap()
        heading_fn, bounds_fn = _escape_context_for_snapshot(final_pre_snap)
        eff_after = str(cfg.after or 'guard')
        rem_for_guard = max(0.0, _remaining_total_budget() - 5.0)
        eff_guard_s = min(float(cfg.guard_seconds), rem_for_guard) if total_budget_s > 0 else float(cfg.guard_seconds)
        try:
            if safe_finish_fn is not None:
                safety_res = safe_finish_fn(
                    rt,
                    after=eff_after,
                    guard_duration_s=eff_guard_s,
                    guard_no_logout=bool(cfg.guard_no_logout),
                )
            else:
                ref = None if (eff_after == 'guard' and cfg.guard_no_logout) else _load_optional_reference_images(cfg.logout_reference)
                if isinstance(ref, list):
                    ref = ref[0]
                safety_res = ensure_safe_finish(
                    rt,
                    after=eff_after,
                    selection_reference=ref,
                    action_bar=action_bar,
                    guard_duration_s=eff_guard_s,
                    escape_heading_fn=heading_fn,
                    escape_bounds_fn=bounds_fn,
                )
        except Exception as exc:
            safety_res = {'result': 'safe_finish_error', 'error': repr(exc)}

    loop_res = loop_res or {
        'ok': False,
        'reason': (
            f'campaign_loop_exception:{type(loop_exc).__name__}'
            if loop_exc is not None
            else 'campaign_loop_aborted'
        ),
        'terminal_state': TerminalState.BLOCKED.value,
        'steps': 0,
        'history': (),
        'ctx': run_ctx,
        'degraded_subchecks': (),
        'consecutive_failures': 0,
    }

    post_snap = _safe_read_snap()
    final_guid = normalize_player_guid(
        active_guid
        or post_snap.get('player_guid')
        or getattr(run_ctx, 'player_guid', None)
    )
    handed_off = bool(getattr(rt, 'handed_off', False)) or (
        isinstance(safety_res, Mapping) and safety_res.get('result') == 'handoff_confirmed'
    )

    ok = bool(loop_res.get('ok'))
    reason = str(loop_res.get('reason') or 'unknown')
    terminal_state = str(loop_res.get('terminal_state') or TerminalState.BLOCKED.value)

    # Apply canary & handoff-margin classifications cleanly.
    gate_kind = gate_state.get('kind')
    if gate_kind == 'zone_transition_gated':
        ok = True
        reason = 'zone_transition_gated'
        terminal_state = TerminalState.SAFE_OWNED.value
    elif gate_kind == 'handoff_margin_reached' or (
        reason == 'budget_exhausted' and handoff_margin_s > 0.0
    ):
        ok = True
        reason = 'handoff_margin_reached'
        terminal_state = TerminalState.SAFE_OWNED.value
    elif gate_kind == 'unverified_stage_gated':
        ok = False
        reason = f"unverified_stage_gated:{gate_state.get('stage_id')}:{gate_state.get('stage_status')}"
        terminal_state = TerminalState.BLOCKED.value

    # Reconcile final post-safety terminal state (HR-036: dead/combat overrides everything).
    safety_result = str((safety_res or {}).get('result') or '')
    safety_final = (safety_res or {}).get('final') if isinstance(safety_res, Mapping) else None
    eff_final_snap = safety_final if isinstance(safety_final, Mapping) and safety_final else post_snap
    if eff_final_snap.get('dead') or eff_final_snap.get('combat'):
        terminal_state = TerminalState.RECOVERY_REQUIRED.value
        ok = False
    elif safety_result in ('character_selection_confirmed', 'already_on_character_selection'):
        terminal_state = TerminalState.LOGOUT_CONFIRMED.value
    elif handed_off:
        if eff_final_snap.get('casting'):
            terminal_state = TerminalState.RECOVERY_REQUIRED.value
            ok = False
        else:
            terminal_state = TerminalState.HANDOFF_CONFIRMED.value
    elif safety_result == 'guard_completed' and terminal_state == TerminalState.SAFE_OWNED.value:
        terminal_state = TerminalState.SAFE_OWNED.value

    # Persist final terminal_state & snapshot atomically to CharacterProgressStore.
    if store is not None and final_guid is not None:
        try:
            state_update: dict[str, Any] = {'last_terminal_state': terminal_state}
            for int_key in ('level', 'xp', 'xp_max', 'zone_hash'):
                val = eff_final_snap.get(int_key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    state_update[int_key] = int(val)
            store.update(
                final_guid,
                state=state_update,
                auto_save=bool(store.path is not None),
            )
        except Exception as exc:
            ledger_errors.append(f'progress_store_update_error:{exc!r}')

    history = loop_res.get('history') or ()
    total_kills, total_xp, total_deaths = _aggregate_history_totals(history)
    elapsed_s = round(max(0.0, float(eff_clock()) - started_at), 2)
    remaining_budget_s = round(_remaining_total_budget(), 2)

    degraded = tuple(loop_res.get('degraded_subchecks') or ())
    subchecks = [
        SubcheckReceipt(
            name='campaign_loop',
            ok=ok,
            required=True,
            reason=reason,
            detail={'steps': int(loop_res.get('steps', 0) or 0), 'kills': total_kills, 'xp_gained': total_xp},
        )
    ]
    for sc in degraded:
        if isinstance(sc, Mapping):
            subchecks.append(
                SubcheckReceipt(
                    name=str(sc.get('name') or 'degraded_subcheck'),
                    ok=False,
                    required=False,
                    reason=str(sc.get('detail') or sc.get('reason') or 'degraded'),
                )
            )
    campaign_receipt = ActionReceipt.build(
        'campaign_run',
        subchecks,
        terminal_state=TerminalState(terminal_state),
        reason=reason,
        details={
            'elapsed_s': elapsed_s,
            'remaining_budget_s': remaining_budget_s,
            'handoff_margin_s': handoff_margin_s,
            'kills': total_kills,
            'xp_gained': total_xp,
            'deaths': total_deaths,
        },
    )

    report: dict[str, Any] = {
        'ok': ok,
        'dry_run': False,
        'reason': reason,
        'terminal_state': terminal_state,
        'steps': int(loop_res.get('steps', 0) or 0),
        'elapsed_s': elapsed_s,
        'budget_s': total_budget_s,
        'handoff_margin_s': handoff_margin_s,
        'remaining_budget_s': remaining_budget_s,
        'kills': total_kills,
        'xp_gained': total_xp,
        'deaths': total_deaths,
        'consecutive_failures': int(loop_res.get('consecutive_failures', 0) or 0),
        'degraded_subchecks': _serialize_value(degraded),
        'history': _serialize_value(history),
        'safety': _serialize_value(safety_res),
        'receipt': campaign_receipt.to_dict(),
        'player_guid': final_guid,
        'progress_file': str(store.path) if (store is not None and store.path is not None) else None,
        'allow_zone_transition': bool(cfg.allow_zone_transition),
        'enable_riding': bool(cfg.enable_riding),
        'allow_unverified': bool(cfg.allow_unverified),
        'handed_off': handed_off,
    }
    if loop_exc is not None:
        report['loop_error'] = repr(loop_exc)
    if gate_state:
        report['gate'] = _serialize_value(gate_state)
    if ledger_errors:
        report['ledger_hook_errors'] = list(ledger_errors)

    if isinstance(getattr(rt, 'report', None), dict):
        rt.report['campaign_live'] = report
        persist_fn = getattr(rt, 'persist', None)
        if callable(persist_fn):
            try:
                persist_fn(force=True)
            except Exception:
                pass

    _emit_ledger({
        'event': 'campaign_finish',
        'player_guid': final_guid,
        'ok': ok,
        'reason': reason,
        'terminal_state': terminal_state,
        'steps': report['steps'],
        'elapsed_s': elapsed_s,
        'kills': total_kills,
        'xp_gained': total_xp,
        'deaths': total_deaths,
    })
    return report


def run_live_campaign(
    config: LiveCampaignConfig | None = None,
    *,
    runtime: Any = None,
    progress_store: CharacterProgressStore | None = None,
    ctx: RunContext | None = None,
    clock: Callable[[], float] | None = None,
    snapshot_fn: Callable[[], dict[str, Any] | None] | None = None,
    enter_world_fn: Callable[[], Any] | None = None,
    corpse_recover_fn: Callable[[], Any] | None = None,
    guard_fn: Callable[..., Any] | None = None,
    popup_fn: Callable[[], Any] | None = None,
    town_handlers: dict[str, Callable] | None = None,
    town_handlers_factory: Callable[..., dict[str, Callable]] = build_town_handlers,
    grind_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    field_session_fn: Callable[..., dict[str, Any]] = run_field_session,
    load_profile_fn: Callable[[str], dict[str, Any]] = load_field_profile,
    transit_handlers: dict[str, Callable] | None = None,
    transit_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    return_to_hub_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    safe_finish_fn: Callable[..., dict[str, Any]] | None = None,
    ledger_hook: Callable[[dict[str, Any]], Any] | None = None,
    send_hearth_fn: Callable[[Any], Any] | None = None,
    # Convenience kwargs matching LiveCampaignConfig when `config` is omitted
    target_level: int | None = None,
    budget_s: float | None = None,
    handoff_margin_s: float | None = None,
    slice_budget_s: float | None = None,
    max_steps: int | None = None,
    max_consecutive_failures: int | None = None,
    enter_first: bool | None = None,
    allow_zone_transition: bool | None = None,
    enable_riding: bool | None = None,
    allow_unverified: bool | None = None,
    dry_run: bool | None = None,
    offline_level: int | None = None,
    offline_zone_hash: int | None = None,
    progress_file: Path | str | None = None,
    after: str | None = None,
    guard_seconds: float | None = None,
    guard_no_logout: bool | None = None,
    logout_reference: str | None = None,
    player_guid: str | int | None = None,
    port: int | None = None,
    restore_foreground: bool | None = None,
) -> dict[str, Any]:
    """Single-`ClientRuntime` entry point for Unified 1-60 Campaign execution.

    - In `--dry-run` mode: never opens `ClientRuntime.live()`, sends zero input, and writes
      nothing to disk.
    - When `runtime` is supplied: reuses that single `ClientRuntime` directly (zero nested
      `ClientRuntime.live()` calls).
    - When `runtime` is `None` in live mode: opens ONE `ClientRuntime.live(...)` for the
      entire bounded campaign loop.
    """
    base = config if config is not None else LiveCampaignConfig()
    eff_cfg = LiveCampaignConfig(
        target_level=base.target_level if target_level is None else int(target_level),
        budget_s=base.budget_s if budget_s is None else float(budget_s),
        handoff_margin_s=base.handoff_margin_s if handoff_margin_s is None else float(handoff_margin_s),
        slice_budget_s=base.slice_budget_s if slice_budget_s is None else float(slice_budget_s),
        max_steps=base.max_steps if max_steps is None else int(max_steps),
        max_consecutive_failures=(
            base.max_consecutive_failures
            if max_consecutive_failures is None
            else int(max_consecutive_failures)
        ),
        enter_first=base.enter_first if enter_first is None else bool(enter_first),
        allow_zone_transition=(
            base.allow_zone_transition
            if allow_zone_transition is None
            else bool(allow_zone_transition)
        ),
        enable_riding=base.enable_riding if enable_riding is None else bool(enable_riding),
        allow_unverified=base.allow_unverified if allow_unverified is None else bool(allow_unverified),
        dry_run=base.dry_run if dry_run is None else bool(dry_run),
        offline_level=base.offline_level if offline_level is None else int(offline_level),
        offline_zone_hash=(
            base.offline_zone_hash if offline_zone_hash is None else int(offline_zone_hash)
        ),
        progress_file=base.progress_file if progress_file is None else progress_file,
        after=base.after if after is None else str(after),
        guard_seconds=base.guard_seconds if guard_seconds is None else float(guard_seconds),
        guard_no_logout=base.guard_no_logout if guard_no_logout is None else bool(guard_no_logout),
        logout_reference=base.logout_reference if logout_reference is None else str(logout_reference),
        player_guid=base.player_guid if player_guid is None else player_guid,
        port=base.port if port is None else int(port),
        restore_foreground=(
            base.restore_foreground if restore_foreground is None else bool(restore_foreground)
        ),
        prefer_duskwood_20_30=base.prefer_duskwood_20_30,
        align_zone_transition_to_even_level=base.align_zone_transition_to_even_level,
    )

    if eff_cfg.dry_run:
        return _run_dry_run(
            eff_cfg,
            runtime=runtime,
            snapshot_fn=snapshot_fn,
            progress_store=progress_store,
        )

    common_kwargs = dict(
        progress_store=progress_store,
        ctx=ctx,
        clock=clock,
        snapshot_fn=snapshot_fn,
        enter_world_fn=enter_world_fn,
        corpse_recover_fn=corpse_recover_fn,
        guard_fn=guard_fn,
        popup_fn=popup_fn,
        town_handlers=town_handlers,
        town_handlers_factory=town_handlers_factory,
        grind_fn=grind_fn,
        field_session_fn=field_session_fn,
        load_profile_fn=load_profile_fn,
        transit_handlers=transit_handlers,
        transit_fn=transit_fn,
        return_to_hub_fn=return_to_hub_fn,
        safe_finish_fn=safe_finish_fn,
        ledger_hook=ledger_hook,
        send_hearth_fn=send_hearth_fn,
    )

    if runtime is not None:
        return _execute_live_with_runtime(runtime, eff_cfg, **common_kwargs)

    live_kwargs: dict[str, Any] = {
        'run_prefix': f'campaign_lv{eff_cfg.target_level}',
        'restore_foreground': eff_cfg.restore_foreground,
    }
    if eff_cfg.player_guid is not None:
        live_kwargs['expected_player_guid'] = eff_cfg.player_guid
    if eff_cfg.port is not None:
        live_kwargs['port'] = eff_cfg.port

    with ClientRuntime.live(**live_kwargs) as rt:
        return _execute_live_with_runtime(rt, eff_cfg, **common_kwargs)


def campaign_exit_code(report: Mapping[str, Any] | None) -> int:
    """Map a `run_live_campaign` report to a canonical CLI exit code (0=ok/safe, 2=blocked/recovery)."""
    if not isinstance(report, Mapping):
        return 2
    tstate = str(report.get('terminal_state') or '')
    if tstate in (TerminalState.RECOVERY_REQUIRED.value, TerminalState.BLOCKED.value):
        return 2
    if report.get('ok') and tstate in (
        TerminalState.TASK_COMPLETED.value,
        TerminalState.SAFE_OWNED.value,
        TerminalState.HANDOFF_CONFIRMED.value,
        TerminalState.LOGOUT_CONFIRMED.value,
    ):
        return 0
    return 1


__all__ = [
    'DEFAULT_CAMPAIGN_BUDGET_S',
    'DEFAULT_HANDOFF_MARGIN_S',
    'DEFAULT_MAX_CONSECUTIVE_FAILURES',
    'DEFAULT_MAX_STEPS',
    'DEFAULT_SLICE_BUDGET_S',
    'HEARTHSTONE_ITEM_ID',
    'LiveCampaignConfig',
    'build_live_entry_handlers',
    'build_live_grind_fn',
    'build_live_town_handlers',
    'build_live_transit_handlers',
    'build_offline_snapshot',
    'campaign_exit_code',
    'cast_hearthstone_zero_chat',
    'read_live_snapshot',
    'read_readonly_desktop_snapshot',
    'run_live_campaign',
]
