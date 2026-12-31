"""Unified per-GUID persistent character progress store (Phase 1C).

Consolidates character identity, runtime state, leveling milestones, safety
history (HR-028 consecutive death guard & intact max-health baseline), and
pending/degraded town work into a single ``player_guid``-isolated JSON store
at ``.cache/wowclient/char_progress_v1.json``.

Key invariants:
  - Strict ``player_guid`` bucketing (canonical uppercase 64-bit hex like
    ``"0x000000000000000F"``) — zero cross-character contamination.
  - Rejects missing, zero, boolean, or mock GUIDs on write operations.
  - Atomic persistence via temp file + ``os.replace`` (matching
    ``FlightUnlockTracker.save``), preserving sibling GUID buckets on disk.
  - One-way, read-only legacy cache import from ``char_baselines.json`` and
    ``flight_unlocks.json`` without modifying or breaking legacy files.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import time
from typing import Any, Iterable

DEFAULT_CHAR_PROGRESS_PATH: Path = (
    Path(__file__).resolve().parents[2] / '.cache' / 'wowclient' / 'char_progress_v1.json'
)
DEFAULT_LEGACY_BASELINES_PATH: Path = (
    Path(__file__).resolve().parents[2] / '.cache' / 'wowclient' / 'char_baselines.json'
)
DEFAULT_LEGACY_FLIGHT_UNLOCKS_PATH: Path = (
    Path(__file__).resolve().parents[2] / '.cache' / 'wowclient' / 'flight_unlocks.json'
)

CHAR_PROGRESS_SCHEMA_VERSION: int = 1
HR028_DEATH_WINDOW_S: float = 900.0
VALID_RIDING_SKILL_LEVELS: tuple[int, ...] = (0, 75, 150, 225, 300)
_LEGACY_UNSCOPED_BUCKET: str = '__default__'


def normalize_player_guid(player_guid: Any) -> str | None:
    """Canonicalize a WoW player GUID (int or hex/string) for strict per-GUID isolation.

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


def _normalize_flights(flights: Iterable[Any] | None) -> list[str]:
    if flights is None:
        return []
    out: set[str] = set()
    for item in flights:
        key = str(item or '').strip().lower()
        if key:
            out.add(key)
    return sorted(out)


def _normalize_world_xyz(xyz: Any) -> list[float] | None:
    if xyz is None:
        return None
    if isinstance(xyz, (list, tuple)) and len(xyz) >= 3:
        try:
            return [round(float(xyz[0]), 3), round(float(xyz[1]), 3), round(float(xyz[2]), 3)]
        except (TypeError, ValueError):
            return None
    return None


def _normalize_riding_skill(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'invalid riding_skill_level: {value!r}')
    lvl = int(value)
    if lvl not in VALID_RIDING_SKILL_LEVELS:
        raise ValueError(
            f'invalid riding_skill_level {lvl!r}; expected one of {VALID_RIDING_SKILL_LEVELS}'
        )
    return lvl


def _normalize_death_record(entry: Any) -> dict[str, Any] | None:
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return {'ts': round(float(entry), 2)}
    if not isinstance(entry, dict):
        return None
    ts_raw = entry.get('ts')
    if ts_raw is None:
        ts_raw = entry.get('timestamp')
    if not isinstance(ts_raw, (int, float)) or isinstance(ts_raw, bool):
        return None
    rec: dict[str, Any] = {'ts': round(float(ts_raw), 2)}
    if entry.get('reason') is not None:
        rec['reason'] = str(entry['reason'])
    if entry.get('zone_hash') is not None and not isinstance(entry.get('zone_hash'), bool):
        try:
            rec['zone_hash'] = int(entry['zone_hash'])
        except (TypeError, ValueError):
            pass
    xyz = _normalize_world_xyz(entry.get('world_xyz'))
    if xyz is not None:
        rec['world_xyz'] = xyz
    return rec


