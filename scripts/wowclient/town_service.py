"""Stage R4-D: Unified TownServiceRunner & automatic return-to-town trigger policy.

Reuses `town_registry.py` (`TownHubSpec`, `VendorSpec`, `TrainerSpec`) so no caller
hardcodes NPC names, gossip buttons, patrolling flags, or indoor tower links.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Callable, Iterable

from .town import FLIGHT_MASTER_PROFILES, resolve_flight_master_profile
from .town_registry import (
    FlightMasterSpec,
    find_town_hub_for_zone,
    get_town_hub,
    get_trainer_profile,
    get_vendor_profile,
)


DEFAULT_MAGE_TRAIN_MILESTONES: tuple[int, ...] = (4, 6, 10, 14, 20, 26, 30, 36, 40, 46, 50, 56, 58)
DEFAULT_FLIGHT_UNLOCKS_PATH: Path = (
    Path(__file__).resolve().parents[2] / '.cache' / 'wowclient' / 'flight_unlocks.json'
)
FLIGHT_UNLOCKS_SCHEMA_VERSION: int = 2
LEGACY_DEFAULT_GUID_BUCKET: str = '__default__'

# HR-021 / HR-026 atomic town pit-stop order:
#   #1 unlock_flight (HR-026 mandatory first priority on every new zone/town)
#   #2 vendor_sell_repair (HR-021 clear junk BEFORE looting mailbox bags/gear)
TOWN_VISIT_STEP_ORDER: tuple[str, ...] = (
    'unlock_flight',
    'vendor_sell_repair',
    'bind_hearthstone',
    'train_mage',
    'mailbox_loot_equip',
    'sync_consumables',
    'sync_mana_gem',
)


# ---------------------------------------------------------------------------
# HR-026: Mandatory First-Priority Flight Master Unlock Gate & State Tracker
# ---------------------------------------------------------------------------

def _normalize_flight_key(key_or_spec) -> str:
    if isinstance(key_or_spec, FlightMasterSpec):
        return key_or_spec.key
    try:
        return resolve_flight_master_profile(key_or_spec).key
    except KeyError:
        return str(key_or_spec or '').strip().lower()


def resolve_local_flight_master(zone_or_hub_or_hash) -> FlightMasterSpec | None:
    """Resolve the local `FlightMasterSpec` inside a zone/town (never cross-zone).

    Returns `None` for zones without an in-zone Flight Master (e.g. Elwynn Forest /
    Goldshire whose hub has `flight_master_key=None`).
    """
    if zone_or_hub_or_hash is None:
        return None
    if isinstance(zone_or_hub_or_hash, FlightMasterSpec):
        return zone_or_hub_or_hash

    # 1. Check TOWN_HUBS first so Goldshire/Elwynn (`flight_master_key=None`) stays None
    #    while every town with a local Flight Master resolves deterministically.
    hub = find_town_hub_for_zone(zone_or_hub_or_hash)
    if hub is not None:
        if not hub.flight_master_key:
            return None
        return FLIGHT_MASTER_PROFILES.get(hub.flight_master_key)

    # 2. Direct integer `zone_hash` lookup against `FLIGHT_MASTER_PROFILES`.
    if isinstance(zone_or_hub_or_hash, int) and not isinstance(zone_or_hub_or_hash, bool):
        for spec in FLIGHT_MASTER_PROFILES.values():
            if spec.zone_hash is not None and int(spec.zone_hash) == int(zone_or_hub_or_hash):
                return spec
        return None

    # 3. Direct key / alias / NPC name / node name lookup in `FLIGHT_MASTER_PROFILES`.
    try:
        return resolve_flight_master_profile(zone_or_hub_or_hash)
    except KeyError:
        return None


def normalize_player_guid(player_guid) -> str | None:
    """Canonicalize a WoW player GUID (int or hex/string) for per-character isolation.

    Returns canonical ``0x{val:016X}`` for positive integer or hex GUIDs, trimmed
    non-empty string for non-hex custom IDs, or ``None`` for missing/zero/mock GUIDs.
    """
    if player_guid is None or isinstance(player_guid, bool):
        return None
    if isinstance(player_guid, int):
        return f'0x{player_guid:016X}' if player_guid > 0 else None
    if not isinstance(player_guid, str):
        return None
    text = player_guid.strip()
    if not text or text in ('0', '0x0', '0x0000000000000000', 'None') or text.startswith('<'):
        return None
    if text.lower().startswith('0x'):
        try:
            val = int(text, 16)
        except ValueError:
            return None
        return f'0x{val:016X}' if val > 0 else None
    return text


class FlightUnlockTracker:
    """Persistent state tracker of unlocked Alliance Flight Masters (HR-026, P0-4).

    Persists unlocks in v2 ``player_guid``-isolated buckets
    (``{"version": 2, "by_guid": {"0x...": {"unlocked_flight_masters": [...]}}}``)
    while remaining 100% backward compatible with legacy v1 flat JSON files.

    Implements set-like containment/iteration so it can be passed directly into
    `plan_flight(..., unlocked_keys=tracker)`, `plan_next_campaign_action(...)`,
    `build_town_visit_plan(...)`, and `run_campaign_loop(...)`.
    """

    def __init__(
        self,
        unlocked: Iterable = (),
        *,
        path: Path | str | None = None,
        player_guid: str | int | None = None,
    ) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        if player_guid is not None:
            norm_guid = normalize_player_guid(player_guid)
            if norm_guid is None:
                raise ValueError(f'invalid player_guid for FlightUnlockTracker: {player_guid!r}')
            self._player_guid: str | None = norm_guid
        else:
            self._player_guid = None
        self._unlocked: set[str] = set()
        for item in unlocked:
            norm = _normalize_flight_key(item)
            if norm:
                self._unlocked.add(norm)

    @property
    def player_guid(self) -> str | None:
        return self._player_guid

    @property
    def path(self) -> Path | None:
        return self._path

    def bucket_key(self) -> str:
        return self._player_guid if self._player_guid is not None else LEGACY_DEFAULT_GUID_BUCKET

    @staticmethod
    def _parse_store_buckets(raw: object) -> dict[str, set[str]]:
        buckets: dict[str, set[str]] = {}
        if isinstance(raw, dict):
            by_guid = raw.get('by_guid')
            if isinstance(by_guid, dict):
                for raw_guid, entry in by_guid.items():
                    if raw_guid == LEGACY_DEFAULT_GUID_BUCKET:
                        bkey = LEGACY_DEFAULT_GUID_BUCKET
                    else:
                        bkey = normalize_player_guid(raw_guid)
                        if bkey is None:
                            continue
                    items = (
                        entry.get('unlocked_flight_masters')
                        if isinstance(entry, dict)
                        else entry
                    )
                    bucket_set = buckets.setdefault(bkey, set())
                    if isinstance(items, (list, tuple, set)):
                        for item in items:
                            norm = _normalize_flight_key(item)
                            if norm:
                                bucket_set.add(norm)
            legacy_items = raw.get('unlocked_flight_masters')
            if isinstance(legacy_items, (list, tuple, set)) and LEGACY_DEFAULT_GUID_BUCKET not in buckets:
                bucket_set = buckets.setdefault(LEGACY_DEFAULT_GUID_BUCKET, set())
                for item in legacy_items:
                    norm = _normalize_flight_key(item)
                    if norm:
                        bucket_set.add(norm)
        elif isinstance(raw, (list, tuple)):
            bucket_set = buckets.setdefault(LEGACY_DEFAULT_GUID_BUCKET, set())
            for item in raw:
                norm = _normalize_flight_key(item)
                if norm:
                    bucket_set.add(norm)
        return buckets

    @classmethod
    def load(
        cls,
        path: Path | str = DEFAULT_FLIGHT_UNLOCKS_PATH,
        player_guid: str | int | None = None,
    ) -> 'FlightUnlockTracker':
        """Load tracker state from a v2 per-GUID (or legacy v1 flat) JSON file.

        - When ``player_guid`` is provided, loads ONLY that character's bucket from
          ``by_guid[player_guid]`` (never inherits legacy flat entries or sibling
          characters such as ``Asf`` or ``Probehuman``).
        - When ``player_guid`` is ``None``, loads the legacy/default bucket for
          100% backward compatibility with unscoped callers and v1 flat files.
        """
        norm_guid: str | None = None
        if player_guid is not None:
            norm_guid = normalize_player_guid(player_guid)
            if norm_guid is None:
                raise ValueError(f'invalid player_guid for FlightUnlockTracker.load: {player_guid!r}')
        p = Path(path)
        if not p.exists():
            return cls((), path=p, player_guid=norm_guid)
        raw = json.loads(p.read_text(encoding='utf-8'))
        buckets = cls._parse_store_buckets(raw)
        bkey = norm_guid if norm_guid is not None else LEGACY_DEFAULT_GUID_BUCKET
        return cls(buckets.get(bkey, ()), path=p, player_guid=norm_guid)

    @classmethod
    def for_player(
        cls,
        player_guid: str | int,
        *,
        path: Path | str = DEFAULT_FLIGHT_UNLOCKS_PATH,
    ) -> 'FlightUnlockTracker':
        """Load a ``player_guid``-isolated tracker (defaults to ``.cache/wowclient/flight_unlocks.json``)."""
        norm_guid = normalize_player_guid(player_guid)
        if norm_guid is None:
            raise ValueError(f'invalid player_guid for FlightUnlockTracker.for_player: {player_guid!r}')
        return cls.load(path, player_guid=norm_guid)

    @classmethod
    def list_known_guids(cls, path: Path | str = DEFAULT_FLIGHT_UNLOCKS_PATH) -> tuple[str, ...]:
        """Return sorted normalized ``player_guid`` keys persisted in ``path``."""
        p = Path(path)
        if not p.exists():
            return ()
        raw = json.loads(p.read_text(encoding='utf-8'))
        buckets = cls._parse_store_buckets(raw)
        return tuple(sorted(k for k in buckets if k != LEGACY_DEFAULT_GUID_BUCKET))

    def save(self, path: Path | str | None = None) -> Path:
        """Persist unlocked Flight Master keys in v2 per-``player_guid`` JSON schema.

        Reads any existing store (v2 or legacy v1 flat) before writing so sibling
        characters' buckets are preserved and legacy v1 files migrate cleanly into ``by_guid``.
        """
        target = Path(path) if path is not None else self._path
        if target is None:
            raise ValueError('no persistence path configured for FlightUnlockTracker')
        target.parent.mkdir(parents=True, exist_ok=True)
        buckets: dict[str, set[str]] = {}
        if target.exists():
            try:
                existing_raw = json.loads(target.read_text(encoding='utf-8'))
                buckets = self._parse_store_buckets(existing_raw)
            except Exception:
                buckets = {}
        buckets[self.bucket_key()] = set(self._unlocked)
        payload = {
            'version': FLIGHT_UNLOCKS_SCHEMA_VERSION,
            'schema_version': FLIGHT_UNLOCKS_SCHEMA_VERSION,
            'by_guid': {
                k: {'unlocked_flight_masters': sorted(v)}
                for k, v in sorted(buckets.items())
            },
        }
        encoded = json.dumps(payload, indent=2, ensure_ascii=False) + '\n'
        tmp_path = target.with_name(f'{target.name}.tmp.{os.getpid()}')
        try:
            tmp_path.write_text(encoded, encoding='utf-8')
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return target

    def is_unlocked(self, key_or_zone) -> bool:
        spec = resolve_local_flight_master(key_or_zone)
        if spec is not None:
            return spec.key in self._unlocked
        norm = _normalize_flight_key(key_or_zone)
        return bool(norm and norm in self._unlocked)

    def mark_unlocked(self, key_or_zone) -> str:
        spec = resolve_local_flight_master(key_or_zone)
        norm = spec.key if spec is not None else _normalize_flight_key(key_or_zone)
        if not norm:
            raise ValueError(f'cannot record empty flight master key: {key_or_zone!r}')
        self._unlocked.add(norm)
        if self._path is not None:
            self.save()
        return norm

    def needs_unlock_for_zone(self, zone_or_hub_or_hash) -> FlightMasterSpec | None:
        spec = resolve_local_flight_master(zone_or_hub_or_hash)
        if spec is None or spec.key in self._unlocked:
            return None
        return spec

    def unlocked_keys(self) -> frozenset[str]:
        return frozenset(self._unlocked)

    def to_dict(self) -> dict:
        return {
            'version': FLIGHT_UNLOCKS_SCHEMA_VERSION,
            'player_guid': self._player_guid,
            'unlocked_flight_masters': sorted(self._unlocked),
        }

    def __contains__(self, item: object) -> bool:
        return self.is_unlocked(item)

    def __iter__(self):
        return iter(sorted(self._unlocked))

    def __len__(self) -> int:
        return len(self._unlocked)


def is_flight_master_unlocked(
    flight_master_key: str,
    unlocked_flights: FlightUnlockTracker | Iterable | None,
) -> bool:
    """Return True if `flight_master_key` is recorded in `unlocked_flights`."""
    if unlocked_flights is None:
        return False
    if isinstance(unlocked_flights, FlightUnlockTracker):
        return unlocked_flights.is_unlocked(flight_master_key)
    target = _normalize_flight_key(flight_master_key)
    if not target:
        return False
    return any(_normalize_flight_key(item) == target for item in unlocked_flights)


def check_mandatory_flight_unlock(
    zone_or_hub_or_hash,
    unlocked_flights: FlightUnlockTracker | Iterable | None,
) -> dict:
    """Evaluate HR-026 gate: is unlocking the local Flight Master required #1?"""
    spec = resolve_local_flight_master(zone_or_hub_or_hash)
    if spec is None:
        return dict(
            unlock_required=False,
            flight_master_key=None,
            spec=None,
            reason='no_local_flight_master',
        )
    if is_flight_master_unlocked(spec.key, unlocked_flights):
        return dict(
            unlock_required=False,
            flight_master_key=spec.key,
            spec=spec,
            reason='already_unlocked',
        )
    return dict(
        unlock_required=True,
        flight_master_key=spec.key,
        spec=spec,
        reason=f'hr026_unlock_flight_first:{spec.key}',
    )


