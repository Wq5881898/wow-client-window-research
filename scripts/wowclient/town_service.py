"""Stage R4-D: Unified TownServiceRunner & automatic return-to-town trigger policy.

Reuses `town_registry.py` (`TownHubSpec`, `VendorSpec`, `TrainerSpec`) so no caller
hardcodes NPC names, gossip buttons, patrolling flags, or indoor tower links.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .town_registry import (
    get_town_hub,
    get_trainer_profile,
    get_vendor_profile,
)


DEFAULT_MAGE_TRAIN_MILESTONES: tuple[int, ...] = (4, 6, 10, 14, 20, 26, 30, 36, 40, 46, 50, 56, 58)

# HR-021 atomic town pit-stop order: always clear junk / repair BEFORE looting mailbox
# bags & gear so 16/16 starter backpacks never deadlock at the mailbox.
TOWN_VISIT_STEP_ORDER: tuple[str, ...] = (
    'unlock_flight',
    'vendor_sell_repair',
    'bind_hearthstone',
    'train_mage',
    'mailbox_loot_equip',
    'sync_consumables',
    'sync_mana_gem',
)


@dataclass(frozen=True)
class TownServiceTriggerPolicy:
    """Thresholds deciding when to interrupt grinding for a town service visit.

    Defaults to high-ROI Frost Mage skill milestones (instead of every 2 levels),
    aligned with 10/20/30/40/50 mail-gear pickups and zone transitions.
    """
    bag_sell_threshold: int = 75
    max_bag_slots: int = 80
    durability_repair_pct: float = 30.0
    train_even_levels: bool = False
    train_milestones: tuple[int, ...] = DEFAULT_MAGE_TRAIN_MILESTONES
    mail_gear_milestones: tuple[int, ...] = (10, 20, 30, 40, 50)


def should_visit_town(
    snapshot: dict,
    policy: TownServiceTriggerPolicy | None = None,
    *,
    last_trained_level: int | None = None,
    last_mail_level: int | None = None,
    zone_transition: bool = False,
) -> dict:
    """Evaluate whether the character should return to a hub for service."""
    pol = policy or TownServiceTriggerPolicy()
    bag_items = int(snapshot.get('bag_items', 0) or 0)
    min_durability = snapshot.get('min_durability_pct')
    level = int(snapshot.get('level', 0) or 0)

    needs_sell = bag_items >= int(pol.bag_sell_threshold)
    needs_repair = (
        min_durability is not None
        and float(min_durability) < float(pol.durability_repair_pct)
    )

    if bool(pol.train_even_levels):
        needs_train = (
            level >= 2
            and level % 2 == 0
            and (last_trained_level is None or level > int(last_trained_level))
        )
        train_reason = f'even_level_train:{level}'
    else:
        t_milestones = tuple(sorted({int(m) for m in (pol.train_milestones or ()) if int(m) > 0}))
        t_reached = [m for m in t_milestones if m <= level]
        if t_reached:
            latest_t = t_reached[-1]
            if last_trained_level is None:
                needs_train = level in t_milestones
            else:
                needs_train = latest_t > int(last_trained_level)
            train_reason = f'core_skill_milestone:{latest_t}'
        else:
            needs_train = False
            train_reason = ''

    mail_milestone_level = None
    if pol.mail_gear_milestones and level > 0:
        milestones = tuple(sorted({int(m) for m in pol.mail_gear_milestones if int(m) > 0}))
        reached = [m for m in milestones if m <= level]
        if reached:
            latest = reached[-1]
            if last_mail_level is None:
                if level in milestones:
                    mail_milestone_level = latest
            elif latest > int(last_mail_level):
                mail_milestone_level = latest
    needs_mailbox = mail_milestone_level is not None

    # Piggyback training whenever we already visit town (mail/sell/repair/zone change)
    # and the character has unlearned levels since last training.
    if not needs_train and (needs_sell or needs_repair or needs_mailbox or zone_transition):
        if level >= 2 and (last_trained_level is None or level > int(last_trained_level)) and (level % 2 == 0 or (last_trained_level is not None and level - int(last_trained_level) >= 2)):
            needs_train = True
            train_reason = f'piggyback_train:{level}'

    reasons = []
    if needs_sell:
        reasons.append(f'bags_high:{bag_items}/{pol.max_bag_slots}')
    if needs_repair:
        reasons.append(f'durability_low:{float(min_durability):.1f}%')
    if needs_train:
        reasons.append(train_reason)
    if needs_mailbox:
        reasons.append(f'mail_gear_milestone:{mail_milestone_level}')

    return dict(
        visit_needed=bool(reasons),
        reasons=tuple(reasons),
        needs_sell=needs_sell,
        needs_repair=needs_repair,
        needs_train=needs_train,
        needs_mailbox=needs_mailbox,
        mail_milestone_level=mail_milestone_level,
    )


def build_town_visit_plan(
    hub_key: str,
    *,
    needs_unlock_flight: bool = True,
    needs_sell: bool = False,
    needs_repair: bool = False,
    needs_bind_hearthstone: bool = False,
    inn_key: str | None = None,
    needs_train: bool = False,
    needs_mailbox: bool = False,
    mail_milestone_level: int | None = None,
    needs_sync_consumables: bool = True,
    needs_sync_mana_gem: bool = True,
) -> dict:
    """Build an ordered town service checklist driven purely by `town_registry.py`.

    Step order strictly follows HR-021:
      `unlock_flight -> vendor_sell_repair -> bind_hearthstone (if requested) ->
      train_mage -> mailbox_loot_equip -> sync_consumables -> sync_mana_gem`
    so full 16/16 starter backpacks always clear junk BEFORE looting mailbox bags/gear.
    """
    hub = get_town_hub(hub_key)
    steps: list[dict] = []

    if needs_unlock_flight and hub.flight_master_key:
        steps.append(dict(
            step='unlock_flight',
            flight_master_key=hub.flight_master_key,
            halt_on_failure=False,
        ))

    if (needs_sell or needs_repair) and hub.vendor_keys:
        vendor_key = None
        if needs_repair:
            vendor_key = next(
                (vk for vk in hub.vendor_keys if get_vendor_profile(vk).can_repair),
                hub.vendor_keys[0],
            )
        else:
            vendor_key = hub.vendor_keys[0]
        vspec = get_vendor_profile(vendor_key)
        steps.append(dict(
            step='vendor_sell_repair',
            vendor_key=vspec.key,
            npc_name=vspec.npc_name,
            do_repair=bool(needs_repair and vspec.can_repair),
            scanner_mode='builtin_addon',  # HR-004: zero-chat vendor scanning
            halt_on_failure=False,
        ))

    if needs_bind_hearthstone:
        steps.append(dict(
            step='bind_hearthstone',
            inn_key=str(inn_key or hub.key),
            hub_key=hub.key,
            halt_on_failure=False,
        ))

    if needs_train and hub.trainer_keys:
        tspec = get_trainer_profile(hub.trainer_keys[0])
        steps.append(dict(
            step='train_mage',
            trainer_key=tspec.key,
            npc_name=tspec.npc_name,
            gossip_buttons=tspec.gossip_buttons,
            patrolling=tspec.patrolling,
            indoor_route_key=tspec.indoor_route_key,
            # HR-018: NEVER blindly descend/leave hub when training failed.
            halt_on_failure=True,
        ))

    if needs_mailbox and hub.mailbox_key:
        mail_step = dict(
            step='mailbox_loot_equip',
            mailbox_key=hub.mailbox_key,
            halt_on_failure=False,
        )
        if mail_milestone_level is not None:
            lvl_i = int(mail_milestone_level)
            mail_step['mail_milestone_level'] = lvl_i
            mail_step['mail_subject_filter'] = str(lvl_i)
            # Lv10 opens ONLY Bags + Level 10 gear; Lv20/30/40/50 open ONLY their own tier.
            mail_step['mail_subject_filters'] = ('Bags', '10') if lvl_i == 10 else (str(lvl_i),)
            mail_step['loot_all_matching'] = True
        steps.append(mail_step)

    if needs_sync_consumables:
        steps.append(dict(step='sync_consumables', halt_on_failure=False))

    if needs_sync_mana_gem:
        steps.append(dict(step='sync_mana_gem', halt_on_failure=False))

    return dict(
        hub_key=hub.key,
        display_name=hub.display_name,
        zone=hub.zone,
        zone_hash=hub.zone_hash,
        map_id=hub.map_id,
        steps=tuple(steps),
    )


def run_town_visit(
    plan: dict,
    handlers: dict[str, Callable[[dict], dict | bool]],
) -> dict:
    """Execute a town visit plan step by step; halt immediately on `halt_on_failure` steps."""
    completed: list[str] = []
    skipped: list[str] = []
    failed_step: str | None = None
    results: dict[str, object] = {}
    steps = tuple(plan.get('steps') or ())

    for spec in steps:
        name = spec['step']
        fn = handlers.get(name)
        if fn is None:
            skipped.append(name)
            continue
        res = fn(spec)
        results[name] = res
        ok = res is True or (isinstance(res, dict) and bool(res.get('ok', False)))
        if ok:
            completed.append(name)
        elif spec.get('halt_on_failure'):
            failed_step = name
            return dict(
                ok=False,
                hub_key=plan.get('hub_key'),
                completed=tuple(completed),
                skipped=tuple(skipped),
                failed_step=failed_step,
                reason=f'halted_on_{name}',
                results=results,
            )
        else:
            skipped.append(name)

    return dict(
        ok=True,
        hub_key=plan.get('hub_key'),
        completed=tuple(completed),
        skipped=tuple(skipped),
        failed_step=None,
        reason='town_visit_complete',
        results=results,
    )