def _normalize_subcheck_entry(entry: Any, *, default_action: str | None = None, default_ts: float | None = None) -> dict[str, Any] | None:
    if isinstance(entry, str):
        text = entry.strip()
        if not text:
            return None
        rec: dict[str, Any] = {
            'name': text,
            'required': False,
            'ok': False,
            'detail': 'degraded',
            'metrics': {},
        }
        if default_action is not None:
            rec['action'] = str(default_action)
        if default_ts is not None:
            rec['ts'] = round(float(default_ts), 2)
        return rec
    if not isinstance(entry, dict):
        return None
    name = str(entry.get('name') or entry.get('step') or '').strip()
    if not name:
        return None
    rec = {
        'name': name,
        'required': bool(entry.get('required', False)),
        'ok': bool(entry.get('ok', False)),
        'detail': str(entry.get('detail', '')),
        'metrics': dict(entry.get('metrics') or {}),
    }
    action = entry.get('action', default_action)
    if action is not None:
        rec['action'] = str(action)
    ts_val = entry.get('ts', default_ts)
    if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool):
        rec['ts'] = round(float(ts_val), 2)
    return rec


def default_character_progress(player_guid: str) -> dict[str, Any]:
    """Return a fresh schema-complete character progress bucket for ``player_guid``."""
    norm = normalize_player_guid(player_guid)
    if norm is None:
        raise ValueError(f'invalid player_guid: {player_guid!r}')
    return {
        'identity': {
            'player_guid': norm,
            'char_name': None,
            'class_name': None,
            'updated_at': None,
        },
        'state': {
            'level': None,
            'xp': None,
            'xp_max': None,
            'current_stage_id': None,
            'zone_hash': None,
            'last_safe_world_xyz': None,
            'last_terminal_state': None,
        },
        'milestones': {
            'last_trained_level': None,
            'last_mail_level': None,
            'unlocked_flights': [],
            'hearthstone_hub_key': None,
            'action_bar_synced_level': None,
            'riding_skill_level': 0,
            'mount_owned': False,
        },
        'safety': {
            'baseline_max_health': None,
            'recent_deaths': [],
            'pending_recovery_reason': None,
        },
        'pending_work': {
            'pending_town_steps': [],
            'last_degraded_subchecks': [],
        },
    }


