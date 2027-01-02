"""Stage R4-F + Phase 1A: Declarative 1-60 Alliance Campaign orchestrator.

Composes the refactored registries and pure executors without duplicating any
combat, navigation, flight, or town logic:
- `campaign_stages_v1.json`: single-file foreign-key SSOT stage index (Phase 1A / HR-033 Iron Law 1)
- `zone_registry.next_zone_for_level` / `get_zone_spec` (Stage R3)
- `town_registry.find_town_hub_for_zone` (Stage R4-A)
- `town_service.should_visit_town` / `build_town_visit_plan` / HR-026 flight unlock gate (Stage R4-D)
- `travel.flight_graph.plan_flight` (Stage R4-C)
- HR-025: Zone transition & even-level spell-training alignment rule
- HR-026: Mandatory #1 local Flight Master unlock on every new zone / town
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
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
from .travel.router import TransitPlan, plan_return_to_hub, plan_transit
from .zone_registry import ZoneSpec, get_zone_spec, next_zone_for_level


DEFAULT_CAMPAIGN_STAGES_PATH = Path(__file__).with_name('campaign_stages_v1.json')


@dataclass(frozen=True)
class CampaignStage:
    """Single foreign-key leveling stage from `campaign_stages_v1.json`."""
    stage_id: str
    level_min: int
    level_max: int
    zone_key: str
    field_profile: str | None
    status: str
    notes: str = ''
    hearth_hub: str | None = None


@dataclass(frozen=True)
class OptionalRidingMilestone:
    """Non-blocking riding skill milestone (skipped cleanly when gold is insufficient)."""
    level: int
    skill: str
    required: bool
    min_copper: int


@dataclass(frozen=True)
class CampaignStageIndex:
    """Loaded `campaign_stages_v1.json` SSOT index."""
    schema_version: int
    campaign_id: str
    stages: tuple[CampaignStage, ...]
    optional_riding_milestones: tuple[OptionalRidingMilestone, ...]


_STAGES_CACHE: CampaignStageIndex | None = None


def load_campaign_stages(
    path: Path | str | None = None,
    *,
    force_reload: bool = False,
) -> CampaignStageIndex:
    """Load (and cache for the default path) `campaign_stages_v1.json`."""
    global _STAGES_CACHE
    use_default = path is None
    if use_default and _STAGES_CACHE is not None and not force_reload:
        return _STAGES_CACHE
    target_path = DEFAULT_CAMPAIGN_STAGES_PATH if use_default else Path(path)
    raw = json.loads(target_path.read_text(encoding='utf-8'))
    schema_version = int(raw.get('schema_version', 0))
    if schema_version != 1:
        raise ValueError(f'unsupported campaign_stages schema_version: {raw.get("schema_version")!r}')
    campaign_id = str(raw.get('campaign_id') or '').strip()
    if not campaign_id:
        raise ValueError('campaign_stages_v1.json missing campaign_id')

    stages: list[CampaignStage] = []
    for item in raw.get('stages') or ():
        fp = item.get('field_profile')
        hh = item.get('hearth_hub')
        stages.append(CampaignStage(
            stage_id=str(item['stage_id']).strip(),
            level_min=int(item['level_min']),
            level_max=int(item['level_max']),
            zone_key=str(item['zone_key']).strip().lower(),
            field_profile=(str(fp).strip() if fp is not None else None),
            status=str(item.get('status') or 'verified').strip(),
            notes=str(item.get('notes') or ''),
            hearth_hub=(str(hh).strip().lower() if hh else None),
        ))

    milestones: list[OptionalRidingMilestone] = []
    for item in raw.get('optional_riding_milestones') or ():
        milestones.append(OptionalRidingMilestone(
            level=int(item['level']),
            skill=str(item['skill']).strip(),
            required=bool(item.get('required', False)),
            min_copper=int(item.get('min_copper', 0)),
        ))

    index = CampaignStageIndex(
        schema_version=schema_version,
        campaign_id=campaign_id,
        stages=tuple(stages),
        optional_riding_milestones=tuple(milestones),
    )
    if use_default:
        _STAGES_CACHE = index
    return index


def resolve_stage_for_level(
    level: int,
    *,
    stages_path: Path | str | None = None,
) -> CampaignStage | None:
    """Resolve the authoritative `CampaignStage` from `campaign_stages_v1.json` for `level`."""
    lv = int(level)
    idx = load_campaign_stages(stages_path)
    for stage in idx.stages:
        if stage.level_min <= lv <= stage.level_max:
            return stage
    return None


def evaluate_optional_riding_milestone(
    level: int,
    *,
    copper: int | None = None,
    learned_riding_skills: Iterable[str] | None = None,
    stages_path: Path | str | None = None,
) -> dict | None:
    """Evaluate non-blocking optional riding milestones (Lv20/Lv40).

    Never blocks campaign progression: if gold is unknown or insufficient, returns
    an explicit skipped advisory dict with ``blocking=False``.
    """
    lv = int(level)
    learned = {str(s).strip().lower() for s in (learned_riding_skills or ()) if s}
    idx = load_campaign_stages(stages_path)
    due = [
        m for m in sorted(idx.optional_riding_milestones, key=lambda x: x.level)
        if m.level <= lv and m.skill.lower() not in learned
    ]
    if not due:
        return None
    target = due[-1]
    if copper is None:
        return dict(
            status='skipped_unknown_gold',
            level=target.level,
            skill=target.skill,
            required=bool(target.required),
            blocking=False,
            copper=None,
            min_copper=target.min_copper,
        )
    eff_copper = int(copper)
    if eff_copper < target.min_copper:
        return dict(
            status='skipped_insufficient_gold',
            level=target.level,
            skill=target.skill,
            required=bool(target.required),
            blocking=False,
            copper=eff_copper,
            min_copper=target.min_copper,
        )
    return dict(
        status='eligible',
        level=target.level,
        skill=target.skill,
        required=bool(target.required),
        blocking=False,
        copper=eff_copper,
        min_copper=target.min_copper,
    )


def _build_human_mage_duskwood_bands() -> tuple[dict, ...]:
    """Derive backward-compatible Duskwood bands tuple directly from `campaign_stages_v1.json`."""
    idx = load_campaign_stages()
    return tuple(
        {
            'stage_id': s.stage_id,
            'level_min': s.level_min,
            'level_max': s.level_max,
            'field_profile': s.field_profile,
            'status': s.status,
            'note': s.notes,
        }
        for s in idx.stages
        if s.zone_key == 'duskwood'
    )


# Backward-compatible export derived from the single-source-of-truth `campaign_stages_v1.json`.
HUMAN_MAGE_DUSKWOOD_BANDS: tuple[dict, ...] = _build_human_mage_duskwood_bands()


def resolve_duskwood_field_profile(level: int) -> str:
    """Resolve the verified Human Frost Mage Duskwood field profile for `level` (Lv18-30)."""
    lv = int(level)
    duskwood_stages = [
        s for s in load_campaign_stages().stages
        if s.zone_key == 'duskwood' and s.field_profile is not None
    ]
    for stage in duskwood_stages:
        if stage.level_min <= lv <= stage.level_max:
            return str(stage.field_profile)
    if not duskwood_stages:
        return 'duskwood-18-21' if lv < 18 else 'duskwood-28-29'
    return str(duskwood_stages[0].field_profile if lv < duskwood_stages[0].level_min else duskwood_stages[-1].field_profile)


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


def _resolve_target_stage_for_campaign(
    level: int,
    config: CampaignConfig,
) -> tuple[CampaignStage | None, ZoneSpec | None]:
    """Resolve authoritative `(CampaignStage, ZoneSpec)` for `level`.

    When `config.prefer_duskwood_20_30` is True (the default Alliance Human Mage 1-60
    SSOT mainline), `campaign_stages_v1.json` is the single authoritative resolver.
    When `config.prefer_duskwood_20_30` is False (legacy Wetlands opt-in), zone
    selection falls back to `next_zone_for_level(level)`.
    """
    lv = int(level)
    stage = resolve_stage_for_level(lv)
    if config.prefer_duskwood_20_30:
        if stage is not None:
            return stage, get_zone_spec(stage.zone_key)
        return None, next_zone_for_level(lv)

    zspec = next_zone_for_level(lv)
    if stage is not None and zspec is not None and stage.zone_key == zspec.key:
        return stage, zspec
    return None, zspec


def _resolve_target_zone_for_campaign(level: int, config: CampaignConfig) -> ZoneSpec | None:
    """Choose the target leveling zone via the SSOT stage index (or legacy Wetlands opt-in)."""
    _stage, zspec = _resolve_target_stage_for_campaign(level, config)
    return zspec


def _resolve_field_profile_for_zone(zone_spec: ZoneSpec, level: int) -> str | None:
    """Resolve the level-appropriate field profile for `zone_spec` from `campaign_stages_v1.json`.

    1. If `resolve_stage_for_level(level)` matches `zone_spec.key`, return its exact
       `field_profile` (including `None` for pending stages such as Lv1-3 Northshire).
    2. Otherwise (e.g., HR-025 deferred grind in current zone or cross-zone lookup),
       pick the closest verified stage in `campaign_stages_v1.json` for `zone_spec.key`.
    3. If `zone_spec.key` is outside the Human Mage SSOT mainline (e.g., legacy Wetlands),
       fall back cleanly to `zone_spec.field_profile`.
    """
    lv = int(level)
    exact_stage = resolve_stage_for_level(lv)
    if exact_stage is not None and exact_stage.zone_key == zone_spec.key:
        return exact_stage.field_profile

    zone_stages = [
        s for s in load_campaign_stages().stages
        if s.zone_key == zone_spec.key and s.field_profile is not None
    ]
    if zone_stages:
        def _dist(s: CampaignStage) -> tuple[int, int]:
            if s.level_min <= lv <= s.level_max:
                return (0, s.level_min)
            d = (s.level_min - lv) if lv < s.level_min else (lv - s.level_max)
            return (d, s.level_min)

        best = min(zone_stages, key=_dist)
        return best.field_profile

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
    stage_id: str | None = None
    stage_status: str | None = None
    optional_riding: dict | None = None
    return_to_hub_required: bool = False
    transit_plan: TransitPlan | None = None
    milestone_mail_finding: str | None = None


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


_CAPITAL_CITY_HUB_KEYS: frozenset[str] = frozenset({'stormwind', 'ironforge'})


def _resolve_zone_spec_safe(zone_hash) -> ZoneSpec | None:
    if zone_hash is None:
        return None
    try:
        return get_zone_spec(int(zone_hash))
    except KeyError:
        return None


def _is_at_target_hub(
    snapshot: dict,
    target_hub_key: str | None,
    *,
    local_hub=None,
    current_flight_hub_key: str | None = None,
    at_hub_key: str | None = None,
    in_field: bool | None = None,
) -> bool:
    """Return True when the character is already positioned at `target_hub_key`."""
    if not target_hub_key:
        return True
    target_norm = str(target_hub_key).strip().lower()
    if in_field is True or snapshot.get('in_field') is True:
        return False
    eff_at_hub = (
        at_hub_key
        or snapshot.get('at_hub_key')
        or snapshot.get('current_hub_key')
        or current_flight_hub_key
    )
    if eff_at_hub is not None:
        return str(eff_at_hub).strip().lower() == target_norm
    if (snapshot.get('in_town') is True or snapshot.get('at_hub') is True) and local_hub is not None:
        return str(local_hub.key).strip().lower() == target_norm
    if local_hub is not None and str(local_hub.key).strip().lower() == target_norm:
        if target_norm in _CAPITAL_CITY_HUB_KEYS:
            return True
    return False


def _plan_hub_return_if_needed(
    snapshot: dict,
    target_hub_key: str | None,
    *,
    cur_zone_hash,
    local_hub=None,
    current_flight_hub_key: str | None = None,
    at_hub_key: str | None = None,
    in_field: bool | None = None,
    unlocked_flights=None,
    hearth_hub_key: str | None = None,
    hearth_ready: bool | None = None,
) -> tuple[bool, TransitPlan | None]:
    """Determine if `return_to_hub` is required before `town_service` and plan it."""
    if not target_hub_key:
        return False, None
    if _is_at_target_hub(
        snapshot,
        target_hub_key,
        local_hub=local_hub,
        current_flight_hub_key=current_flight_hub_key,
        at_hub_key=at_hub_key,
        in_field=in_field,
    ):
        return False, None

    eff_hearth_hub = (
        hearth_hub_key
        if hearth_hub_key is not None
        else (snapshot.get('hearthstone_hub_key') or snapshot.get('hearth_hub_key'))
    )
    eff_hearth_ready = (
        bool(hearth_ready)
        if hearth_ready is not None
        else bool(snapshot.get('hearth_ready', False))
    )
    eff_unlocked = unlocked_flights if unlocked_flights is not None else ()

    explicit_from_hub = (
        at_hub_key
        or snapshot.get('at_hub_key')
        or snapshot.get('current_hub_key')
        or current_flight_hub_key
    )
    if (
        explicit_from_hub is not None
        and in_field is not True
        and snapshot.get('in_field') is not True
    ):
        tplan = plan_transit(
            explicit_from_hub,
            target_hub_key,
            unlocked_flights=eff_unlocked,
            hearth_hub=eff_hearth_hub,
            hearth_ready=eff_hearth_ready,
            in_field=False,
            mode='return_to_hub',
        )
        return True, tplan

    if cur_zone_hash is not None:
        tplan = plan_return_to_hub(
            cur_zone_hash,
            target_hub_key,
            unlocked_flights=eff_unlocked,
            hearth_hub=eff_hearth_hub,
            hearth_ready=eff_hearth_ready,
        )
        return True, tplan

    return True, None


def plan_next_campaign_action(
    snapshot: dict,
    cfg: CampaignConfig | None = None,
    *,
    last_trained_level: int | None = None,
    last_mail_level: int | None = None,
    char_progress_path: Path | str | None = None,
    unlocked_flights: FlightUnlockTracker | set[str] | frozenset[str] | Iterable[str] | None = None,
    current_flight_hub_key: str | None = None,
    current_zone_viable_mobs: int | bool | None = None,
    current_zone_mob_levels: tuple[int, int] | None = None,
    copper: int | None = None,
    learned_riding_skills: Iterable[str] | None = None,
    hearth_hub_key: str | None = None,
    hearth_ready: bool | None = None,
    at_hub_key: str | None = None,
    in_field: bool | None = None,
) -> CampaignDecision:
    """Decide the single next campaign step from a fresh player snapshot.

    Priority:
      1. Target level reached -> `'complete'` (never silently keep grinding past explicit cap).
      2. Stage/zone unresolved -> `'blocked'`.
      3. HR-026 Mandatory #1 Flight Master Unlock: when entering any new zone/town whose
         local Flight Master (`FLIGHT_MASTER_PROFILES`) is not yet unlocked (when unlock
         state is tracked), unlock it FIRST before grinding, vendoring, or moving on.
      4. Town service needed (bags/durability/even-level train/mail) -> `'town_service'`.
      5. Currently outside target zone -> HR-025 even-level alignment check:
         defer transition and keep grinding current zone if it is still viable and an odd
         level precedes an even spell-training level; otherwise `'travel_to_zone'`.
      6. Pending stage (e.g., Lv1-3 `pending_northshire_route`) -> `'blocked'` with explicit
         `stage_status` & `reason` (never silent `None`).
      7. Otherwise -> `'grind'` using the SSOT stage's verified `field_profile`.
    """
    config = cfg or CampaignConfig()
    level = int(snapshot.get('level', 0) or 0)

    if level >= int(config.target_level):
        return CampaignDecision(
            action='complete',
            reason=f'target_level_reached:{level}',
        )

    eff_copper = copper
    if eff_copper is None:
        raw_copper = snapshot.get('copper')
        if raw_copper is None:
            raw_copper = snapshot.get('money_copper')
        if raw_copper is not None:
            eff_copper = int(raw_copper)
    eff_riding = (
        learned_riding_skills
        if learned_riding_skills is not None
        else snapshot.get('learned_riding_skills')
    )
    optional_riding = evaluate_optional_riding_milestone(
        level,
        copper=eff_copper,
        learned_riding_skills=eff_riding,
    )

    target_stage, target_zone = _resolve_target_stage_for_campaign(level, config)
    stage_id = target_stage.stage_id if target_stage is not None else None
    stage_status = target_stage.status if target_stage is not None else None

    if target_zone is None:
        return CampaignDecision(
            action='blocked',
            reason=f'no_zone_for_level:{level}',
            stage_id=stage_id,
            stage_status=stage_status,
            optional_riding=optional_riding,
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

    # HR-035: Resolve last_mail_level (explicit arg or optional char_progress_v1.json) and
    # evaluate milestone mail pending finding without crashing when unknown/None.
    from .parity_gate import check_milestone_mail_pending

    eff_last_mail_level = last_mail_level
    mail_gate = check_milestone_mail_pending(
        level,
        last_mail_level=eff_last_mail_level,
        player_guid=snapshot.get('player_guid'),
        char_progress_path=char_progress_path,
        baseline_store_path=None,
    )
    if eff_last_mail_level is None and mail_gate.get('last_mail_level') is not None:
        eff_last_mail_level = int(mail_gate['last_mail_level'])
    milestone_mail_finding: str | None = (
        str(mail_gate['finding_code']) if mail_gate.get('pending') and mail_gate.get('finding_code') else None
    )

    # Check if town maintenance (sell/repair/train/mail-gear) is required before grinding more.
    service = should_visit_town(
        snapshot,
        config.town_policy,
        last_trained_level=last_trained_level,
        last_mail_level=eff_last_mail_level,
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
        if (
            (service['needs_sell'] or service['needs_repair'])
            and not service['needs_train']
            and not service['needs_mailbox']
            and (chosen_hub is None or not chosen_hub.vendor_keys)
        ):
            # Never loop endlessly at a vendorless hub (e.g. Stormwind) when only sell/repair is needed.
            vendor_fallback_zone = 'dustwallow' if cur_map_id == 1 else 'elwynn-forest'
            alt = find_town_hub_for_zone(vendor_fallback_zone)
            if alt is not None and alt.vendor_keys:
                chosen_hub = alt

        # HR-026: If the local zone's Flight Master is still locked AND town service would
        # leave to a different hub, unlock the local Flight Master FIRST before departing!
        if fm_gate['unlock_required'] and (
            chosen_hub is None or chosen_hub.flight_master_key != fm_gate['flight_master_key']
        ):
            unlock_hub_key = local_hub.key if local_hub is not None else fm_gate['flight_master_key']
            need_return, hub_tplan = _plan_hub_return_if_needed(
                snapshot,
                unlock_hub_key,
                cur_zone_hash=cur_zone_hash,
                local_hub=local_hub,
                current_flight_hub_key=current_flight_hub_key,
                at_hub_key=at_hub_key,
                in_field=in_field,
                unlocked_flights=effective_unlocked,
                hearth_hub_key=hearth_hub_key,
                hearth_ready=hearth_ready,
            )
            return CampaignDecision(
                action='town_service',
                reason=fm_gate['reason'],
                target_zone=target_zone,
                target_hub_key=unlock_hub_key,
                town_plan=build_flight_unlock_first_plan(unlock_hub_key),
                stage_id=stage_id,
                stage_status=stage_status,
                optional_riding=optional_riding,
                return_to_hub_required=need_return,
                transit_plan=hub_tplan,
            )

        if chosen_hub is None:
            return CampaignDecision(
                action='blocked',
                reason='no_town_hub_for_service',
                target_zone=target_zone,
                stage_id=stage_id,
                stage_status=stage_status,
                optional_riding=optional_riding,
            )
        tplan = build_town_visit_plan(
            chosen_hub.key,
            needs_unlock_flight=bool(chosen_hub.flight_master_key),
            unlocked_flights=effective_unlocked,
            needs_sell=service['needs_sell'],
            needs_repair=service['needs_repair'],
            bag_items=snapshot.get('bag_items'),
            min_durability_pct=snapshot.get('min_durability_pct'),
            opportunistic_bag_sell_threshold=config.town_policy.opportunistic_bag_sell_threshold,
            opportunistic_durability_repair_pct=config.town_policy.opportunistic_durability_repair_pct,
            needs_train=service['needs_train'],
            needs_mailbox=service['needs_mailbox'],
            mail_milestone_level=service.get('mail_milestone_level'),
        )
        reasons = list(service['reasons'])
        if milestone_mail_finding and milestone_mail_finding not in reasons:
            reasons.append(milestone_mail_finding)
        if fm_gate['unlock_required']:
            reasons.insert(0, fm_gate['reason'])
        need_return, hub_tplan = _plan_hub_return_if_needed(
            snapshot,
            chosen_hub.key,
            cur_zone_hash=cur_zone_hash,
            local_hub=local_hub,
            current_flight_hub_key=current_flight_hub_key,
            at_hub_key=at_hub_key,
            in_field=in_field,
            unlocked_flights=effective_unlocked,
            hearth_hub_key=hearth_hub_key,
            hearth_ready=hearth_ready,
        )
        return CampaignDecision(
            action='town_service',
            reason=','.join(reasons),
            target_zone=target_zone,
            target_hub_key=chosen_hub.key,
            town_plan=tplan,
            stage_id=stage_id,
            stage_status=stage_status,
            optional_riding=optional_riding,
            return_to_hub_required=need_return,
            transit_plan=hub_tplan,
            milestone_mail_finding=milestone_mail_finding,
        )

    # HR-026: No other town service needed, yet local Flight Master is NOT unlocked ->
    # unlocking the local Flight Master is the #1 mandatory first step before grinding or moving on!
    if fm_gate['unlock_required']:
        unlock_hub_key = local_hub.key if local_hub is not None else fm_gate['flight_master_key']
        need_return, hub_tplan = _plan_hub_return_if_needed(
            snapshot,
            unlock_hub_key,
            cur_zone_hash=cur_zone_hash,
            local_hub=local_hub,
            current_flight_hub_key=current_flight_hub_key,
            at_hub_key=at_hub_key,
            in_field=in_field,
            unlocked_flights=effective_unlocked,
            hearth_hub_key=hearth_hub_key,
            hearth_ready=hearth_ready,
        )
        return CampaignDecision(
            action='town_service',
            reason=fm_gate['reason'],
            target_zone=target_zone,
            target_hub_key=unlock_hub_key,
            town_plan=build_flight_unlock_first_plan(unlock_hub_key),
            stage_id=stage_id,
            stage_status=stage_status,
            optional_riding=optional_riding,
            return_to_hub_required=need_return,
            transit_plan=hub_tplan,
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
                stage_id=stage_id,
                stage_status=stage_status,
                optional_riding=optional_riding,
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
        eff_hearth_hub = (
            hearth_hub_key
            if hearth_hub_key is not None
            else (snapshot.get('hearthstone_hub_key') or snapshot.get('hearth_hub_key'))
        )
        eff_hearth_ready = (
            bool(hearth_ready)
            if hearth_ready is not None
            else bool(snapshot.get('hearth_ready', False))
        )
        origin_loc = (
            at_hub_key
            or snapshot.get('at_hub_key')
            or snapshot.get('current_hub_key')
            or current_flight_hub_key
            or cur_zone_hash
        )
        origin_in_field = bool(
            in_field is True
            or snapshot.get('in_field') is True
            or (
                origin_loc == cur_zone_hash
                and local_hub is not None
                and not _is_at_target_hub(
                    snapshot,
                    local_hub.key,
                    local_hub=local_hub,
                    current_flight_hub_key=current_flight_hub_key,
                    at_hub_key=at_hub_key,
                    in_field=in_field,
                )
            )
        )
        dest_loc = target_hub.key if target_hub is not None else target_zone.key
        zone_tplan = (
            plan_transit(
                origin_loc,
                dest_loc,
                unlocked_flights=(effective_unlocked if effective_unlocked is not None else ()),
                hearth_hub=eff_hearth_hub,
                hearth_ready=eff_hearth_ready,
                in_field=origin_in_field,
            )
            if origin_loc is not None
            else None
        )
        return CampaignDecision(
            action='travel_to_zone',
            reason=f'zone_mismatch:{cur_zone_hash}->{target_zone.zone_hash}',
            target_zone=target_zone,
            target_hub_key=target_hub.key if target_hub is not None else None,
            flight_plan=fplan,
            stage_id=stage_id,
            stage_status=stage_status,
            optional_riding=optional_riding,
            transit_plan=zone_tplan,
        )

    resolved_profile = (
        target_stage.field_profile
        if target_stage is not None
        else _resolve_field_profile_for_zone(target_zone, level)
    )
    if resolved_profile is None:
        pending_status = stage_status or 'missing_field_profile'
        pending_id = stage_id or target_zone.key
        return CampaignDecision(
            action='blocked',
            reason=f'{pending_status}:{pending_id}',
            target_zone=target_zone,
            target_hub_key=hub.key if hub is not None else None,
            field_profile=None,
            stage_id=stage_id,
            stage_status=pending_status,
            optional_riding=optional_riding,
        )

    return CampaignDecision(
        action='grind',
        reason=f'in_target_zone:{target_zone.key}',
        target_zone=target_zone,
        target_hub_key=hub.key if hub is not None else None,
        field_profile=resolved_profile,
        stage_id=stage_id,
        stage_status=stage_status or 'verified',
        optional_riding=optional_riding,
    )


# Alias for callers expecting `plan_next_step`.
plan_next_step = plan_next_campaign_action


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
