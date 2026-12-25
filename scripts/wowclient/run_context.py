"""Stage R4-E: Unified RunContext, entry state gate, and HR-011 popup deadlock recovery.

Provides:
- `RunContext`: Single source of truth for shared trackers, navigation handles,
  escape paths, configs, and killed-GUID sets across state transitions
  (`CORPSE_RECOVERY -> ESCAPE -> SAFE_FINISH`, `PATROL -> COMBAT -> ESCAPE`)
  so no module drops shared state or reverses 180 degrees.
- `classify_entry_state`: Deterministic priority classification of live
  telemetry snapshots at session entry.
- `recover_or_enter`: Pure, mockable entry gate that clears `chat_open` /
  `game_menu` before routing to world entry, spirit release, ghost corpse run,
  immediate combat self-defense (HR-005), or ready state.
- `handle_popup_deadlock` (HR-011): Bounded `ESC` -> `Enter` -> micro-menu
  relog fallback when a popup, dialog, chat box, or game menu blocks progress.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


__all__ = [
    'RunContext',
    'classify_entry_state',
    'recover_or_enter',
    'handle_popup_deadlock',
]


@dataclass
class RunContext:
    """Single source of truth passed across WoW client state transitions."""

    zone_hash: int | None = None
    cleared_trail: object = None
    nav3d: object = None
    escape_paths: tuple = ()
    nova_tracker: object = None
    blink_tracker: object = None
    cast_timer: object = None
    retreat_config: object = None
    combat_config: object = None
    recently_killed_guids: set = field(default_factory=set)
    last_escape_heading: float | None = None
    last_trained_level: int | None = None
    last_mail_level: int | None = None

    def as_recovery_kwargs(self) -> dict[str, Any]:
        """Return non-None keyword arguments for recovery / corpse-run routines."""
        raw = {
            'cleared_trail': self.cleared_trail,
            'nav3d': self.nav3d,
            'escape_paths': self.escape_paths,
            'nova_tracker': self.nova_tracker,
            'blink_tracker': self.blink_tracker,
            'retreat_config': self.retreat_config,
            'combat_config': self.combat_config,
            'recently_killed_guids': self.recently_killed_guids,
        }
        return {k: v for k, v in raw.items() if v is not None}

    def as_patrol_kwargs(self) -> dict[str, Any]:
        """Return non-None keyword arguments for patrol / field-session routines."""
        raw = {
            'cleared_trail': self.cleared_trail,
            'nav3d': self.nav3d,
            'nova_tracker': self.nova_tracker,
            'blink_tracker': self.blink_tracker,
            'shared_cast_timer': self.cast_timer,
            'retreat_config': self.retreat_config,
            'combat_config': self.combat_config,
        }
        return {k: v for k, v in raw.items() if v is not None}


def classify_entry_state(state: dict | None) -> str:
    """Classify a telemetry snapshot into a deterministic entry state.

    Priority order:
      1. `state is None` or empty -> `'no_telemetry'`
      2. `on_selection_screen` -> `'selection_screen'`
      3. `chat_open` or `game_menu` -> `'popup_blocked'`
      4. `dead` and `corpse_exists` -> `'ghost_corpse_run'`
      5. `dead` -> `'dead_needs_release'`
      6. `combat` -> `'in_world_combat'`
      7. else -> `'in_world_ready'`
    """
    if not state:
        return 'no_telemetry'
    if state.get('on_selection_screen'):
        return 'selection_screen'
    if state.get('chat_open') or state.get('game_menu'):
        return 'popup_blocked'
    if state.get('dead') and state.get('corpse_exists'):
        return 'ghost_corpse_run'
    if state.get('dead'):
        return 'dead_needs_release'
    if state.get('combat'):
        return 'in_world_combat'
    return 'in_world_ready'


def _result_ok(res: Any) -> bool:
    if res is None:
        return True
    if isinstance(res, dict):
        return bool(res.get('ok', True))
    return bool(res)


def _is_popup_blocked(state: dict | None) -> bool:
    return bool(
        state
        and (
            state.get('chat_open')
            or state.get('game_menu')
            or state.get('popup_open')
        )
    )


def recover_or_enter(
    read_state_fn: Callable[[], dict | None],
    *,
    enter_fn: Callable[[], Any] | None = None,
    close_ui_fn: Callable[[dict | None], Any] | None = None,
    release_fn: Callable[[], Any] | None = None,
    corpse_run_fn: Callable[[], Any] | None = None,
    combat_guard_fn: Callable[[], Any] | None = None,
    max_ui_clear_attempts: int = 2,
) -> dict[str, Any]:
    """Pure mockable session entry gate.

    Clears blocking `chat_open` / `game_menu` overlays up to
    `max_ui_clear_attempts` via `close_ui_fn(state)` and re-reads telemetry
    before routing to the single matching action:
      - `'selection_screen'` -> `enter_fn()`
      - `'dead_needs_release'` -> `release_fn()` (never when already ghost)
      - `'ghost_corpse_run'` -> `corpse_run_fn()`
      - `'in_world_combat'` -> `combat_guard_fn()` (HR-005 login self-defense)
      - `'in_world_ready'` -> no-op success
    """
    state = read_state_fn()
    entry_state = classify_entry_state(state)
    ui_clear_attempts = 0

    limit = max(0, int(max_ui_clear_attempts))
    while entry_state == 'popup_blocked' and ui_clear_attempts < limit:
        if close_ui_fn is None:
            break
        close_ui_fn(state)
        ui_clear_attempts += 1
        state = read_state_fn()
        entry_state = classify_entry_state(state)

    if entry_state == 'no_telemetry':
        return {
            'ok': False,
            'action': 'no_telemetry',
            'entry_state': 'no_telemetry',
            'reason': 'no_telemetry',
            'ui_clear_attempts': ui_clear_attempts,
            'state': state,
        }

    if entry_state == 'popup_blocked':
        return {
            'ok': False,
            'action': 'popup_blocked',
            'entry_state': 'popup_blocked',
            'reason': 'missing_close_ui_fn' if close_ui_fn is None else 'ui_still_blocked',
            'ui_clear_attempts': ui_clear_attempts,
            'state': state,
        }

    if entry_state == 'selection_screen':
        if enter_fn is None:
            return {
                'ok': False,
                'action': 'enter_world',
                'entry_state': 'selection_screen',
                'reason': 'missing_enter_fn',
                'ui_clear_attempts': ui_clear_attempts,
                'state': state,
            }
        res = enter_fn()
        return {
            'ok': _result_ok(res),
            'action': 'enter_world',
            'entry_state': 'selection_screen',
            'ui_clear_attempts': ui_clear_attempts,
            'result': res,
            'state': state,
        }

    if entry_state == 'dead_needs_release':
        if release_fn is None:
            return {
                'ok': False,
                'action': 'release_spirit',
                'entry_state': 'dead_needs_release',
                'reason': 'missing_release_fn',
                'ui_clear_attempts': ui_clear_attempts,
                'state': state,
            }
        res = release_fn()
        return {
            'ok': _result_ok(res),
            'action': 'release_spirit',
            'entry_state': 'dead_needs_release',
            'ui_clear_attempts': ui_clear_attempts,
            'result': res,
            'state': state,
        }

    if entry_state == 'ghost_corpse_run':
        if corpse_run_fn is None:
            return {
                'ok': False,
                'action': 'corpse_run',
                'entry_state': 'ghost_corpse_run',
                'reason': 'missing_corpse_run_fn',
                'ui_clear_attempts': ui_clear_attempts,
                'state': state,
            }
        res = corpse_run_fn()
        return {
            'ok': _result_ok(res),
            'action': 'corpse_run',
            'entry_state': 'ghost_corpse_run',
            'ui_clear_attempts': ui_clear_attempts,
            'result': res,
            'state': state,
        }

    if entry_state == 'in_world_combat':
        if combat_guard_fn is None:
            return {
                'ok': False,
                'action': 'combat_guard',
                'entry_state': 'in_world_combat',
                'reason': 'missing_combat_guard_fn',
                'ui_clear_attempts': ui_clear_attempts,
                'state': state,
            }
        res = combat_guard_fn()
        return {
            'ok': _result_ok(res),
            'action': 'combat_guard',
            'entry_state': 'in_world_combat',
            'ui_clear_attempts': ui_clear_attempts,
            'result': res,
            'state': state,
        }

    return {
        'ok': True,
        'action': 'none',
        'entry_state': 'in_world_ready',
        'ui_clear_attempts': ui_clear_attempts,
        'state': state,
    }


def handle_popup_deadlock(
    read_state_fn: Callable[[], dict | None],
    *,
    esc_fn: Callable[[], Any],
    enter_fn: Callable[[], Any] | None = None,
    menu_relog_fn: Callable[[], Any] | None = None,
    max_esc_attempts: int = 2,
) -> dict[str, Any]:
    """HR-011: Bounded popup/chat/menu deadlock recovery with relog fallback.

    Escalation ladder while `chat_open`, `game_menu`, or `popup_open` is truthy:
      1. Send `esc_fn()` up to `max_esc_attempts`, re-reading state after each.
      2. If still blocked and `enter_fn` is provided, send `enter_fn()` once
         and re-read state.
      3. If still blocked and `menu_relog_fn` is provided, invoke
         `menu_relog_fn()` (micro-menu icon logout/relog fallback).
      4. Otherwise report unresolved `popup_stuck`.
    """
    state = read_state_fn()
    attempts = 0
    esc_attempts = 0
    enter_tried = False

    if not _is_popup_blocked(state):
        return {
            'ok': True,
            'action': 'none',
            'attempts': 0,
            'state': state,
        }

    esc_limit = max(0, int(max_esc_attempts))
    while _is_popup_blocked(state) and esc_attempts < esc_limit:
        esc_fn()
        attempts += 1
        esc_attempts += 1
        state = read_state_fn()

    if not _is_popup_blocked(state):
        return {
            'ok': True,
            'action': 'cleared',
            'method': 'esc',
            'attempts': attempts,
            'esc_attempts': esc_attempts,
            'state': state,
        }

    if enter_fn is not None:
        enter_fn()
        attempts += 1
        enter_tried = True
        state = read_state_fn()
        if not _is_popup_blocked(state):
            return {
                'ok': True,
                'action': 'cleared',
                'method': 'enter',
                'attempts': attempts,
                'esc_attempts': esc_attempts,
                'enter_tried': True,
                'state': state,
            }

    if menu_relog_fn is not None:
        res = menu_relog_fn()
        return {
            'ok': _result_ok(res),
            'action': 'menu_relog',
            'attempts': attempts,
            'esc_attempts': esc_attempts,
            'enter_tried': enter_tried,
            'result': res,
            'state': state,
        }

    return {
        'ok': False,
        'action': 'popup_stuck',
        'reason': 'popup_deadlock_unresolved',
        'attempts': attempts,
        'esc_attempts': esc_attempts,
        'enter_tried': enter_tried,
        'state': state,
    }