def build_flight_unlock_first_plan(hub_or_zone_key) -> dict:
    """Build an HR-026 mandatory #1 flight-master-unlock-only town plan."""
    hub = find_town_hub_for_zone(hub_or_zone_key)
    spec = resolve_local_flight_master(hub_or_zone_key)
    if spec is None:
        raise KeyError(f'no local flight master registered for {hub_or_zone_key!r}')
    step = dict(
        step='unlock_flight',
        flight_master_key=spec.key,
        npc_name=spec.npc_name,
        node_name=spec.node_name,
        taxi_node_id=int(spec.taxi_node_id),
        mandatory=True,
        rule='HR-026',
        halt_on_failure=True,
    )
    return dict(
        hub_key=hub.key if hub is not None else spec.key,
        display_name=hub.display_name if hub is not None else spec.node_name,
        zone=hub.zone if hub is not None else spec.zone,
        zone_hash=hub.zone_hash if hub is not None else spec.zone_hash,
        map_id=hub.map_id if hub is not None else int(spec.map_id),
        steps=(step,),
    )


def enforce_flight_master_unlock_first(
    zone_or_hub_or_hash,
    unlocked_flights: FlightUnlockTracker | set[str],
    *,
    unlock_fn: Callable[[FlightMasterSpec], dict | bool],
) -> dict:
    """Program-level HR-026 entry gate: unlock local Flight Master before any other action."""
    gate = check_mandatory_flight_unlock(zone_or_hub_or_hash, unlocked_flights)
    if not gate['unlock_required']:
        return dict(
            ok=True,
            unlocked_now=False,
            flight_master_key=gate['flight_master_key'],
            reason=gate['reason'],
        )
    spec = gate['spec']
    assert spec is not None
    res = unlock_fn(spec)
    ok = res is True or (isinstance(res, dict) and bool(res.get('ok', False)))
    if not ok:
        return dict(
            ok=False,
            unlocked_now=False,
            flight_master_key=spec.key,
            reason=f'hr026_flight_unlock_failed:{spec.key}',
            result=res,
        )
    if isinstance(unlocked_flights, FlightUnlockTracker):
        unlocked_flights.mark_unlocked(spec.key)
    elif isinstance(unlocked_flights, set):
        unlocked_flights.add(spec.key)
    return dict(
        ok=True,
        unlocked_now=True,
        flight_master_key=spec.key,
        reason=f'hr026_flight_unlocked:{spec.key}',
        result=res,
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
    opportunistic_bag_sell_threshold: int = 45
    opportunistic_durability_repair_pct: float = 90.0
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
    unlocked_flights: FlightUnlockTracker | Iterable | None = None,
    require_flight_unlock: bool = False,
    needs_sell: bool = False,
    needs_repair: bool = False,
    bag_items: int | None = None,
    min_durability_pct: float | None = None,
    opportunistic_bag_sell_threshold: int = 45,
    opportunistic_durability_repair_pct: float = 90.0,
    needs_bind_hearthstone: bool = False,
    inn_key: str | None = None,
    needs_train: bool = False,
    needs_mailbox: bool = False,
    mail_milestone_level: int | None = None,
    needs_sync_consumables: bool = True,
    needs_sync_mana_gem: bool = True,
) -> dict:
    """Build an ordered town service checklist driven purely by `town_registry.py`.

    Step order strictly follows HR-026 + HR-021:
      `unlock_flight -> vendor_sell_repair -> bind_hearthstone (if requested) ->
      train_mage -> mailbox_loot_equip -> sync_consumables -> sync_mana_gem`
    so every new zone/town ALWAYS unlocks its local Flight Master #1 before any
    vendoring, training, mailbox looting, or grinding, and full starter backpacks
    always clear junk BEFORE looting mailbox bags/gear.

    When already visiting a hub with a registered vendor (`hub.vendor_keys`),
    opportunistically includes `vendor_sell_repair` before `train_mage` whenever
    `bag_items >= opportunistic_bag_sell_threshold` (default 45) OR
    `min_durability_pct < opportunistic_durability_repair_pct` (default 90.0).
    """
    hub = get_town_hub(hub_key)
    steps: list[dict] = []

    if hub.flight_master_key:
        fm_spec = FLIGHT_MASTER_PROFILES.get(hub.flight_master_key)
        if unlocked_flights is not None:
            fm_unlocked = is_flight_master_unlocked(hub.flight_master_key, unlocked_flights)
            should_unlock = (not fm_unlocked) or bool(require_flight_unlock)
            mandatory_unlock = not fm_unlocked
        else:
            should_unlock = bool(needs_unlock_flight or require_flight_unlock)
            mandatory_unlock = bool(require_flight_unlock)

        if should_unlock:
            fm_step = dict(
                step='unlock_flight',
                flight_master_key=hub.flight_master_key,
                halt_on_failure=bool(mandatory_unlock),
            )
            if fm_spec is not None:
                fm_step['npc_name'] = fm_spec.npc_name
                fm_step['node_name'] = fm_spec.node_name
                fm_step['taxi_node_id'] = int(fm_spec.taxi_node_id)
            if mandatory_unlock:
                fm_step['mandatory'] = True
                fm_step['rule'] = 'HR-026'
            steps.append(fm_step)

    opp_sell = (
        bag_items is not None
        and int(bag_items) >= int(opportunistic_bag_sell_threshold)
    )
    opp_repair = (
        min_durability_pct is not None
        and float(min_durability_pct) < float(opportunistic_durability_repair_pct)
    )
    eff_needs_sell = bool(needs_sell or opp_sell)
    eff_needs_repair = bool(needs_repair or opp_repair)

    if (eff_needs_sell or eff_needs_repair) and hub.vendor_keys:
        vendor_key = None
        if eff_needs_repair:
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
            do_repair=bool(eff_needs_repair and vspec.can_repair),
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


