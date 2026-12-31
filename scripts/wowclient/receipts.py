"""Canonical action receipts and six-state terminal protocol for wowclient."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Sequence


class TerminalState(str, Enum):
    """Canonical six-state terminal classification for bounded wowclient runs."""

    TASK_COMPLETED = 'TASK_COMPLETED'
    SAFE_OWNED = 'SAFE_OWNED'
    HANDOFF_CONFIRMED = 'HANDOFF_CONFIRMED'
    LOGOUT_CONFIRMED = 'LOGOUT_CONFIRMED'
    RECOVERY_REQUIRED = 'RECOVERY_REQUIRED'
    BLOCKED = 'BLOCKED'

    def __str__(self) -> str:
        return self.value


TERMINAL_STATES: frozenset[str] = frozenset(state.value for state in TerminalState)

_LOGOUT_CONFIRMED_RESULTS: frozenset[str] = frozenset({
    'character_selection_confirmed',
    'already_on_character_selection',
})

_RECOVERY_SAFETY_RESULTS: frozenset[str] = frozenset({
    'player_dead',
    'combat_unresolved_timeout',
    'stopped_during_combat_drain',
})

_RECOVERY_TASK_RESULTS: frozenset[str] = frozenset({
    'player_dead',
    'death_loop_repair_required',
    'recovery_failed',
    'corpse_recovery_failed',
    'release_failed',
    'durability_breaker_tripped',
})

_COMPLETED_TASK_RESULTS: frozenset[str] = frozenset({
    'time_budget_complete',
    'target_level_reached',
    'max_laps_complete',
    'recovery_completed',
    'ok',
    'completed',
    'task_completed',
})

_BLOCKED_TASK_RESULTS: frozenset[str] = frozenset({
    'invalid_profile',
    'invalid_run_limits',
    'entry_failed',
    'parity_gate_failed',
    'blocked',
    'task_error',
    'patrol_route_stalled',
    'approach_failed',
    'transition_limit',
    'not_started',
})

_BLOCKED_SAFETY_RESULTS: frozenset[str] = frozenset({
    'safe_finish_error',
    'telemetry_unavailable',
})


@dataclass(frozen=True)
class SubcheckReceipt:
    """Single verifiable subcheck contributing to an ActionReceipt."""

    name: str
    ok: bool
    required: bool = True
    reason: str = ''
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'name': self.name,
            'ok': bool(self.ok),
            'required': bool(self.required),
        }
        if self.reason:
            out['reason'] = self.reason
        if self.detail:
            out['detail'] = dict(self.detail)
        return out


def compute_receipt_status(subchecks: Sequence[SubcheckReceipt]) -> str:
    """Compute canonical 3-state status ('ok' | 'degraded' | 'failed') from subchecks.

    Rule:
      - Any required=True subcheck with ok=False -> 'failed'
      - All required=True ok, any required=False with ok=False -> 'degraded'
      - All ok -> 'ok'
    """
    has_optional_failure = False
    for sc in subchecks:
        if not sc.ok:
            if sc.required:
                return 'failed'
            has_optional_failure = True
    return 'degraded' if has_optional_failure else 'ok'


@dataclass
class ActionReceipt:
    """Structured action receipt with 3-state status and optional TerminalState."""

    action: str
    subchecks: tuple[SubcheckReceipt, ...] = ()
    terminal_state: Optional[TerminalState | str] = None
    reason: str = ''
    details: dict[str, Any] = field(default_factory=dict)
    status: str = ''

    def __post_init__(self) -> None:
        if not isinstance(self.subchecks, tuple):
            self.subchecks = tuple(self.subchecks)
        if self.terminal_state is not None and not isinstance(self.terminal_state, TerminalState):
            self.terminal_state = TerminalState(str(self.terminal_state))
        computed = compute_receipt_status(self.subchecks)
        if not self.status:
            self.status = computed
        elif self.status not in ('ok', 'degraded', 'failed'):
            raise ValueError(f'invalid receipt status: {self.status!r}')

    @property
    def ok(self) -> bool:
        return self.status in ('ok', 'degraded')

    @classmethod
    def build(
        cls,
        action: str,
        subchecks: Sequence[SubcheckReceipt | Mapping[str, Any]] = (),
        *,
        terminal_state: Optional[TerminalState | str] = None,
        reason: str = '',
        details: Optional[Mapping[str, Any]] = None,
    ) -> 'ActionReceipt':
        normalized: list[SubcheckReceipt] = []
        for sc in subchecks:
            if isinstance(sc, SubcheckReceipt):
                normalized.append(sc)
            elif isinstance(sc, Mapping):
                normalized.append(
                    SubcheckReceipt(
                        name=str(sc['name']),
                        ok=bool(sc['ok']),
                        required=bool(sc.get('required', True)),
                        reason=str(sc.get('reason', '')),
                        detail=dict(sc.get('detail') or {}),
                    )
                )
            else:
                raise TypeError(f'unsupported subcheck type: {type(sc).__name__}')
        return cls(
            action=action,
            subchecks=tuple(normalized),
            terminal_state=terminal_state,
            reason=reason,
            details=dict(details or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'action': self.action,
            'status': self.status,
            'ok': self.ok,
            'subchecks': [sc.to_dict() for sc in self.subchecks],
        }
        if self.terminal_state is not None:
            out['terminal_state'] = (
                self.terminal_state.value
                if isinstance(self.terminal_state, TerminalState)
                else str(self.terminal_state)
            )
        if self.reason:
            out['reason'] = self.reason
        if self.details:
            out['details'] = dict(self.details)
        return out


def classify_field_terminal_state(
    report_dict: Optional[Mapping[str, Any]],
    *,
    after: Optional[str] = None,
    handed_off: bool = False,
) -> TerminalState:
    """Map a field_session / safe_finish / owner report into the 6 canonical TerminalStates.

    Distinguishes safe out-of-combat ownership (`SAFE_OWNED`) from confirmed logout
    (`LOGOUT_CONFIRMED`), confirmed handoff (`HANDOFF_CONFIRMED`), completed non-logout
    tasks (`TASK_COMPLETED`), unsafe/dead states (`RECOVERY_REQUIRED`), and preflight or
    runtime blocks (`BLOCKED`).
    """
    if not isinstance(report_dict, Mapping):
        return TerminalState.BLOCKED

    nested_fs = report_dict.get('field_session')
    fs_dict: Mapping[str, Any] = nested_fs if isinstance(nested_fs, Mapping) else {}

    safety_raw = (
        report_dict.get('safety')
        or report_dict.get('safe_finish')
        or fs_dict.get('safety')
        or fs_dict.get('safe_finish')
    )
    safety: Mapping[str, Any] = safety_raw if isinstance(safety_raw, Mapping) else {}
    safety_result = str(safety.get('result') or '')

    task_result = str(report_dict.get('task_result') or fs_dict.get('task_result') or '')
    eff_after = after if after is not None else (safety.get('after') or None)

    final_raw = safety.get('final')
    if not isinstance(final_raw, Mapping) or not final_raw:
        final_raw = report_dict.get('final')
    if not isinstance(final_raw, Mapping) or not final_raw:
        final_raw = fs_dict.get('final')
    final: Mapping[str, Any] = final_raw if isinstance(final_raw, Mapping) else {}

    is_dead = bool(final.get('dead'))
    in_combat = bool(final.get('combat'))
    is_casting = bool(final.get('casting'))
    has_safe_ooc_final = bool(final) and not is_dead and not in_combat

    eff_handed_off = bool(
        handed_off
        or report_dict.get('handed_off')
        or fs_dict.get('handed_off')
        or safety_result == 'handoff_confirmed'
    )

    deaths = int(report_dict.get('deaths') or fs_dict.get('deaths') or 0)
    errors_raw = report_dict.get('errors') or fs_dict.get('errors')
    has_errors = bool(
        report_dict.get('error')
        or fs_dict.get('error')
        or (isinstance(errors_raw, Sequence) and not isinstance(errors_raw, (str, bytes)) and len(errors_raw) > 0)
        or (isinstance(errors_raw, str) and bool(errors_raw))
    )
    dur_guard = report_dict.get('durability_guard') or fs_dict.get('durability_guard')
    durability_tripped = bool(isinstance(dur_guard, Mapping) and dur_guard.get('tripped'))

    # 1. Confirmed back on character selection screen.
    if safety_result in _LOGOUT_CONFIRMED_RESULTS:
        return TerminalState.LOGOUT_CONFIRMED

    # 2. Live telemetry or safe_finish indicates dead or unresolved combat -> recovery required.
    if is_dead or in_combat or safety_result in _RECOVERY_SAFETY_RESULTS:
        return TerminalState.RECOVERY_REQUIRED

    # 3. Confirmed safe handoff (HR-036: never confirm handoff while dead/combat/casting).
    if eff_handed_off:
        if is_casting:
            return TerminalState.RECOVERY_REQUIRED
        return TerminalState.HANDOFF_CONFIRMED

    # 4. Unresolved death-loop / recovery failure / tripped durability breaker without logout.
    if task_result in _RECOVERY_TASK_RESULTS or durability_tripped:
        return TerminalState.RECOVERY_REQUIRED

    # 5. Completed task when caller explicitly requested after='none' (or no post-task logout/guard).
    if (
        eff_after == 'none'
        and task_result in _COMPLETED_TASK_RESULTS
        and not has_errors
        and (
            safety_result == 'drained_no_logout'
            or has_safe_ooc_final
            or bool(report_dict.get('safe_terminal'))
        )
    ):
        return TerminalState.TASK_COMPLETED

    if (
        not safety
        and eff_after in (None, 'none')
        and task_result in _COMPLETED_TASK_RESULTS
        and not has_errors
        and deaths == 0
    ):
        return TerminalState.TASK_COMPLETED

    # 6. Character confirmed alive & out-of-combat in-world without clicking logout:
    #    covers guard_completed (--guard-no-logout / --after guard), drained_no_logout,
    #    or logout menu failure (e.g. menu_button_inactive) when final telemetry proves safe OOC.
    if safety_result == 'guard_completed':
        return TerminalState.SAFE_OWNED

    if has_safe_ooc_final and safety_result not in _BLOCKED_SAFETY_RESULTS:
        return TerminalState.SAFE_OWNED

    # 7. Hard errors / preflight / parity / telemetry blocks.
    if (
        task_result in _BLOCKED_TASK_RESULTS
        or safety_result in _BLOCKED_SAFETY_RESULTS
        or has_errors
    ):
        return TerminalState.BLOCKED

    # 8. Recorded deaths without confirmed safe/logout/handoff outcome.
    if deaths > 0:
        return TerminalState.RECOVERY_REQUIRED

    # 9. Clean completed task fallback when no safety block was present.
    if task_result in _COMPLETED_TASK_RESULTS:
        return TerminalState.TASK_COMPLETED

    return TerminalState.BLOCKED
