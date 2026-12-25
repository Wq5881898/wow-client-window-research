"""Stage R4-F: Declarative 1-60 Alliance Campaign orchestrator.

Composes the refactored registries and pure executors without duplicating any
combat, navigation, flight, or town logic:
- `zone_registry.next_zone_for_level` (Stage R3)
- `town_registry.find_town_hub_for_zone` (Stage R4-A)
- `town_service.should_visit_town` / `build_town_visit_plan` (Stage R4-D)
- `travel.flight_graph.plan_flight` (Stage R4-C)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .town_registry import find_town_hub_for_zone
from .town_service import (
    TownServiceTriggerPolicy,
    build_town_visit_plan,
    should_visit_town,
)
from .travel.flight_graph import plan_flight
from .zone_registry import ZoneSpec, next_zone_for_level


@dataclass(frozen=True)
class CampaignConfig:
    """Top-level leveling campaign settings."""
    target_level: int = 60
    town_policy: TownServiceTriggerPolicy = TownServiceTriggerPolicy()
    logout_on_target_level: bool = True


@dataclass(frozen=True)
class CampaignDecision:
    """Next high-level action chosen by the Campaign state machine."""
    action: str  # 'complete' | 'town_service' | 'travel_to_zone' | 'grind' | 'blocked'
    reason: str
    target_zone: ZoneSpec | None = None
    target_hub_key: str | None = None
    town_plan: dict | None = None
    flight_plan: dict | None = None
    field_profile: str | None = None


def plan_next_campaign_action(
    snapshot: dict,
    cfg: CampaignConfig | None = None,
    *,
    last_trained_level: int | None = None,
    last_mail_level: int | None = None,
    unlocked_flights: set[str] | frozenset[str] | None = None,
    current_flight_hub_key: str | None = None,
) -> CampaignDecision:
    """Decide the single next campaign step from a fresh player snapshot.

    Priority:
      1. Target level reached -> `'complete'` (never silently keep grinding past explicit cap).
      2. Zone unresolved -> `'blocked'`.
      3. Town service needed (bags/durability/even-level train) -> `'town_service'`.
      4. Currently outside target zone -> `'travel_to_zone'` (attaching flight plan when hubs known).
      5. Otherwise -> `'grind'` using the zone's `field_profile` (if modernized) or `'legacy'`.
    """
    config = cfg or CampaignConfig()
    level = int(snapshot.get('level', 0) or 0)

    if level >= int(config.target_level):
        return CampaignDecision(
            action='complete',
            reason=f'target_level_reached:{level}',
        )

    target_zone = next_zone_for_level(level)
    if target_zone is None:
        return CampaignDecision(
            action='blocked',
            reason=f'no_zone_for_level:{level}',
        )

    cur_zone_hash = snapshot.get('zone_hash')
    hub = find_town_hub_for_zone(cur_zone_hash) if cur_zone_hash is not None else None
    if hub is None:
        hub = find_town_hub_for_zone(target_zone.zone_hash)

    # Check if town maintenance (sell/repair/train/mail-gear) is required before grinding more.
    service = should_visit_town(
        snapshot,
        config.town_policy,
        last_trained_level=last_trained_level,
        last_mail_level=last_mail_level,
    )
    if service['visit_needed']:
        # Prefer hub with trainer (and mailbox when a mail-gear milestone is due).
        chosen_hub = hub
        cur_map_id = chosen_hub.map_id if chosen_hub is not None else target_zone.map_id
        if service['needs_train'] and (chosen_hub is None or not chosen_hub.trainer_keys):
            if cur_map_id == 1:
                preferred_key = 'dustwallow'
            elif service['needs_mailbox']:
                preferred_key = 'stormwind'
            else:
                preferred_key = 'ironforge'
            alt = find_town_hub_for_zone(preferred_key)
            if alt is not None:
                chosen_hub = alt
        if service['needs_mailbox'] and (chosen_hub is None or not chosen_hub.mailbox_key):
            if cur_map_id == 0:
                alt = find_town_hub_for_zone('stormwind')
                if alt is not None:
                    chosen_hub = alt
            elif not service['needs_train']:
                alt = find_town_hub_for_zone('tanaris')
                if alt is not None:
                    chosen_hub = alt
        if chosen_hub is None:
            return CampaignDecision(
                action='blocked',
                reason='no_town_hub_for_service',
                target_zone=target_zone,
            )
        tplan = build_town_visit_plan(
            chosen_hub.key,
            needs_unlock_flight=bool(chosen_hub.flight_master_key),
            needs_sell=service['needs_sell'],
            needs_repair=service['needs_repair'],
            needs_train=service['needs_train'],
            needs_mailbox=service['needs_mailbox'],
            mail_milestone_level=service.get('mail_milestone_level'),
        )
        return CampaignDecision(
            action='town_service',
            reason=','.join(service['reasons']),
            target_zone=target_zone,
            target_hub_key=chosen_hub.key,
            town_plan=tplan,
        )

    # Travel if character is in a different zone than the target leveling band.
    if cur_zone_hash is not None and int(cur_zone_hash) != int(target_zone.zone_hash):
        target_hub = find_town_hub_for_zone(target_zone.zone_hash)
        fplan = None
        if (
            current_flight_hub_key
            and target_hub is not None
            and target_hub.flight_master_key
        ):
            fplan = plan_flight(
                current_flight_hub_key,
                target_hub.flight_master_key,
                unlocked_keys=unlocked_flights,
            )
        return CampaignDecision(
            action='travel_to_zone',
            reason=f'zone_mismatch:{cur_zone_hash}->{target_zone.zone_hash}',
            target_zone=target_zone,
            target_hub_key=target_hub.key if target_hub is not None else None,
            flight_plan=fplan,
        )

    return CampaignDecision(
        action='grind',
        reason=f'in_target_zone:{target_zone.key}',
        target_zone=target_zone,
        target_hub_key=hub.key if hub is not None else None,
        field_profile=target_zone.field_profile,
    )


def run_campaign_step(
    snapshot: dict,
    handlers: dict[str, Callable[[CampaignDecision], dict | bool]],
    cfg: CampaignConfig | None = None,
    **kwargs,
) -> dict:
    """Plan and dispatch a single campaign decision to the registered handler."""
    decision = plan_next_campaign_action(snapshot, cfg, **kwargs)
    if decision.action in ('complete', 'blocked'):
        return dict(
            ok=(decision.action == 'complete'),
            decision=decision,
            result=None,
        )
    fn = handlers.get(decision.action)
    if fn is None:
        return dict(
            ok=False,
            decision=decision,
            result=None,
            error=f'missing_handler:{decision.action}',
        )
    res = fn(decision)
    ok = res is True or (isinstance(res, dict) and bool(res.get('ok', False)))
    return dict(ok=ok, decision=decision, result=res)