def _coerce_character_bucket(player_guid: str, raw: Any) -> dict[str, Any]:
    bucket = default_character_progress(player_guid)
    if not isinstance(raw, dict):
        return bucket

    ident = raw.get('identity')
    if isinstance(ident, dict):
        if ident.get('char_name') is not None:
            bucket['identity']['char_name'] = str(ident['char_name'])
        if ident.get('class_name') is not None:
            bucket['identity']['class_name'] = str(ident['class_name'])
        upd = ident.get('updated_at')
        if isinstance(upd, (int, float)) and not isinstance(upd, bool):
            bucket['identity']['updated_at'] = round(float(upd), 2)

    st = raw.get('state')
    if isinstance(st, dict):
        for int_key in ('level', 'xp', 'xp_max', 'zone_hash'):
            val = st.get(int_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                bucket['state'][int_key] = int(val)
        for str_key in ('current_stage_id', 'last_terminal_state'):
            val = st.get(str_key)
            if val is not None:
                bucket['state'][str_key] = str(val)
        xyz = _normalize_world_xyz(st.get('last_safe_world_xyz'))
        if xyz is not None:
            bucket['state']['last_safe_world_xyz'] = xyz

    ms = raw.get('milestones')
    if isinstance(ms, dict):
        for int_key in ('last_trained_level', 'last_mail_level', 'action_bar_synced_level'):
            val = ms.get(int_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                bucket['milestones'][int_key] = int(val)
        if 'unlocked_flights' in ms:
            bucket['milestones']['unlocked_flights'] = _normalize_flights(ms.get('unlocked_flights'))
        if ms.get('hearthstone_hub_key') is not None:
            bucket['milestones']['hearthstone_hub_key'] = str(ms['hearthstone_hub_key'])
        if 'riding_skill_level' in ms:
            try:
                bucket['milestones']['riding_skill_level'] = _normalize_riding_skill(ms.get('riding_skill_level'))
            except ValueError:
                bucket['milestones']['riding_skill_level'] = 0
        if 'mount_owned' in ms:
            bucket['milestones']['mount_owned'] = bool(ms.get('mount_owned'))

    sf = raw.get('safety')
    if isinstance(sf, dict):
        bmh = sf.get('baseline_max_health')
        if isinstance(bmh, (int, float)) and not isinstance(bmh, bool) and int(bmh) > 1:
            bucket['safety']['baseline_max_health'] = int(bmh)
        raw_deaths = sf.get('recent_deaths')
        if isinstance(raw_deaths, (list, tuple)):
            deaths = []
            for d in raw_deaths:
                norm_d = _normalize_death_record(d)
                if norm_d is not None:
                    deaths.append(norm_d)
            deaths.sort(key=lambda r: r['ts'])
            bucket['safety']['recent_deaths'] = deaths
        if sf.get('pending_recovery_reason') is not None:
            bucket['safety']['pending_recovery_reason'] = str(sf['pending_recovery_reason'])

    pw = raw.get('pending_work')
    if isinstance(pw, dict):
        raw_steps = pw.get('pending_town_steps')
        if isinstance(raw_steps, (list, tuple)):
            bucket['pending_work']['pending_town_steps'] = [
                copy.deepcopy(step) for step in raw_steps if step is not None
            ]
        raw_deg = pw.get('last_degraded_subchecks')
        if isinstance(raw_deg, (list, tuple)):
            degraded = []
            for item in raw_deg:
                norm_sc = _normalize_subcheck_entry(item)
                if norm_sc is not None:
                    degraded.append(norm_sc)
            bucket['pending_work']['last_degraded_subchecks'] = degraded

    return bucket


class _LoadMethod:
    """Descriptor allowing ``CharacterProgressStore.load(path)`` AND ``store.load()``."""

    def __get__(self, obj: Any, objtype: Any = None) -> Any:
        if obj is None:
            return objtype._load_classmethod
        return obj._load_instance


class CharacterProgressStore:
    """Per-GUID persistent character progress store with atomic JSON persistence."""

    load = _LoadMethod()

    def __init__(
        self,
        path: Path | str | None = DEFAULT_CHAR_PROGRESS_PATH,
        *,
        characters: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        self._characters: dict[str, dict[str, Any]] = {}
        if characters:
            for raw_guid, entry in characters.items():
                norm = normalize_player_guid(raw_guid)
                if norm is not None:
                    self._characters[norm] = _coerce_character_bucket(norm, entry)

    @property
    def path(self) -> Path | None:
        return self._path

    @staticmethod
    def _parse_store_payload(raw: Any) -> dict[str, dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        if not isinstance(raw, dict):
            return buckets
        chars = raw.get('characters')
        if not isinstance(chars, dict):
            chars = raw.get('by_guid')
        if not isinstance(chars, dict):
            return buckets
        for raw_guid, entry in chars.items():
            if raw_guid == _LEGACY_UNSCOPED_BUCKET:
                continue
            norm = normalize_player_guid(raw_guid)
            if norm is None:
                continue
            buckets[norm] = _coerce_character_bucket(norm, entry)
        return buckets

    @classmethod
    def _load_classmethod(
        cls,
        path: Path | str = DEFAULT_CHAR_PROGRESS_PATH,
    ) -> 'CharacterProgressStore':
        store = cls(path=path)
        return store._load_instance(path=path)

    def _load_instance(
        self,
        path: Path | str | None = None,
    ) -> 'CharacterProgressStore':
        target = Path(path) if path is not None else self._path
        if target is None:
            raise ValueError('no persistence path configured for CharacterProgressStore')
        self._path = target
        if not target.is_file():
            self._characters = {}
            return self
        raw = json.loads(target.read_text(encoding='utf-8'))
        self._characters = self._parse_store_payload(raw)
        return self

    def list_guids(self) -> tuple[str, ...]:
        """Return sorted canonical ``player_guid`` keys currently tracked in this store."""
        return tuple(sorted(self._characters.keys()))

    def get(self, player_guid: Any, *, create: bool = False) -> dict[str, Any] | None:
        """Return a deep copy of ``player_guid``'s progress bucket, or ``None`` if absent."""
        norm = normalize_player_guid(player_guid)
        if norm is None:
            if create:
                raise ValueError(f'invalid player_guid for CharacterProgressStore.get: {player_guid!r}')
            return None
        existing = self._characters.get(norm)
        if existing is None:
            if not create:
                return None
            existing = default_character_progress(norm)
            self._characters[norm] = existing
        return copy.deepcopy(existing)

    def _require_bucket(self, player_guid: Any) -> tuple[str, dict[str, Any]]:
        norm = normalize_player_guid(player_guid)
        if norm is None:
            raise ValueError(f'invalid player_guid for CharacterProgressStore: {player_guid!r}')
        bucket = self._characters.get(norm)
        if bucket is None:
            bucket = default_character_progress(norm)
            self._characters[norm] = bucket
        return norm, bucket

    def update(
        self,
        player_guid: Any,
        *,
        identity: dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        milestones: dict[str, Any] | None = None,
        safety: dict[str, Any] | None = None,
        pending_work: dict[str, Any] | None = None,
        updated_at: float | None = None,
        auto_save: bool = False,
    ) -> dict[str, Any]:
        """Merge structured updates into ``player_guid``'s isolated bucket."""
        norm, bucket = self._require_bucket(player_guid)

        if identity:
            for key, val in identity.items():
                if key == 'player_guid':
                    continue
                if key in ('char_name', 'class_name'):
                    bucket['identity'][key] = None if val is None else str(val)
                elif key == 'updated_at' and isinstance(val, (int, float)) and not isinstance(val, bool):
                    bucket['identity']['updated_at'] = round(float(val), 2)
                else:
                    bucket['identity'][key] = copy.deepcopy(val)

        if state:
            for key, val in state.items():
                if key in ('level', 'xp', 'xp_max', 'zone_hash'):
                    if val is None:
                        bucket['state'][key] = None
                    elif isinstance(val, (int, float)) and not isinstance(val, bool):
                        bucket['state'][key] = int(val)
                elif key == 'last_safe_world_xyz':
                    bucket['state']['last_safe_world_xyz'] = _normalize_world_xyz(val)
                elif key in ('current_stage_id', 'last_terminal_state'):
                    bucket['state'][key] = None if val is None else str(val)
                else:
                    bucket['state'][key] = copy.deepcopy(val)

        if milestones:
            for key, val in milestones.items():
                if key == 'unlocked_flights':
                    bucket['milestones']['unlocked_flights'] = _normalize_flights(val)
                elif key == 'riding_skill_level':
                    bucket['milestones']['riding_skill_level'] = _normalize_riding_skill(val)
                elif key == 'mount_owned':
                    bucket['milestones']['mount_owned'] = bool(val)
                elif key in ('last_trained_level', 'last_mail_level', 'action_bar_synced_level'):
                    if val is None:
                        bucket['milestones'][key] = None
                    elif isinstance(val, (int, float)) and not isinstance(val, bool):
                        bucket['milestones'][key] = int(val)
                elif key == 'hearthstone_hub_key':
                    bucket['milestones']['hearthstone_hub_key'] = None if val is None else str(val)
                else:
                    bucket['milestones'][key] = copy.deepcopy(val)

        if safety:
            for key, val in safety.items():
                if key == 'baseline_max_health':
                    if val is None:
                        bucket['safety']['baseline_max_health'] = None
                    elif isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 1:
                        bucket['safety']['baseline_max_health'] = int(val)
                elif key == 'recent_deaths':
                    deaths = []
                    if isinstance(val, (list, tuple)):
                        for item in val:
                            rec = _normalize_death_record(item)
                            if rec is not None:
                                deaths.append(rec)
                    deaths.sort(key=lambda r: r['ts'])
                    bucket['safety']['recent_deaths'] = deaths
                elif key == 'pending_recovery_reason':
                    bucket['safety']['pending_recovery_reason'] = None if val is None else str(val)
                else:
                    bucket['safety'][key] = copy.deepcopy(val)

        if pending_work:
            for key, val in pending_work.items():
                if key == 'pending_town_steps':
                    bucket['pending_work']['pending_town_steps'] = (
                        [copy.deepcopy(s) for s in val if s is not None]
                        if isinstance(val, (list, tuple))
                        else []
                    )
                elif key == 'last_degraded_subchecks':
                    degraded = []
                    if isinstance(val, (list, tuple)):
                        for item in val:
                            norm_sc = _normalize_subcheck_entry(item)
                            if norm_sc is not None:
                                degraded.append(norm_sc)
                    bucket['pending_work']['last_degraded_subchecks'] = degraded
                else:
                    bucket['pending_work'][key] = copy.deepcopy(val)

        bucket['identity']['player_guid'] = norm
        ts_now = time.time() if updated_at is None else float(updated_at)
        bucket['identity']['updated_at'] = round(ts_now, 2)

        if auto_save and self._path is not None:
            self.save()
        return copy.deepcopy(bucket)

    def record_death(
        self,
        player_guid: Any,
        *,
        ts: float | None = None,
        reason: str | None = None,
        zone_hash: int | None = None,
        world_xyz: Any = None,
        max_records: int = 32,
        window_s: float | None = None,
        auto_save: bool = False,
    ) -> dict[str, Any]:
        """Append a death timestamp/record for cross-restart HR-028 15-min death guard."""
        _norm, bucket = self._require_bucket(player_guid)
        now_ts = round(float(time.time() if ts is None else ts), 2)
        entry: dict[str, Any] = {'ts': now_ts}
        if reason is not None:
            entry['reason'] = str(reason)
        if zone_hash is not None and not isinstance(zone_hash, bool):
            entry['zone_hash'] = int(zone_hash)
        xyz = _normalize_world_xyz(world_xyz)
        if xyz is not None:
            entry['world_xyz'] = xyz

        deaths = list(bucket['safety'].get('recent_deaths') or ())
        deaths.append(entry)
        if window_s is not None and float(window_s) > 0:
            cutoff = now_ts - float(window_s)
            deaths = [d for d in deaths if float(d.get('ts', 0.0)) >= cutoff]
        deaths.sort(key=lambda r: float(r.get('ts', 0.0)))
        if max_records > 0 and len(deaths) > int(max_records):
            deaths = deaths[-int(max_records):]

        bucket['safety']['recent_deaths'] = deaths
        bucket['identity']['updated_at'] = now_ts
        if auto_save and self._path is not None:
            self.save()
        return copy.deepcopy(bucket)

    def get_recent_deaths(
        self,
        player_guid: Any,
        *,
        window_s: float = HR028_DEATH_WINDOW_S,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return death records for ``player_guid`` within the last ``window_s`` seconds."""
        bucket = self.get(player_guid, create=False)
        if bucket is None:
            return []
        ref_now = float(time.time() if now is None else now)
        cutoff = ref_now - float(window_s)
        return [
            copy.deepcopy(d)
            for d in (bucket['safety'].get('recent_deaths') or ())
            if float(d.get('ts', 0.0)) >= cutoff
        ]

    def record_degraded_subchecks(
        self,
        player_guid: Any,
        subchecks: Any,
        *,
        action: str | None = None,
        ts: float | None = None,
        auto_save: bool = False,
    ) -> dict[str, Any]:
        """Persist the latest degraded subchecks for ``player_guid`` in ``pending_work``."""
        _norm, bucket = self._require_bucket(player_guid)
        now_ts = round(float(time.time() if ts is None else ts), 2)

        raw_list: Iterable[Any]
        effective_action = action
        if isinstance(subchecks, dict) and 'subchecks' in subchecks:
            if effective_action is None and subchecks.get('action'):
                effective_action = str(subchecks['action'])
            raw_list = [
                sc for sc in (subchecks.get('subchecks') or ())
                if isinstance(sc, dict) and not sc.get('ok', False)
            ]
        elif isinstance(subchecks, (list, tuple)):
            raw_list = subchecks
        else:
            raw_list = ()

        normalized = []
        for item in raw_list:
            rec = _normalize_subcheck_entry(item, default_action=effective_action, default_ts=now_ts)
            if rec is not None:
                normalized.append(rec)

        bucket['pending_work']['last_degraded_subchecks'] = normalized
        bucket['identity']['updated_at'] = now_ts
        if auto_save and self._path is not None:
            self.save()
        return copy.deepcopy(bucket)

    def import_legacy_caches(
        self,
        *,
        baselines_path: Path | str | None = DEFAULT_LEGACY_BASELINES_PATH,
        flight_unlocks_path: Path | str | None = DEFAULT_LEGACY_FLIGHT_UNLOCKS_PATH,
        overwrite_existing: bool = False,
        auto_save: bool = False,
    ) -> dict[str, Any]:
        """Read-only one-way import/merge from legacy ``char_baselines.json`` & ``flight_unlocks.json``.

        Never modifies or deletes legacy cache files, and never imports unscoped
        ``__default__`` or invalid/mock GUID buckets.
        """
        imported_guids: set[str] = set()
        baselines_imported = 0
        flights_imported = 0
        sources_read: list[str] = []

        if baselines_path is not None:
            bp = Path(baselines_path)
            if bp.is_file():
                sources_read.append(str(bp))
                raw_b = json.loads(bp.read_text(encoding='utf-8'))
                chars = raw_b.get('characters') if isinstance(raw_b, dict) else None
                if isinstance(chars, dict):
                    for raw_guid, entry in chars.items():
                        norm = normalize_player_guid(raw_guid)
                        if norm is None or not isinstance(entry, dict):
                            continue
                        _, bucket = self._require_bucket(norm)
                        touched = False
                        raw_bmh = entry.get('baseline_max_health')
                        if isinstance(raw_bmh, (int, float)) and not isinstance(raw_bmh, bool) and int(raw_bmh) > 1:
                            if overwrite_existing or bucket['safety']['baseline_max_health'] is None:
                                bucket['safety']['baseline_max_health'] = int(raw_bmh)
                                touched = True
                        raw_mail = entry.get('last_mail_level')
                        if isinstance(raw_mail, (int, float)) and not isinstance(raw_mail, bool) and int(raw_mail) > 0:
                            cur_mail = bucket['milestones']['last_mail_level']
                            if overwrite_existing or cur_mail is None or int(raw_mail) > int(cur_mail):
                                bucket['milestones']['last_mail_level'] = int(raw_mail)
                                touched = True
                        raw_upd = entry.get('updated_at')
                        if (
                            bucket['identity']['updated_at'] is None
                            and isinstance(raw_upd, (int, float))
                            and not isinstance(raw_upd, bool)
                        ):
                            bucket['identity']['updated_at'] = round(float(raw_upd), 2)
                        if touched:
                            imported_guids.add(norm)
                            baselines_imported += 1

        if flight_unlocks_path is not None:
            fp = Path(flight_unlocks_path)
            if fp.is_file():
                sources_read.append(str(fp))
                raw_f = json.loads(fp.read_text(encoding='utf-8'))
                by_guid = raw_f.get('by_guid') if isinstance(raw_f, dict) else None
                if isinstance(by_guid, dict):
                    for raw_guid, entry in by_guid.items():
                        if raw_guid == _LEGACY_UNSCOPED_BUCKET:
                            continue
                        norm = normalize_player_guid(raw_guid)
                        if norm is None:
                            continue
                        items = (
                            entry.get('unlocked_flight_masters')
                            if isinstance(entry, dict)
                            else entry
                        )
                        if not isinstance(items, (list, tuple, set)):
                            continue
                        norm_items = _normalize_flights(items)
                        if not norm_items:
                            continue
                        _, bucket = self._require_bucket(norm)
                        if overwrite_existing:
                            bucket['milestones']['unlocked_flights'] = norm_items
                        else:
                            merged = set(bucket['milestones'].get('unlocked_flights') or ()) | set(norm_items)
                            bucket['milestones']['unlocked_flights'] = sorted(merged)
                        imported_guids.add(norm)
                        flights_imported += 1

        if auto_save and self._path is not None:
            self.save()

        return {
            'imported_guids': sorted(imported_guids),
            'baselines_imported': baselines_imported,
            'flights_imported': flights_imported,
            'sources_read': sources_read,
        }

    def save(self, path: Path | str | None = None) -> Path:
        """Atomically persist all per-GUID buckets via temp file + ``os.replace``."""
        target = Path(path) if path is not None else self._path
        if target is None:
            raise ValueError('no persistence path configured for CharacterProgressStore')
        self._path = target
        target.parent.mkdir(parents=True, exist_ok=True)

        merged: dict[str, dict[str, Any]] = {}
        if target.is_file():
            try:
                existing_raw = json.loads(target.read_text(encoding='utf-8'))
                merged = self._parse_store_payload(existing_raw)
            except Exception:
                merged = {}

        for guid_key, bucket in self._characters.items():
            merged[guid_key] = _coerce_character_bucket(guid_key, bucket)

        payload = {
            'schema_version': CHAR_PROGRESS_SCHEMA_VERSION,
            'version': CHAR_PROGRESS_SCHEMA_VERSION,
            'characters': {k: merged[k] for k in sorted(merged.keys())},
        }
        encoded = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + '\n'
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


def import_legacy_caches(
    store: CharacterProgressStore | None = None,
    *,
    store_path: Path | str = DEFAULT_CHAR_PROGRESS_PATH,
    baselines_path: Path | str | None = DEFAULT_LEGACY_BASELINES_PATH,
    flight_unlocks_path: Path | str | None = DEFAULT_LEGACY_FLIGHT_UNLOCKS_PATH,
    overwrite_existing: bool = False,
    save: bool = False,
) -> dict[str, Any]:
    """Module-level helper to import legacy ``char_baselines.json`` & ``flight_unlocks.json``."""
    target_store = store if store is not None else CharacterProgressStore.load(store_path)
    summary = target_store.import_legacy_caches(
        baselines_path=baselines_path,
        flight_unlocks_path=flight_unlocks_path,
        overwrite_existing=overwrite_existing,
        auto_save=save,
    )
    summary['store'] = target_store
    return summary