def _build_town_service_receipt(action: str, subchecks: list[dict]) -> dict:
    """Build a self-contained 3-state receipt matching the ``wowclient.receipts`` schema."""
    normalized: list[dict] = []
    any_required_failed = False
    any_optional_failed = False
    for sc in subchecks:
        entry = dict(
            name=str(sc['name']),
            required=bool(sc.get('required', True)),
            ok=bool(sc.get('ok', False)),
            detail=str(sc.get('detail', '')),
            metrics=dict(sc.get('metrics') or {}),
        )
        normalized.append(entry)
        if not entry['ok']:
            if entry['required']:
                any_required_failed = True
            else:
                any_optional_failed = True
    if any_required_failed:
        status = 'failed'
    elif any_optional_failed:
        status = 'degraded'
    else:
        status = 'ok'
    return dict(
        action=str(action),
        status=status,
        subchecks=normalized,
    )


def _extract_degraded_subchecks(receipt: dict) -> list[dict]:
    return [
        dict(sc)
        for sc in (receipt.get('subchecks') or ())
        if not sc.get('ok', False)
        and not sc.get('required', False)
        and not (sc.get('metrics') or {}).get('not_run', False)
    ]


def run_town_visit(
    plan: dict,
    handlers: dict[str, Callable[[dict], dict | bool]],
    *,
    unlocked_flights: FlightUnlockTracker | set[str] | None = None,
) -> dict:
    """Execute a town visit plan step by step; halt immediately on `halt_on_failure` steps."""
    completed: list[str] = []
    skipped: list[str] = []
    failed_step: str | None = None
    results: dict[str, object] = {}
    subchecks: list[dict] = []
    steps = tuple(plan.get('steps') or ())

    def _append_unrun_steps(start_idx: int, halted_name: str) -> None:
        for rem_spec in steps[start_idx:]:
            subchecks.append(dict(
                name=rem_spec['step'],
                required=bool(rem_spec.get('halt_on_failure', False)),
                ok=False,
                detail=f'not_run_halted_on_{halted_name}',
                metrics=dict(not_run=True),
            ))

    for idx, spec in enumerate(steps):
        name = spec['step']
        required = bool(spec.get('halt_on_failure', False))
        fn = handlers.get(name)
        if fn is None:
            if spec.get('mandatory') and spec.get('halt_on_failure'):
                failed_step = name
                subchecks.append(dict(
                    name=name,
                    required=True,
                    ok=False,
                    detail=f'missing_mandatory_handler_{name}',
                    metrics=dict(missing_handler=True),
                ))
                _append_unrun_steps(idx + 1, name)
                receipt = _build_town_service_receipt('town_visit', subchecks)
                return dict(
                    ok=False,
                    hub_key=plan.get('hub_key'),
                    completed=tuple(completed),
                    skipped=tuple(skipped),
                    failed_step=failed_step,
                    reason=f'missing_mandatory_handler_{name}',
                    results=results,
                    receipt=receipt,
                    degraded_subchecks=_extract_degraded_subchecks(receipt),
                )
            skipped.append(name)
            subchecks.append(dict(
                name=name,
                required=False,
                ok=False,
                detail=f'missing_handler_{name}',
                metrics=dict(missing_handler=True, skipped=True),
            ))
            continue

        res = fn(spec)
        results[name] = res
        ok = res is True or (isinstance(res, dict) and bool(res.get('ok', False)))
        nested_receipt = res.get('receipt') if isinstance(res, dict) and isinstance(res.get('receipt'), dict) else None
        nested_status = str(nested_receipt.get('status') or '') if nested_receipt is not None else ''
        step_detail = (
            str(res.get('reason') or res.get('result') or ('ok' if ok else 'failed'))
            if isinstance(res, dict)
            else ('ok' if ok else 'failed')
        )
        if ok:
            completed.append(name)
            if name == 'unlock_flight' and spec.get('flight_master_key') and unlocked_flights is not None:
                if isinstance(unlocked_flights, FlightUnlockTracker):
                    unlocked_flights.mark_unlocked(spec['flight_master_key'])
                elif isinstance(unlocked_flights, set):
                    unlocked_flights.add(_normalize_flight_key(spec['flight_master_key']))
            if nested_status == 'degraded':
                nested_failed = [
                    str(sc.get('name'))
                    for sc in (nested_receipt.get('subchecks') or ())
                    if isinstance(sc, dict) and not sc.get('ok', False)
                ]
                subchecks.append(dict(
                    name=name,
                    required=False,
                    ok=False,
                    detail=f'degraded_nested_receipt:{",".join(nested_failed) or step_detail}',
                    metrics=dict(nested_status='degraded', nested_failed_subchecks=nested_failed),
                ))
            else:
                subchecks.append(dict(
                    name=name,
                    required=required,
                    ok=True,
                    detail=step_detail,
                    metrics=(dict(nested_status=nested_status) if nested_status else {}),
                ))
        elif spec.get('halt_on_failure'):
            failed_step = name
            subchecks.append(dict(
                name=name,
                required=True,
                ok=False,
                detail=step_detail,
                metrics=dict(halted=True),
            ))
            _append_unrun_steps(idx + 1, name)
            receipt = _build_town_service_receipt('town_visit', subchecks)
            return dict(
                ok=False,
                hub_key=plan.get('hub_key'),
                completed=tuple(completed),
                skipped=tuple(skipped),
                failed_step=failed_step,
                reason=f'halted_on_{name}',
                results=results,
                receipt=receipt,
                degraded_subchecks=_extract_degraded_subchecks(receipt),
            )
        else:
            skipped.append(name)
            subchecks.append(dict(
                name=name,
                required=False,
                ok=False,
                detail=step_detail,
                metrics=dict(skipped=True),
            ))

    receipt = _build_town_service_receipt('town_visit', subchecks)
    return dict(
        ok=True,
        hub_key=plan.get('hub_key'),
        completed=tuple(completed),
        skipped=tuple(skipped),
        failed_step=None,
        reason='town_visit_complete',
        results=results,
        receipt=receipt,
        degraded_subchecks=_extract_degraded_subchecks(receipt),
    )
