"""Unified Campaign execution loop tying together R1-R4 + Phase 2B modules:

- `run_context.py`: `RunContext`, `recover_or_enter`, `handle_popup_deadlock` (HR-011)
- `campaign.py`: `CampaignConfig`, `plan_next_campaign_action`
- `town_service.py`: `run_town_visit` (3-state receipt + degraded subchecks)
- `travel.router`: unified multi-hop & cross-continent `execute_transit_plan`
- `travel.flight_graph`: `execute_flight_plan`
- `char_progress.py`: `CharacterProgressStore` per-GUID hydration & atomic persistence
- `receipts.py`: canonical 3-state `ActionReceipt` and 6-state `TerminalState`

100% pure/mockable so both unit tests and live CLI adapters share one state machine.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Mapping

from .campaign import CampaignConfig, CampaignDecision, plan_next_campaign_action
from .char_progress import CharacterProgressStore, normalize_player_guid
from .receipts import ActionReceipt, TerminalState
from .run_context import RunContext, handle_popup_deadlock, recover_or_enter
from .town_service import FlightUnlockTracker, run_town_visit
from .travel.flight_graph import execute_flight_plan
from .travel.router import execute_transit_plan


_RECOVERY_REASONS: frozenset[str] = frozenset({
    'player_dead',
    'player_dead_after_leg',
    'combat_unresolved',
    'combat_guard_failed',
    'combat_abort_no_guard',
    'combat_unresolved_timeout',
    'death_loop_repair_required',
    'corpse_recovery_failed',
    'release_failed',
    'recovery_failed',
    'durability_breaker_tripped',
})

_NON_RETRYABLE_REASONS: frozenset[str] = frozenset({
    'missing_grind_handler',
    'missing_travel_handler',
    'missing_return_to_hub_handler',
    'invalid_profile',
    'parity_gate_failed',
})


def _resolve_active_guid(
    explicit_guid: str | int | None,
    context: RunContext,
    snap: Mapping[str, Any] | None,
) -> str | None:
    for candidate in (
        explicit_guid,
        (snap.get('player_guid') if isinstance(snap, Mapping) else None),
        getattr(context, 'player_guid', None),
    ):
        norm = normalize_player_guid(candidate)
        if norm is not None:
            return norm
    return None


def _sync_unlocked_to_context(
    context: RunContext,
    unlocked_tracker: FlightUnlockTracker | set[str] | None,
) -> list[str]:
    if isinstance(unlocked_tracker, (FlightUnlockTracker, set)):
        flights = sorted(str(k).strip().lower() for k in unlocked_tracker if str(k or '').strip())
    else:
        existing = getattr(context, 'unlocked_flights', None)
        flights = sorted(str(k).strip().lower() for k in (existing or ()) if str(k or '').strip())
    setattr(context, 'unlocked_flights', set(flights))
    return flights


def _hydrate_context_from_store(
    progress_store: CharacterProgressStore,
    guid: str,
    context: RunContext,
    unlocked_tracker: FlightUnlockTracker | set[str] | None,
    track_flights: bool,
) -> tuple[FlightUnlockTracker | set[str] | None, bool]:
    """Hydrate `RunContext` and flight unlock state from persisted per-GUID bucket."""
    setattr(context, 'player_guid', guid)
    bucket = progress_store.get(guid, create=False)
    if bucket is None:
        _sync_unlocked_to_context(context, unlocked_tracker)
        return unlocked_tracker, track_flights

    ms = bucket.get('milestones') or {}
    sf = bucket.get('safety') or {}
    st = bucket.get('state') or {}

    if context.zone_hash is None and st.get('zone_hash') is not None:
        context.zone_hash = int(st['zone_hash'])
    if context.last_trained_level is None and ms.get('last_trained_level') is not None:
        context.last_trained_level = int(ms['last_trained_level'])
    if context.last_mail_level is None and ms.get('last_mail_level') is not None:
        context.last_mail_level = int(ms['last_mail_level'])
    if getattr(context, 'hearthstone_hub_key', None) is None and ms.get('hearthstone_hub_key') is not None:
        setattr(context, 'hearthstone_hub_key', str(ms['hearthstone_hub_key']))
    if getattr(context, 'riding_skill_level', None) is None:
        setattr(context, 'riding_skill_level', int(ms.get('riding_skill_level', 0) or 0))
    if getattr(context, 'baseline_max_health', None) is None and sf.get('baseline_max_health') is not None:
        setattr(context, 'baseline_max_health', int(sf['baseline_max_health']))

    stored_flights = [
        str(k).strip().lower()
        for k in (ms.get('unlocked_flights') or ())
        if str(k or '').strip()
    ]
    if stored_flights:
        if isinstance(unlocked_tracker, FlightUnlockTracker):
            for fk in stored_flights:
                unlocked_tracker.mark_unlocked(fk)
        elif isinstance(unlocked_tracker, set):
            unlocked_tracker.update(stored_flights)
        else:
            unlocked_tracker = FlightUnlockTracker(stored_flights)
            track_flights = True

    _sync_unlocked_to_context(context, unlocked_tracker)
    return unlocked_tracker, track_flights


def _sync_context_from_snapshot(context: RunContext, snap: Mapping[str, Any] | None) -> None:
    """Refresh live context metadata from a fresh snapshot without clobbering baselines."""
    if not isinstance(snap, Mapping) or not snap:
        return
    if snap.get('zone_hash') is not None:
        context.zone_hash = int(snap['zone_hash'])
    hs_hub = snap.get('hearthstone_hub_key') or snap.get('hearth_hub_key')
    if hs_hub is not None and str(hs_hub).strip():
        setattr(context, 'hearthstone_hub_key', str(hs_hub).strip().lower())
    if snap.get('riding_skill_level') is not None:
        try:
            setattr(context, 'riding_skill_level', int(snap['riding_skill_level']))
        except (TypeError, ValueError):
            pass
    max_hp = snap.get('max_health')
    if (
        isinstance(max_hp, (int, float))
        and not isinstance(max_hp, bool)
        and int(max_hp) > 1
        and not snap.get('dead')
        and not snap.get('resurrection_sickness')
    ):
        cur_bmh = getattr(context, 'baseline_max_health', None)
        if cur_bmh is None or int(max_hp) > int(cur_bmh):
            setattr(context, 'baseline_max_health', int(max_hp))


def _persist_progress(
    progress_store: CharacterProgressStore | None,
    guid: str | None,
    context: RunContext,
    *,
    snap: Mapping[str, Any] | None = None,
    dec: CampaignDecision | None = None,
    unlocked_tracker: FlightUnlockTracker | set[str] | None = None,
    terminal_state: TerminalState | str | None = None,
) -> None:
    """Atomically persist character progress for `guid` to `CharacterProgressStore`."""
    if progress_store is None or guid is None:
        return

    snap_map: Mapping[str, Any] = snap if isinstance(snap, Mapping) else {}
    identity: dict[str, Any] = {}
    if snap_map.get('char_name') is not None:
        identity['char_name'] = str(snap_map['char_name'])
    if snap_map.get('class_name') is not None:
        identity['class_name'] = str(snap_map['class_name'])

    state: dict[str, Any] = {}
    for int_key in ('level', 'xp', 'xp_max', 'zone_hash'):
        val = snap_map.get(int_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            state[int_key] = int(val)
    if 'zone_hash' not in state and context.zone_hash is not None:
        state['zone_hash'] = int(context.zone_hash)
    if dec is not None and dec.stage_id is not None:
        state['current_stage_id'] = str(dec.stage_id)
    if (
        snap_map.get('world_xyz') is not None
        and not snap_map.get('dead')
        and not snap_map.get('combat')
    ):
        state['last_safe_world_xyz'] = snap_map['world_xyz']
    if terminal_state is not None:
        state['last_terminal_state'] = (
            terminal_state.value if isinstance(terminal_state, TerminalState) else str(terminal_state)
        )

    milestones: dict[str, Any] = {}
    if context.last_trained_level is not None:
        milestones['last_trained_level'] = int(context.last_trained_level)
    if context.last_mail_level is not None:
        milestones['last_mail_level'] = int(context.last_mail_level)
    flights = _sync_unlocked_to_context(context, unlocked_tracker)
    if unlocked_tracker is not None or flights:
        milestones['unlocked_flights'] = flights
    hs_hub = getattr(context, 'hearthstone_hub_key', None)
    if hs_hub is not None:
        milestones['hearthstone_hub_key'] = str(hs_hub)
    riding_lvl = getattr(context, 'riding_skill_level', None)
    if riding_lvl is not None:
        milestones['riding_skill_level'] = int(riding_lvl)

    safety: dict[str, Any] = {}
    bmh = getattr(context, 'baseline_max_health', None)
    if bmh is not None and int(bmh) > 1:
        safety['baseline_max_health'] = int(bmh)

    progress_store.update(
        guid,
        identity=(identity or None),
        state=(state or None),
        milestones=(milestones or None),
        safety=(safety or None),
        auto_save=bool(progress_store.path is not None),
    )


def _extract_terminal_state_value(raw: Any) -> TerminalState | None:
    if isinstance(raw, TerminalState):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return TerminalState(raw)
        except ValueError:
            return None
    return None


def _inspect_step_result(
    res: Any,
    action_name: str,
) -> tuple[bool, str, list[dict[str, Any]], TerminalState | None, str]:
    """Inspect a step result (`ActionReceipt`, `dict`, or `bool`) for 3-state status.

    Returns `(ok, receipt_status, degraded_subchecks, terminal_state, reason)`.
    """
    if isinstance(res, ActionReceipt):
        degraded = [
            sc.to_dict()
            for sc in res.subchecks
            if not sc.ok and not sc.required
        ]
        tstate = _extract_terminal_state_value(res.terminal_state)
        reason = res.reason or ('ok' if res.ok else f'{action_name}_failed')
        return res.ok, res.status, degraded, tstate, reason

    if isinstance(res, Mapping):
        receipt_raw = res.get('receipt')
        receipt_status = ''
        degraded: list[dict[str, Any]] = []
        tstate = _extract_terminal_state_value(res.get('terminal_state'))

        if isinstance(receipt_raw, ActionReceipt):
            receipt_status = receipt_raw.status
            degraded = [
                sc.to_dict()
                for sc in receipt_raw.subchecks
                if not sc.ok and not sc.required
            ]
            if tstate is None:
                tstate = _extract_terminal_state_value(receipt_raw.terminal_state)
        elif isinstance(receipt_raw, Mapping):
            receipt_status = str(receipt_raw.get('status') or '')
            if tstate is None:
                tstate = _extract_terminal_state_value(receipt_raw.get('terminal_state'))
            for sc in (receipt_raw.get('subchecks') or ()):
                if isinstance(sc, Mapping) and not sc.get('ok', False) and not sc.get('required', True):
                    metrics = sc.get('metrics')
                    if isinstance(metrics, Mapping) and metrics.get('not_run'):
                        continue
                    degraded.append(dict(sc))

        if not degraded and isinstance(res.get('degraded_subchecks'), (list, tuple)):
            degraded = [
                dict(sc) if isinstance(sc, Mapping) else {'name': str(sc), 'ok': False, 'required': False}
                for sc in res['degraded_subchecks']
            ]

        reason = str(res.get('reason') or res.get('result') or '')
        if res.get('dead') or res.get('combat') or reason in _RECOVERY_REASONS:
            return (
                False,
                'failed',
                degraded,
                TerminalState.RECOVERY_REQUIRED,
                reason or ('player_dead' if res.get('dead') else 'combat_unresolved'),
            )

        if receipt_status == 'failed':
            ok = False
        else:
            ok = bool(res.get('ok', False))

        if not ok:
            return (
                False,
                'failed',
                degraded,
                tstate,
                reason or f'{action_name}_failed',
            )

        if receipt_status == 'degraded' or degraded or str(res.get('status') or '') == 'degraded':
            return (True, 'degraded', degraded, tstate, reason or 'degraded')
        return (True, 'ok', [], tstate, reason or 'ok')

    ok = bool(res)
    return (ok, 'ok' if ok else 'failed', [], None, 'ok' if ok else f'{action_name}_failed')


def _is_non_retryable_failure(reason: str) -> bool:
    if reason in _NON_RETRYABLE_REASONS:
        return True
    if reason.startswith('missing_mandatory_handler_') or reason.startswith('missing_handler:'):
        return True
    return False


def _bounded_stop_terminal_state(snap: Mapping[str, Any] | None) -> TerminalState:
    if isinstance(snap, Mapping) and snap:
        if snap.get('on_selection_screen'):
            return TerminalState.LOGOUT_CONFIRMED
        if snap.get('dead') or snap.get('combat'):
            return TerminalState.RECOVERY_REQUIRED
    return TerminalState.SAFE_OWNED


def run_campaign_loop(
    read_state_fn: Callable[[], dict | None],
    *,
    cfg: CampaignConfig | None = None,
    ctx: RunContext | None = None,
    entry_handlers: dict | None = None,
    town_handlers: dict | None = None,
    grind_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    travel_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    return_to_hub_fn: Callable[[CampaignDecision, RunContext], Any] | None = None,
    transit_handlers: dict | None = None,
    flight_handlers: dict | None = None,
    unlocked_flights: FlightUnlockTracker | set[str] | None = None,
    current_flight_hub_fn: Callable[[], str | None] | None = None,
    progress_store: CharacterProgressStore | None = None,
    player_guid: str | int | None = None,
    max_consecutive_failures: int = 2,
    max_steps: int = 20,
    budget_s: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Execute bounded 1-60 campaign steps with unified entry gating, transit, & persistence."""
    config = cfg or CampaignConfig()
    context = ctx if ctx is not None else RunContext()
    e_handlers = entry_handlers or {}
    t_handlers = town_handlers or {}
    f_handlers = flight_handlers or {}
    tr_handlers = transit_handlers or {}
    failure_limit = max(1, int(max_consecutive_failures))

    track_flights = unlocked_flights is not None
    if isinstance(unlocked_flights, FlightUnlockTracker):
        unlocked_tracker: FlightUnlockTracker | set[str] | None = unlocked_flights
    elif unlocked_flights is not None:
        unlocked_tracker = set(unlocked_flights)
    else:
        unlocked_tracker = None

    active_guid = _resolve_active_guid(player_guid, context, None)
    hydrated_guid: str | None = None
    if progress_store is not None and active_guid is not None:
        unlocked_tracker, track_flights = _hydrate_context_from_store(
            progress_store,
            active_guid,
            context,
            unlocked_tracker,
            track_flights,
        )
        hydrated_guid = active_guid

    start_t = clock()
    history: list[dict] = []
    recorded_degraded_subchecks: list[dict[str, Any]] = []
    consecutive_failures = 0
    last_failure_reason = ''
    last_snap: dict[str, Any] = {}
    last_dec: CampaignDecision | None = None

    def _finish(
        *,
        ok: bool,
        reason: str,
        steps: int,
        terminal_state: TerminalState,
        snap_for_save: Mapping[str, Any] | None = None,
        dec_for_save: CampaignDecision | None = None,
    ) -> dict[str, Any]:
        _persist_progress(
            progress_store,
            active_guid,
            context,
            snap=(snap_for_save if snap_for_save is not None else last_snap),
            dec=(dec_for_save if dec_for_save is not None else last_dec),
            unlocked_tracker=unlocked_tracker,
            terminal_state=terminal_state,
        )
        return dict(
            ok=ok,
            reason=reason,
            terminal_state=terminal_state.value,
            steps=steps,
            history=tuple(history),
            ctx=context,
            degraded_subchecks=tuple(recorded_degraded_subchecks),
            consecutive_failures=consecutive_failures,
        )

    def _record_degraded(action_name: str, degraded_list: list[dict[str, Any]]) -> None:
        if not degraded_list:
            return
        recorded_degraded_subchecks.extend(degraded_list)
        if progress_store is not None and active_guid is not None:
            progress_store.record_degraded_subchecks(
                active_guid,
                degraded_list,
                action=action_name,
                auto_save=bool(progress_store.path is not None),
            )

    last_confirmed_hub: tuple[str, int | None] | None = None

    for step_idx in range(1, max(1, int(max_steps)) + 1):
        if budget_s is not None and (clock() - start_t) >= float(budget_s):
            return _finish(
                ok=True,
                reason='budget_exhausted',
                steps=step_idx - 1,
                terminal_state=_bounded_stop_terminal_state(last_snap),
            )

        # 1. Unified entry gate (clears chat/menu, handles char-select/dead/ghost/combat).
        gate = recover_or_enter(
            read_state_fn,
            enter_fn=e_handlers.get('enter_fn'),
            close_ui_fn=e_handlers.get('close_ui_fn'),
            release_fn=e_handlers.get('release_fn'),
            corpse_run_fn=e_handlers.get('corpse_run_fn'),
            combat_guard_fn=e_handlers.get('combat_guard_fn'),
        )
        gate_state = gate.get('state') if isinstance(gate.get('state'), Mapping) else None
        if active_guid is None:
            active_guid = _resolve_active_guid(player_guid, context, gate_state)
        if progress_store is not None and active_guid is not None and hydrated_guid != active_guid:
            unlocked_tracker, track_flights = _hydrate_context_from_store(
                progress_store,
                active_guid,
                context,
                unlocked_tracker,
                track_flights,
            )
            hydrated_guid = active_guid

        if not gate.get('ok'):
            # HR-011 escalation when popup/UI blocks entry gate.
            if gate.get('entry_state') == 'popup_blocked' and e_handlers.get('esc_fn') is not None:
                esc_res = handle_popup_deadlock(
                    read_state_fn,
                    esc_fn=e_handlers['esc_fn'],
                    enter_fn=e_handlers.get('popup_enter_fn'),
                    menu_relog_fn=e_handlers.get('menu_relog_fn'),
                )
                history.append(dict(step=step_idx, stage='popup_deadlock', result=esc_res))
                if not esc_res.get('ok'):
                    return _finish(
                        ok=False,
                        reason='popup_deadlock_unresolved',
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=gate_state,
                    )
                continue
            history.append(dict(step=step_idx, stage='entry_gate', result=gate))
            entry_state = str(gate.get('entry_state') or '')
            if entry_state in ('dead_needs_release', 'ghost_corpse_run', 'in_world_combat'):
                if (
                    entry_state in ('dead_needs_release', 'ghost_corpse_run')
                    and progress_store is not None
                    and active_guid is not None
                ):
                    progress_store.record_death(
                        active_guid,
                        reason=str(gate.get('reason') or entry_state),
                        zone_hash=(gate_state.get('zone_hash') if gate_state else context.zone_hash),
                        world_xyz=(gate_state.get('world_xyz') if gate_state else None),
                        auto_save=bool(progress_store.path is not None),
                    )
                return _finish(
                    ok=False,
                    reason=str(gate.get('reason') or 'entry_gate_recovery_required'),
                    steps=step_idx,
                    terminal_state=TerminalState.RECOVERY_REQUIRED,
                    snap_for_save=gate_state,
                )
            return _finish(
                ok=False,
                reason=str(gate.get('reason') or 'entry_gate_failed'),
                steps=step_idx,
                terminal_state=TerminalState.BLOCKED,
                snap_for_save=gate_state,
            )

        # Persist recovery step when entry gate performed spirit release / corpse run / combat guard.
        if gate.get('action') in ('release_spirit', 'corpse_run', 'combat_guard'):
            if (
                gate.get('entry_state') in ('dead_needs_release', 'ghost_corpse_run')
                and progress_store is not None
                and active_guid is not None
            ):
                progress_store.record_death(
                    active_guid,
                    reason=str(gate.get('entry_state')),
                    zone_hash=(gate_state.get('zone_hash') if gate_state else context.zone_hash),
                    world_xyz=(gate_state.get('world_xyz') if gate_state else None),
                    auto_save=bool(progress_store.path is not None),
                )
            post_rec_snap = read_state_fn() or {}
            _sync_context_from_snapshot(context, post_rec_snap)
            _persist_progress(
                progress_store,
                active_guid,
                context,
                snap=post_rec_snap,
                unlocked_tracker=unlocked_tracker,
            )

        snap = read_state_fn() or {}
        last_snap = dict(snap)
        if active_guid is None:
            active_guid = _resolve_active_guid(player_guid, context, snap)
        if progress_store is not None and active_guid is not None and hydrated_guid != active_guid:
            unlocked_tracker, track_flights = _hydrate_context_from_store(
                progress_store,
                active_guid,
                context,
                unlocked_tracker,
                track_flights,
            )
            hydrated_guid = active_guid
        _sync_context_from_snapshot(context, snap)

        # 2. Decide next campaign action from fresh snapshot.
        cur_hub = current_flight_hub_fn() if current_flight_hub_fn is not None else None
        confirmed_hub_key: str | None = None
        confirmed_flight_hub_key: str | None = None
        if cur_hub is None and last_confirmed_hub is not None:
            if snap.get('zone_hash') == last_confirmed_hub[1]:
                confirmed_hub_key = last_confirmed_hub[0]
                try:
                    from .town_registry import get_town_hub as _get_town_hub
                    _hub_spec = _get_town_hub(confirmed_hub_key)
                    if _hub_spec is not None and _hub_spec.flight_master_key:
                        confirmed_flight_hub_key = str(_hub_spec.flight_master_key)
                except KeyError:
                    pass
            else:
                last_confirmed_hub = None
        eff_cur_hub = cur_hub or confirmed_flight_hub_key
        dec = plan_next_campaign_action(
            snap,
            config,
            last_trained_level=context.last_trained_level,
            last_mail_level=context.last_mail_level,
            unlocked_flights=(unlocked_tracker if track_flights else None),
            current_flight_hub_key=eff_cur_hub,
            at_hub_key=confirmed_hub_key,
            hearth_hub_key=getattr(context, 'hearthstone_hub_key', None),
            hearth_ready=(bool(snap['hearth_ready']) if 'hearth_ready' in snap else None),
        )
        last_dec = dec

        if dec.action == 'complete':
            history.append(dict(step=step_idx, action=dec.action, reason=dec.reason, hub=dec.target_hub_key))
            term = (
                TerminalState.LOGOUT_CONFIRMED
                if snap.get('on_selection_screen')
                else TerminalState.TASK_COMPLETED
            )
            return _finish(
                ok=True,
                reason=dec.reason,
                steps=step_idx,
                terminal_state=term,
                snap_for_save=snap,
                dec_for_save=dec,
            )

        if dec.action == 'blocked':
            history.append(dict(step=step_idx, action=dec.action, reason=dec.reason, hub=dec.target_hub_key))
            return _finish(
                ok=False,
                reason=dec.reason,
                steps=step_idx,
                terminal_state=TerminalState.BLOCKED,
                snap_for_save=snap,
                dec_for_save=dec,
            )

        # 3. Execute chosen action.
        if dec.action == 'town_service':
            # Fix P0-1 gap: if character is currently in the field (not at target hub) and
            # a return-to-hub / transit / travel handler is supplied, return to hub FIRST!
            has_rth_executor = (
                return_to_hub_fn is not None
                or (bool(tr_handlers) and dec.transit_plan is not None)
                or travel_fn is not None
            )
            if dec.return_to_hub_required and has_rth_executor:
                rth_entry: dict[str, Any] = dict(
                    step=step_idx,
                    action='return_to_hub',
                    reason=f'return_to_hub:{dec.target_hub_key}',
                    hub=dec.target_hub_key,
                )
                history.append(rth_entry)
                if return_to_hub_fn is not None:
                    rth_res = return_to_hub_fn(dec, context)
                elif tr_handlers and dec.transit_plan is not None:
                    rth_res = execute_transit_plan(
                        dec.transit_plan,
                        tr_handlers,
                        read_state_fn=read_state_fn,
                        combat_guard_fn=e_handlers.get('combat_guard_fn'),
                    )
                else:
                    assert travel_fn is not None
                    rth_res = travel_fn(dec, context)

                rth_entry['result'] = rth_res
                rth_ok, rth_status, rth_degraded, rth_terminal, rth_reason = _inspect_step_result(
                    rth_res,
                    'return_to_hub',
                )
                rth_entry['receipt_status'] = rth_status
                if rth_degraded:
                    rth_entry['degraded_subchecks'] = list(rth_degraded)
                    _record_degraded('return_to_hub', rth_degraded)

                if not rth_ok:
                    if rth_terminal == TerminalState.RECOVERY_REQUIRED:
                        if progress_store is not None and active_guid is not None and 'dead' in rth_reason:
                            progress_store.record_death(
                                active_guid,
                                reason=rth_reason,
                                zone_hash=context.zone_hash,
                                auto_save=bool(progress_store.path is not None),
                            )
                        return _finish(
                            ok=False,
                            reason=rth_reason,
                            steps=step_idx,
                            terminal_state=TerminalState.RECOVERY_REQUIRED,
                            snap_for_save=snap,
                            dec_for_save=dec,
                        )
                    if _is_non_retryable_failure(rth_reason):
                        return _finish(
                            ok=False,
                            reason=rth_reason,
                            steps=step_idx,
                            terminal_state=TerminalState.BLOCKED,
                            snap_for_save=snap,
                            dec_for_save=dec,
                        )
                    consecutive_failures += 1
                    last_failure_reason = rth_reason
                    if consecutive_failures >= failure_limit:
                        return _finish(
                            ok=False,
                            reason=rth_reason,
                            steps=step_idx,
                            terminal_state=TerminalState.BLOCKED,
                            snap_for_save=snap,
                            dec_for_save=dec,
                        )
                    continue

                consecutive_failures = 0
                snap = read_state_fn() or snap
                last_snap = dict(snap)
                _sync_context_from_snapshot(context, snap)
                _persist_progress(
                    progress_store,
                    active_guid,
                    context,
                    snap=snap,
                    dec=dec,
                    unlocked_tracker=unlocked_tracker,
                )

            town_entry: dict[str, Any] = dict(
                step=step_idx,
                action=dec.action,
                reason=dec.reason,
                hub=dec.target_hub_key,
            )
            history.append(town_entry)
            res = run_town_visit(
                dec.town_plan or {},
                t_handlers,
                unlocked_flights=unlocked_tracker,
            )
            town_entry['result'] = res
            t_ok, t_status, t_degraded, t_terminal, t_reason = _inspect_step_result(res, 'town_service')
            town_entry['receipt_status'] = t_status
            if t_degraded:
                town_entry['degraded_subchecks'] = list(t_degraded)
                _record_degraded('town_service', t_degraded)

            if not t_ok:
                if t_terminal == TerminalState.RECOVERY_REQUIRED:
                    return _finish(
                        ok=False,
                        reason=t_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.RECOVERY_REQUIRED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                if _is_non_retryable_failure(t_reason):
                    return _finish(
                        ok=False,
                        reason=t_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                consecutive_failures += 1
                last_failure_reason = t_reason
                if consecutive_failures >= failure_limit:
                    return _finish(
                        ok=False,
                        reason=t_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                continue

            completed_steps = res.get('completed') or ()
            degraded_names = {
                str(d.get('name') or '')
                for d in (t_degraded or ())
                if isinstance(d, Mapping)
            }
            clean_completed = [s for s in completed_steps if str(s) not in degraded_names]
            if t_status == 'degraded' and not clean_completed:
                # Guard against infinite degraded town_service loops (e.g. non-required vendor
                # failing repeatedly while bags stay above threshold).
                consecutive_failures += 1
                last_failure_reason = f'town_service_degraded_no_progress:{t_reason}'
                if consecutive_failures >= failure_limit:
                    return _finish(
                        ok=False,
                        reason=last_failure_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                continue

            consecutive_failures = 0
            if 'train_mage' in completed_steps:
                context.last_trained_level = int(snap.get('level', 0) or 0)
            if 'mailbox_loot_equip' in completed_steps:
                mail_step = next(
                    (s for s in (dec.town_plan or {}).get('steps', ()) if s.get('step') == 'mailbox_loot_equip'),
                    None,
                )
                if mail_step and mail_step.get('mail_milestone_level') is not None:
                    context.last_mail_level = int(mail_step['mail_milestone_level'])
                else:
                    context.last_mail_level = int(snap.get('level', 0) or 0)
            if 'unlock_flight' in completed_steps:
                fm_step = next(
                    (s for s in (dec.town_plan or {}).get('steps', ()) if s.get('step') == 'unlock_flight'),
                    None,
                )
                if fm_step and fm_step.get('flight_master_key'):
                    if isinstance(unlocked_tracker, FlightUnlockTracker):
                        unlocked_tracker.mark_unlocked(fm_step['flight_master_key'])
                    elif isinstance(unlocked_tracker, set):
                        unlocked_tracker.add(fm_step['flight_master_key'])
            if 'bind_hearthstone' in completed_steps and dec.target_hub_key:
                setattr(context, 'hearthstone_hub_key', str(dec.target_hub_key))

            post_town_snap = read_state_fn() or snap
            last_snap = dict(post_town_snap)
            if dec.target_hub_key:
                last_confirmed_hub = (str(dec.target_hub_key), post_town_snap.get('zone_hash'))
            _sync_context_from_snapshot(context, post_town_snap)
            _persist_progress(
                progress_store,
                active_guid,
                context,
                snap=post_town_snap,
                dec=dec,
                unlocked_tracker=unlocked_tracker,
            )
            continue

        if dec.action == 'travel_to_zone':
            travel_entry: dict[str, Any] = dict(
                step=step_idx,
                action=dec.action,
                reason=dec.reason,
                hub=dec.target_hub_key,
            )
            history.append(travel_entry)
            if tr_handlers and dec.transit_plan is not None and dec.transit_plan.ok:
                res = execute_transit_plan(
                    dec.transit_plan,
                    tr_handlers,
                    read_state_fn=read_state_fn,
                    combat_guard_fn=e_handlers.get('combat_guard_fn'),
                )
            elif dec.flight_plan and dec.flight_plan.get('ok') and f_handlers.get('fly_fn') is not None:
                res = execute_flight_plan(
                    dec.flight_plan,
                    unlock_fn=f_handlers.get('unlock_fn'),
                    fly_fn=f_handlers['fly_fn'],
                    approach_fn=f_handlers.get('approach_fn'),
                )
            elif travel_fn is not None:
                res = travel_fn(dec, context)
            else:
                return _finish(
                    ok=False,
                    reason='missing_travel_handler',
                    steps=step_idx,
                    terminal_state=TerminalState.BLOCKED,
                    snap_for_save=snap,
                    dec_for_save=dec,
                )

            travel_entry['result'] = res
            tr_ok, tr_status, tr_degraded, tr_terminal, tr_reason = _inspect_step_result(res, 'travel_to_zone')
            travel_entry['receipt_status'] = tr_status
            if tr_degraded:
                travel_entry['degraded_subchecks'] = list(tr_degraded)
                _record_degraded('travel_to_zone', tr_degraded)

            if not tr_ok:
                if tr_terminal == TerminalState.RECOVERY_REQUIRED:
                    if progress_store is not None and active_guid is not None and 'dead' in tr_reason:
                        progress_store.record_death(
                            active_guid,
                            reason=tr_reason,
                            zone_hash=context.zone_hash,
                            auto_save=bool(progress_store.path is not None),
                        )
                    return _finish(
                        ok=False,
                        reason=tr_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.RECOVERY_REQUIRED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                if _is_non_retryable_failure(tr_reason):
                    return _finish(
                        ok=False,
                        reason=tr_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                consecutive_failures += 1
                last_failure_reason = tr_reason
                if consecutive_failures >= failure_limit:
                    return _finish(
                        ok=False,
                        reason=tr_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                continue

            consecutive_failures = 0
            post_travel_snap = read_state_fn() or snap
            last_snap = dict(post_travel_snap)
            if dec.target_hub_key:
                last_confirmed_hub = (str(dec.target_hub_key), post_travel_snap.get('zone_hash'))
            _sync_context_from_snapshot(context, post_travel_snap)
            _persist_progress(
                progress_store,
                active_guid,
                context,
                snap=post_travel_snap,
                dec=dec,
                unlocked_tracker=unlocked_tracker,
            )
            continue

        if dec.action == 'grind':
            last_confirmed_hub = None
            grind_entry: dict[str, Any] = dict(
                step=step_idx,
                action=dec.action,
                reason=dec.reason,
                hub=dec.target_hub_key,
            )
            history.append(grind_entry)
            if grind_fn is None:
                return _finish(
                    ok=False,
                    reason='missing_grind_handler',
                    steps=step_idx,
                    terminal_state=TerminalState.BLOCKED,
                    snap_for_save=snap,
                    dec_for_save=dec,
                )
            res = grind_fn(dec, context)
            grind_entry['result'] = res
            g_ok, g_status, g_degraded, g_terminal, g_reason = _inspect_step_result(res, 'grind')
            grind_entry['receipt_status'] = g_status
            if g_degraded:
                grind_entry['degraded_subchecks'] = list(g_degraded)
                _record_degraded('grind', g_degraded)

            if not g_ok:
                if g_terminal == TerminalState.RECOVERY_REQUIRED:
                    if progress_store is not None and active_guid is not None and 'dead' in g_reason:
                        progress_store.record_death(
                            active_guid,
                            reason=g_reason,
                            zone_hash=context.zone_hash,
                            auto_save=bool(progress_store.path is not None),
                        )
                    return _finish(
                        ok=False,
                        reason=g_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.RECOVERY_REQUIRED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                if _is_non_retryable_failure(g_reason):
                    return _finish(
                        ok=False,
                        reason=g_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                consecutive_failures += 1
                last_failure_reason = g_reason
                if consecutive_failures >= failure_limit:
                    return _finish(
                        ok=False,
                        reason=g_reason,
                        steps=step_idx,
                        terminal_state=TerminalState.BLOCKED,
                        snap_for_save=snap,
                        dec_for_save=dec,
                    )
                continue

            consecutive_failures = 0
            post_grind_snap = read_state_fn() or snap
            last_snap = dict(post_grind_snap)
            _sync_context_from_snapshot(context, post_grind_snap)
            _persist_progress(
                progress_store,
                active_guid,
                context,
                snap=post_grind_snap,
                dec=dec,
                unlocked_tracker=unlocked_tracker,
            )
            continue

    if consecutive_failures > 0:
        return _finish(
            ok=False,
            reason=last_failure_reason or 'max_steps_reached_after_failure',
            steps=max_steps,
            terminal_state=TerminalState.BLOCKED,
        )

    return _finish(
        ok=True,
        reason='max_steps_reached',
        steps=max_steps,
        terminal_state=_bounded_stop_terminal_state(last_snap),
    )
