"""Unified Campaign execution loop tying together R1-R4 modules:

- `run_context.py`: `RunContext`, `recover_or_enter`, `handle_popup_deadlock` (HR-011)
- `campaign.py`: `CampaignConfig`, `plan_next_campaign_action`
- `town_service.py`: `run_town_visit`
- `travel.flight_graph`: `execute_flight_plan`
- `travel.overland`: `run_overland_transit`

100% pure/mockable so both unit tests and live CLI adapters share one state machine.
"""
from __future__ import annotations

import time
from typing import Callable

from .campaign import CampaignConfig, CampaignDecision, plan_next_campaign_action
from .run_context import RunContext, handle_popup_deadlock, recover_or_enter
from .town_service import FlightUnlockTracker, run_town_visit
from .travel.flight_graph import execute_flight_plan


def run_campaign_loop(
    read_state_fn: Callable[[], dict | None],
    *,
    cfg: CampaignConfig | None = None,
    ctx: RunContext | None = None,
    entry_handlers: dict | None = None,
    town_handlers: dict | None = None,
    grind_fn: Callable[[CampaignDecision, RunContext], dict | bool] | None = None,
    travel_fn: Callable[[CampaignDecision, RunContext], dict | bool] | None = None,
    flight_handlers: dict | None = None,
    unlocked_flights: FlightUnlockTracker | set[str] | None = None,
    current_flight_hub_fn: Callable[[], str | None] | None = None,
    max_steps: int = 20,
    budget_s: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Execute bounded 1-60 campaign steps with unified entry gating & RunContext handoff."""
    config = cfg or CampaignConfig()
    context = ctx if ctx is not None else RunContext()
    e_handlers = entry_handlers or {}
    t_handlers = town_handlers or {}
    f_handlers = flight_handlers or {}
    track_flights = unlocked_flights is not None
    if isinstance(unlocked_flights, FlightUnlockTracker):
        unlocked_tracker: FlightUnlockTracker | set[str] | None = unlocked_flights
    elif unlocked_flights is not None:
        unlocked_tracker = set(unlocked_flights)
    else:
        unlocked_tracker = None
    start_t = clock()
    history: list[dict] = []

    for step_idx in range(1, max(1, int(max_steps)) + 1):
        if budget_s is not None and (clock() - start_t) >= float(budget_s):
            return dict(
                ok=True,
                reason='budget_exhausted',
                steps=step_idx - 1,
                history=tuple(history),
                ctx=context,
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
                    return dict(
                        ok=False,
                        reason='popup_deadlock_unresolved',
                        steps=step_idx,
                        history=tuple(history),
                        ctx=context,
                    )
                continue
            history.append(dict(step=step_idx, stage='entry_gate', result=gate))
            return dict(
                ok=False,
                reason=gate.get('reason') or 'entry_gate_failed',
                steps=step_idx,
                history=tuple(history),
                ctx=context,
            )

        snap = read_state_fn() or {}
        if snap.get('zone_hash') is not None:
            context.zone_hash = int(snap['zone_hash'])

        # 2. Decide next campaign action from fresh snapshot.
        cur_hub = current_flight_hub_fn() if current_flight_hub_fn is not None else None
        dec = plan_next_campaign_action(
            snap,
            config,
            last_trained_level=context.last_trained_level,
            last_mail_level=context.last_mail_level,
            unlocked_flights=(unlocked_tracker if track_flights else None),
            current_flight_hub_key=cur_hub,
        )
        history.append(dict(step=step_idx, action=dec.action, reason=dec.reason, hub=dec.target_hub_key))

        if dec.action == 'complete':
            return dict(
                ok=True,
                reason=dec.reason,
                steps=step_idx,
                history=tuple(history),
                ctx=context,
            )

        if dec.action == 'blocked':
            return dict(
                ok=False,
                reason=dec.reason,
                steps=step_idx,
                history=tuple(history),
                ctx=context,
            )

        # 3. Execute chosen action.
        if dec.action == 'town_service':
            res = run_town_visit(
                dec.town_plan or {},
                t_handlers,
                unlocked_flights=unlocked_tracker,
            )
            history[-1]['result'] = res
            if not res.get('ok'):
                return dict(
                    ok=False,
                    reason=res.get('reason') or 'town_service_failed',
                    steps=step_idx,
                    history=tuple(history),
                    ctx=context,
                )
            if 'train_mage' in (res.get('completed') or ()):
                context.last_trained_level = int(snap.get('level', 0) or 0)
            if 'mailbox_loot_equip' in (res.get('completed') or ()):
                mail_step = next(
                    (s for s in (dec.town_plan or {}).get('steps', ()) if s.get('step') == 'mailbox_loot_equip'),
                    None,
                )
                if mail_step and mail_step.get('mail_milestone_level') is not None:
                    context.last_mail_level = int(mail_step['mail_milestone_level'])
                else:
                    context.last_mail_level = int(snap.get('level', 0) or 0)
            if 'unlock_flight' in (res.get('completed') or ()):
                fm_step = next(
                    (s for s in (dec.town_plan or {}).get('steps', ()) if s.get('step') == 'unlock_flight'),
                    None,
                )
                if fm_step and fm_step.get('flight_master_key'):
                    if isinstance(unlocked_tracker, FlightUnlockTracker):
                        unlocked_tracker.mark_unlocked(fm_step['flight_master_key'])
                    elif isinstance(unlocked_tracker, set):
                        unlocked_tracker.add(fm_step['flight_master_key'])
            continue

        if dec.action == 'travel_to_zone':
            if dec.flight_plan and dec.flight_plan.get('ok') and f_handlers.get('fly_fn') is not None:
                res = execute_flight_plan(
                    dec.flight_plan,
                    unlock_fn=f_handlers.get('unlock_fn'),
                    fly_fn=f_handlers['fly_fn'],
                    approach_fn=f_handlers.get('approach_fn'),
                )
            elif travel_fn is not None:
                res = travel_fn(dec, context)
            else:
                return dict(
                    ok=False,
                    reason='missing_travel_handler',
                    steps=step_idx,
                    history=tuple(history),
                    ctx=context,
                )
            history[-1]['result'] = res
            ok = res is True or (isinstance(res, dict) and bool(res.get('ok', False)))
            if not ok:
                return dict(
                    ok=False,
                    reason='travel_failed',
                    steps=step_idx,
                    history=tuple(history),
                    ctx=context,
                )
            continue

        if dec.action == 'grind':
            if grind_fn is None:
                return dict(
                    ok=False,
                    reason='missing_grind_handler',
                    steps=step_idx,
                    history=tuple(history),
                    ctx=context,
                )
            res = grind_fn(dec, context)
            history[-1]['result'] = res
            ok = res is True or (isinstance(res, dict) and bool(res.get('ok', False)))
            if not ok:
                return dict(
                    ok=False,
                    reason='grind_failed',
                    steps=step_idx,
                    history=tuple(history),
                    ctx=context,
                )
            continue

    return dict(
        ok=True,
        reason='max_steps_reached',
        steps=max_steps,
        history=tuple(history),
        ctx=context,
    )
