"""Stage R4-F: Declarative 1-60 Alliance Campaign orchestrator.

Composes the refactored registries and pure executors without duplicating any
combat, navigation, flight, or town logic:
- `zone_registry.next_zone_for_level` / `get_zone_spec` (Stage R3)
- `town_registry.find_town_hub_for_zone` (Stage R4-A)
- `town_service.should_visit_town` / `build_town_visit_plan` / HR-026 flight unlock gate (Stage R4-D)
- `travel.flight_graph.plan_flight` (Stage R4-C)
- HR-025: Zone transition & even-level spell-training alignment rule
- HR-026: Mandatory #1 local Flight Master unlock on every new zone / town
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from .town_registry import find_town_hub_for_zone
from .town_service import (
    FlightUnlockTracker,
    TownServiceTriggerPolicy,
    build_flight_unlock_first_plan,
    build_town_visit_plan,
    check_mandatory_flight_unlock,
    should_visit_town,
)
from .travel.flight_graph import plan_flight
from .zone_registry import ZoneSpec, get_zone_spec, next_zone_for_level


HUMAN_MAGE_DUSKWOOD_BANDS: tuple[dict, ...] = (
    {
        'level_min': 18,
        'level_max': 20,
        'mob_levels': (18, 21),
        'field_profile': 'duskwood-18-21',
        'route_file': 'duskwood_18_21_v1.json',
        'note': '暮色森林北岸 18-21 纯近战狼/蜘蛛带（可衔接至 Lv21）',
    },
    {
        'level_min': 21,
        'level_max': 23,
        'mob_levels': (19, 22),
        'field_profile': 'duskwood-21-25',
        'route_file': 'duskwood_21_25_v1.json',
        'note': '暮色森林中西 19-22/21-25 怪区（可刷至 Lv23-24）',
    },
    {
        'level_min': 24,
        'level_max': 26,
        'mob_levels': (24, 26),
        'field_profile': 'duskwood-28-30',
        'route_file': 'duskwood_28_30_v1.json',
        'note': '实测 1.88-2.04 KPM / 16.4k XP/h / 0 死（可刷至 Lv26）',
    },
    {
        'level_min': 27,
        'level_max': 27,
        'mob_levels': (25, 28),
        'field_profile': 'duskwood-28-30',
        'route_file': 'duskwood_28_30_v1.json',
        'note': 'Lv26-28 衔接段（暂复用已验 duskwood-28-30 / duskwood-28-29；后续按需补独立 25-28 环）',
    },
    {
        'level_min': 28,
        'level_max': 30,
        'mob_levels': (28, 29),
        'field_profile': 'duskwood-28-29',
        'route_file': 'duskwood_28_29_v1.json',
        'note': '实测 5.4h 642 杀 1.98 KPM / 18.5k XP/h / 0 死（可刷至 Lv30）',
    },
)


def resolve_duskwood_field_profile(level: int) -> str:
    """Resolve the verified Human Frost Mage Duskwood field profile for `level` (Lv18-30)."""
    lv = int(level)
    for band in HUMAN_MAGE_DUSKWOOD_BANDS:
        if int(band['level_min']) <= lv <= int(band['level_max']):
            return str(band['field_profile'])
    return 'duskwood-18-21' if lv < 18 else 'duskwood-28-29'


def build_lv30_darkshire_to_nesingwary_plan() -> dict:
    """Return the canonical Lv30 transition chain: Stormwind -> Darkshire -> Rebel Camp -> Nesingwary."""
    return {
        'milestone_level': 30,
        'from_zone': 'duskwood',
        'to_zone': 'stranglethorn',
        'steps': (
            {'step': 'train_and_mail_stormwind', 'hub_key': 'stormwind', 'level': 30},
            {'step': 'fly', 'from_node': 'stormwind', 'to_node': 'darkshire', 'dest_name': 'Darkshire, Duskwood'},
            {'step': 'walk_route', 'route': 'darkshire-rebel-camp', 'cross_zone': ('duskwood', 'stranglethorn')},
            {'step': 'unlock_flight', 'flight_master_key': 'rebel_camp', 'npc_name': 'Nizzle', 'mandatory': True, 'hr': 'HR-026'},
            {'step': 'walk_route', 'route': 'rebel-camp-nesingwary', 'includes_swim': True, 'hr': 'HR-031'},
        ),
    }


@dataclass(frozen=True)
class CampaignConfig:
    """Top-level leveling campaign settings."""
    target_level: int = 60
    town_policy: TownServiceTriggerPolicy = TownServiceTriggerPolicy()
    logout_on_target_level: bool = True
    align_zone_transition_to_even_level: bool = True
    prefer_duskwood_20_30: bool = True


def _resolve_target_zone_for_campaign(level: int, config: CampaignConfig) -> ZoneSpec | None:
    """Choose the target leveling zone, applying the Human Alliance Lv20-30 Duskwood mainline."""
    lv = int(level)
    if config.prefer_duskwood_20_30:
        if 20 <= lv <= 29:
            return get_zone_spec('duskwood')
        if lv == 30:
            return get_zone_spec('stranglethorn')
    return next_zone_for_level(lv)


def _resolve_field_profile_for_zone(zone_spec: ZoneSpec, level: int) -> str | None:
    """Resolve the level-appropriate field profile for `zone_spec`."""
    if zone_spec.key == 'duskwood':
        return resolve_duskwood_field_profile(level)
    return zone_spec.field_profile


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


def evaluate_zone_transition_alignment(
    *,
    level: int,
    current_zone: ZoneSpec | None,
    target_zone: ZoneSpec,
    target_level: int = 60,
    current_zone_viable_mobs: int | bool | None = None,
    current_zone_mob_levels: tuple[int, int] | None = None,
    enforce_even_level_alignment: bool = True,
) -> dict:
    """Enforce HR-025: never abandon a viable grinding zone right before an even training level.

    Example: leaving Duskwood at Lv23 (77% XP) right before Lv24 forces an immediate
    extra town trip in the new distant region (Wetlands). Instead, finish Lv24 in
    Duskwood first (then train Lv24 spells before traveling), UNLESS the current zone
    has zero viable mobs in the `±2` level band.
    """
    lv = int(level)
    if not enforce_even_level_alignment:
        return dict(allow_transition=True, defer_to_level=None, reason='alignment_disabled')
    if current_zone is None or int(current_zone.zone_hash) == int(target_zone.zone_hash):
        return dict(allow_transition=True, defer_to_level=None, reason='same_or_unknown_zone')

    # Check whether the current zone still has viable mobs in the ±2 band.
    if current_zone_viable_mobs is not None:
        viable_flag = bool(current_zone_viable_mobs) if isinstance(current_zone_viable_mobs, bool) else (int(current_zone_viable_mobs) > 0)
        if not viable_flag:
            return dict(
                allow_transition=True,
                defer_to_level=None,
                reason='zero_viable_mobs_in_current_zone',
            )

    if current_zone_mob_levels is not None:
        lo, hi = int(current_zone_mob_levels[0]), int(current_zone_mob_levels[1])
        # Viable ±2 band overlap: [lo, hi] intersects [lv - 2, lv + 2].
        if hi < lv - 2 or lo > lv + 2:
            return dict(
                allow_transition=True,
                defer_to_level=None,
                reason='current_zone_mob_band_exhausted',
            )
    elif not (int(current_zone.level_min) <= lv <= int(current_zone.level_max)):
        return dict(
            allow_transition=True,
            defer_to_level=None,
            reason='outside_current_zone_level_range',
        )

    # Current zone is viable: if we are on an odd level immediately preceding an even
    # spell-training milestone, finish the even level here before relocating.
    if lv >= 1 and lv % 2 == 1:
        next_even = lv + 1
        if next_even <= int(target_level):
            return dict(
                allow_transition=False,
                defer_to_level=next_even,
                reason=f'hr025_finish_even_level_before_transition:{current_zone.key}->{target_zone.key}:lv{lv}->{next_even}',
            )

    return dict(allow_transition=True, defer_to_level=None, reason='even_level_aligned')


def _resolve_zone_spec_safe(zone_hash) -> ZoneSpec | None:
    if zone_hash is None:
        return None
    try:
        return get_zone_spec(int(zone_hash))
    except KeyError:
        return None


def plan_next_campaign_action(
    snapshot: dict,
    cfg: CampaignConfig | None = None,
    *,
    last_trained_level: int | None = None,
    last_mail_level: int | None = None,
    unlocked_flights: FlightUnlockTracker | set[str] | frozenset[str] | Iterable[str] | None = None,
    current_flight_hub_key: str | None = None,
    current_zone_viable_mobs: int | bool | None = None,
    current_zone_mob_levels: tuple[int, int] | None = None,
) -> CampaignDecision:
    """Decide the single next campaign step from a fresh player snapshot.

    Priority:
      1. Target level reached -> `'complete'` (never silently keep grinding past explicit cap).
      2. Zone unresolved -> `'blocked'`.
      3. HR-026 Mandatory #1 Flight Master Unlock: when entering any new zone/town whose
         local Flight Master (`FLIGHT_MASTER_PROFILES`) is not yet unlocked (when unlock
         state is tracked), unlock it FIRST before grinding, vendoring, or moving on.
      4. Town service needed (bags/durability/even-level train/mail) -> `'town_service'`.
      5. Currently outside target zone -> HR-025 even-level alignment check:
         defer transition and keep grinding current zone if it is still viable and an odd
         level precedes an even spell-training level; otherwise `'travel_to_zone'`.
      6. Otherwise -> `'grind'` using the zone's `field_profile` (if modernized) or `'legacy'`.
    """
    config = cfg or CampaignConfig()
    level = int(snapshot.get('level', 0) or 0)

    if level >= int(config.target_level):
        return CampaignDecision(
            action='complete',
            reason=f'target_level_reached:{level}',
        )

    target_zone = _resolve_target_zone_for_campaign(level, config)
    if target_zone is None:
        return CampaignDecision(
            action='blocked',
            reason=f'no_zone_for_level:{level}',
        )

    cur_zone_hash = snapshot.get('zone_hash')
    cur_zone = _resolve_zone_spec_safe(cur_zone_hash)
    local_hub = find_town_hub_for_zone(cur_zone_hash) if cur_zone_hash is not None else None
    hub = local_hub if local_hub is not None else find_town_hub_for_zone(target_zone.zone_hash)

    effective_unlocked = unlocked_flights
    if effective_unlocked is None and snapshot.get('unlocked_flights') is not None:
        effective_unlocked = snapshot.get('unlocked_flights')

    # Pre-evaluate HR-025 zone transition alignment so we know whether a zone change is
    # actually imminent (which enables piggyback training at even levels like Lv24).
    zone_mismatch = cur_zone_hash is not None and int(cur_zone_hash) != int(target_zone.zone_hash)
    eff_viable_mobs = (
        current_zone_viable_mobs
        if current_zone_viable_mobs is not None
        else snapshot.get('current_zone_viable_mobs')
    )
    eff_mob_levels = (
        current_zone_mob_levels
        if current_zone_mob_levels is not None
        else snapshot.get('current_zone_mob_levels')
    )
    transition_alignment = (
        evaluate_zone_transition_alignment(
            level=level,
            current_zone=cur_zone,
            target_zone=target_zone,
            target_level=config.target_level,
            current_zone_viable_mobs=eff_viable_mobs,
            current_zone_mob_levels=eff_mob_levels,
            enforce_even_level_alignment=config.align_zone_transition_to_even_level,
        )
        if zone_mismatch
        else dict(allow_transition=False, defer_to_level=None, reason='same_zone')
    )
    zone_transition_ready = bool(zone_mismatch and transition_alignment['allow_transition'])

    # HR-026: Check whether the current zone/town has an unlocked local Flight Master.
    fm_gate = (
        check_mandatory_flight_unlock(cur_zone_hash, effective_unlocked)
        if (effective_unlocked is not None and cur_zone_hash is not None)
        else dict(unlock_required=False, flight_master_key=None, spec=None, reason='untracked')
    )

    # Check if town maintenance (sell/repair/train/mail-gear) is required before grinding more.
    service = should_visit_town(
        snapshot,
        config.town_policy,
        last_trained_level=last_trained_level,
        last_mail_level=last_mail_level,
        zone_transition=zone_transition_ready,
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

        # HR-026: If the local zone's Flight Master is still locked AND town service would
        # leave to a different hub, unlock the local Flight Master FIRST before departing!
        if fm_gate['unlock_required'] and (
            chosen_hub is None or chosen_hub.flight_master_key != fm_gate['flight_master_key']
        ):
            unlock_hub_key = local_hub.key if local_hub is not None else fm_gate['flight_master_key']
            return CampaignDecision(
                action='town_service',
                reason=fm_gate['reason'],
                target_zone=target_zone,
                target_hub_key=unlock_hub_key,
                town_plan=build_flight_unlock_first_plan(unlock_hub_key),
            )

        if chosen_hub is None:
            return CampaignDecision(
                action='blocked',
                reason='no_town_hub_for_service',
                target_zone=target_zone,
            )
        tplan = build_town_visit_plan(
            chosen_hub.key,
            needs_unlock_flight=bool(chosen_hub.flight_master_key),
            unlocked_flights=effective_unlocked,
            needs_sell=service['needs_sell'],
            needs_repair=service['needs_repair'],
            needs_train=service['needs_train'],
            needs_mailbox=service['needs_mailbox'],
            mail_milestone_level=service.get('mail_milestone_level'),
        )
        reasons = list(service['reasons'])
        if fm_gate['unlock_required']:
            reasons.insert(0, fm_gate['reason'])
        return CampaignDecision(
            action='town_service',
            reason=','.join(reasons),
            target_zone=target_zone,
            target_hub_key=chosen_hub.key,
            town_plan=tplan,
        )

    # HR-026: No other town service needed, yet local Flight Master is NOT unlocked ->
    # unlocking the local Flight Master is the #1 mandatory first step before grinding or moving on!
    if fm_gate['unlock_required']:
        unlock_hub_key = local_hub.key if local_hub is not None else fm_gate['flight_master_key']
        return CampaignDecision(
            action='town_service',
            reason=fm_gate['reason'],
            target_zone=target_zone,
            target_hub_key=unlock_hub_key,
            town_plan=build_flight_unlock_first_plan(unlock_hub_key),
        )

    # Travel if character is in a different zone than the target leveling band.
    if zone_mismatch:
        # HR-025: Defer zone transition when current zone is still viable right before an even level.
        if not transition_alignment['allow_transition'] and cur_zone is not None:
            return CampaignDecision(
                action='grind',
                reason=transition_alignment['reason'],
                target_zone=cur_zone,
                target_hub_key=local_hub.key if local_hub is not None else None,
                field_profile=_resolve_field_profile_for_zone(cur_zone, level),
            )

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
                unlocked_keys=effective_unlocked,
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
        field_profile=_resolve_field_profile_for_zone(target_zone, level),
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
