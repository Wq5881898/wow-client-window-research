"""Zero-intrusion per-GUID 9-Metric Efficiency Ledger (Phase 3B).

Provides:
  - Append-only JSONL ledger per character GUID:
    ``.cache/wowclient/campaign_ledger_<guid>.jsonl``
    with atomic UTF-8 line append and corrupt/partial-line tolerance on read.
  - Canonical ``LedgerEvent`` schema reusing ``TerminalState`` / ``ActionReceipt``
    from ``wowclient.receipts`` and ``normalize_player_guid`` from
    ``wowclient.char_progress`` (HR-033: zero duplicate enums).
  - Historical report backfill parser (``parse_field_report_to_event`` and
    ``scan_historical_reports``) covering ``results/`` and ``.cache/desktop-check/``
    (``field_*/report.json``, ``sell_junk_*/report.json``, ``town_*/report.json``,
    ``fly_*/report.json``, ``boat_*/report.json``, ``recover_*/report.json``,
    and top-level ``asf_*.json``) with idempotent deduplication.
  - 9-Metric Efficiency Aggregator (``compute_campaign_metrics``) with explicit
    zero-division guards (returning ``None`` whenever a metric denominator is 0),
    stage/zone/event-type breakdowns, and Markdown table formatter
    (``format_metrics_markdown``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import statistics
import time
from typing import Any, Iterable, Mapping, Optional, Sequence

from .campaign import load_campaign_stages, resolve_stage_for_level
from .char_progress import normalize_player_guid
from .receipts import (
    TERMINAL_STATES,
    ActionReceipt,
    TerminalState,
    classify_field_terminal_state,
)
from .zone_registry import get_zone_spec


REPO_ROOT: Path = Path(__file__).resolve().parents[2]
DEFAULT_LEDGER_DIR: Path = REPO_ROOT / '.cache' / 'wowclient'
DEFAULT_REPORT_DIRS: tuple[Path, ...] = (
    REPO_ROOT / 'results',
    REPO_ROOT / '.cache' / 'desktop-check',
)
DEFAULT_ASF_GUID: str = '0x000000000000000F'

LEDGER_EVENT_TYPES: frozenset[str] = frozenset({
    'field_session',
    'town_visit',
    'transit',
    'recovery',
    'manual_intervention',
    'campaign_step',
})

RECEIPT_STATUSES: frozenset[str] = frozenset({'ok', 'degraded', 'failed'})

# Max report size (bytes) read during broad directory scans so multi-dozen-MB
# calibration traces (e.g. fourway_continuous / corridor) do not stall scans.
MAX_SCAN_REPORT_BYTES: int = 12 * 1024 * 1024

# Phase-name classifications derived from live owner.py / field_session.py /
# recovery.py / town.py phase_seconds payloads.
_PRODUCTIVE_FIELD_PHASES: frozenset[str] = frozenset({
    'patrol_leg',
    'patrol_fight',
    'loot',
    'rest',
    'combat',
    'approach',
    'grind',
})

_NON_PRODUCTIVE_PHASES: frozenset[str] = frozenset({
    'ghost_to_corpse',
    'corpse_popup_accept',
    'corpse_popup_countdown',
    'release_spirit_servo',
    'ghost_prealign_exit',
    'live_corpse_exit',
    'guard_standby',
    'certify_quiet_survival',
    'safe_menu_logout',
    'safe_finish_ambush_defense',
    'world_entry_preflight',
    'world_entry_wait_frames',
    'boat_water_escape',
    'river_return_east_bank',
    'stuck_recovery',
    'idle',
    'guard_wait',
    'retry_wait',
    'dead',
    'stuck',
})

_TOWN_PHASE_KEYS: frozenset[str] = frozenset({
    'town_sell_scan',
    'town_sell_junk',
    'town_repair_after_sell',
    'town_open_trainer',
    'town_filter_trainer',
    'town_train_spells',
    'town_open_bind_gossip',
    'town_confirm_bind_popup',
    'town_close_taxi_frame',
    'town_wait_patrolling_npc',
    'talents_open_frame',
    'talents_select_tab_3',
    'talents_close_frame',
    'spellbook_bind',
    'mail_open',
    'mail_take',
})

_RECOVERY_PHASE_KEYS: frozenset[str] = frozenset({
    'ghost_to_corpse',
    'corpse_popup_accept',
    'corpse_popup_countdown',
    'release_spirit_servo',
    'ghost_prealign_exit',
    'live_corpse_exit',
})

_CALIBRATION_DIR_PREFIXES: tuple[str, ...] = (
    'fourway_continuous',
    'corridor_',
    'road_gain_',
    'road_survey_',
    'shore_three_',
    'if_ramp_',
    'mage_ramp_',
    'client_baseline_',
    'client_cursor_',
    'client_approach_',
    'client_facing_',
    'client_four_',
    'client_image_',
    'api_lint',
)

_NON_RUN_FILENAMES: frozenset[str] = frozenset({
    'api_lint.json',
    'wowclient_current.json',
    'tower_pos_check.json',
    'adaptive_hunt_preflight.json',
})

_SUCCESS_RESULTS_BY_TYPE: dict[str, frozenset[str]] = {
    'field_session': frozenset({
        'time_budget_complete',
        'target_level_reached',
        'max_laps_complete',
        'stopped_by_command',
        'completed',
        'ok',
        'task_completed',
    }),
    'town_visit': frozenset({
        'sold_junk',
        'nothing_to_sell',
        'completed',
        'trained',
        'no_trainable_spells',
        'unlocked',
        'already_unlocked',
        'unlocked_unverified_close',
        'bound',
        'already_bound',
        'applied',
        'no_unspent_talents',
        'equipped',
        'mail_empty',
        'ok',
    }),
    'transit': frozenset({
        'arrival_confirmed',
        'arrived',
        'completed',
        'stop_condition',
        'ok',
        'already_at_destination',
    }),
    'recovery': frozenset({
        'revived_safe',
        'revived_unverified',
        'accept_ready',
        'recovered',
        'recovery_completed',
        'resurrected',
        'alive',
        'completed',
        'ok',
    }),
    'campaign_step': frozenset({
        'completed',
        'ok',
        'task_completed',
        'time_budget_complete',
        'target_level_reached',
    }),
    'manual_intervention': frozenset({'ok', 'completed', 'recorded'}),
}

_FAILED_RECOVERY_RESULTS: frozenset[str] = frozenset({
    'exit_combat_unresolved',
    'recovery_failed',
    'corpse_recovery_failed',
    'corpse_path_unavailable',
    'release_failed',
    'player_dead',
    'death_loop_repair_required',
    'timeout',
    'failed',
})

_ZONE_HINTS: tuple[tuple[str, str], ...] = (
    ('northshire', 'elwynn-forest'),
    ('elwynn', 'elwynn-forest'),
    ('goldshire', 'elwynn-forest'),
    ('stormwind', 'stormwind'),
    ('_sw_', 'stormwind'),
    ('westfall', 'westfall'),
    ('sentinel', 'westfall'),
    ('duskwood', 'duskwood'),
    ('darkshire', 'duskwood'),
    ('wetlands', 'wetlands'),
    ('menethil', 'wetlands'),
    ('baradin', 'wetlands'),
    ('ironforge', 'ironforge'),
    ('dun_morogh', 'dun-morogh'),
    ('stv', 'stranglethorn'),
    ('stranglethorn', 'stranglethorn'),
    ('nesingwary', 'stranglethorn'),
    ('rebel_camp', 'stranglethorn'),
    ('rebel-camp', 'stranglethorn'),
    ('dustwallow', 'dustwallow'),
    ('theramore', 'dustwallow'),
    ('tanaris', 'tanaris'),
    ('gadgetzan', 'tanaris'),
    ('wpl', 'western-plaguelands'),
    ('sorrowhill', 'western-plaguelands'),
    ('western_plaguelands', 'western-plaguelands'),
    ('winterspring', 'winterspring'),
    ('everlook', 'winterspring'),
)

_NS_TIMESTAMP_RE = re.compile(r'(?:^|_)(\d{18,19})(?:$|_)')
_ATLAS_EVENT_RUN_RE = re.compile(r'^(.+?_\d{15,20})_[a-zA-Z]+_\d+$')


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if out == out else default


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _coerce_terminal_state(value: Any) -> Optional[TerminalState]:
    if value is None or value == '':
        return None
    if isinstance(value, TerminalState):
        return value
    text = str(value).strip()
    if text in TERMINAL_STATES:
        return TerminalState(text)
    return None


def _coerce_receipt_status(value: Any) -> Optional[str]:
    if value is None or value == '':
        return None
    text = str(value).strip().lower()
    if text in RECEIPT_STATUSES:
        return text
    return None


def _normalize_source_report(path: Path | str | None, base_dir: Path | str | None = None) -> Optional[str]:
    if path is None:
        return None
    text = str(path).strip()
    if not text:
        return None
    p = Path(text)
    root = Path(base_dir) if base_dir is not None else REPO_ROOT
    try:
        rel = p.resolve().relative_to(root.resolve())
        return rel.as_posix()
    except Exception:
        return text.replace('\\', '/')


def ledger_path_for_guid(
    player_guid: Any,
    ledger_dir: Path | str = DEFAULT_LEDGER_DIR,
) -> Path:
    """Return canonical per-GUID JSONL path: ``campaign_ledger_<guid>.jsonl``."""
    norm = normalize_player_guid(player_guid)
    if norm is None:
        raise ValueError(f'invalid player_guid for metrics ledger: {player_guid!r}')
    safe_guid = re.sub(r'[^A-Za-z0-9_.-]+', '_', norm)
    return Path(ledger_dir) / f'campaign_ledger_{safe_guid}.jsonl'


@dataclass
class LedgerEvent:
    """Canonical efficiency-ledger event row (append-only JSONL record)."""

    ts: float
    player_guid: str
    event_type: str
    stage_id: Optional[str] = None
    zone_key: Optional[str] = None
    profile: Optional[str] = None
    duration_s: float = 0.0
    active_combat_s: float = 0.0
    xp_gain: int = 0
    kills: int = 0
    deaths: int = 0
    retreats: int = 0
    non_productive_s: float = 0.0
    ok: bool = True
    terminal_state: Optional[TerminalState | str] = None
    receipt_status: Optional[str] = None
    source_report: Optional[str] = None
    notes: str = ''
    # Optional backfill / analytics metadata (omitted or defaulted gracefully).
    run_id: Optional[str] = None
    started_wall: Optional[float] = None
    level_start: Optional[int] = None
    level_end: Optional[int] = None
    safe_terminal: Optional[bool] = None
    menu_button_inactive: bool = False
    first_attempt: Optional[bool] = None
    dedup_key: Optional[str] = None

    def __post_init__(self) -> None:
        norm_guid = normalize_player_guid(self.player_guid)
        if norm_guid is None:
            raise ValueError(f'invalid player_guid in LedgerEvent: {self.player_guid!r}')
        self.player_guid = norm_guid

        et = str(self.event_type or '').strip()
        if et not in LEDGER_EVENT_TYPES:
            raise ValueError(
                f'invalid event_type {self.event_type!r}; expected one of {sorted(LEDGER_EVENT_TYPES)}'
            )
        self.event_type = et

        self.ts = max(0.0, _safe_float(self.ts, 0.0))
        self.duration_s = max(0.0, _safe_float(self.duration_s, 0.0))
        self.active_combat_s = max(0.0, _safe_float(self.active_combat_s, 0.0))
        self.xp_gain = max(0, _safe_int(self.xp_gain, 0))
        self.kills = max(0, _safe_int(self.kills, 0))
        self.deaths = max(0, _safe_int(self.deaths, 0))
        self.retreats = max(0, _safe_int(self.retreats, 0))
        self.non_productive_s = max(0.0, _safe_float(self.non_productive_s, 0.0))
        if self.duration_s > 0.0 and self.non_productive_s > self.duration_s:
            self.non_productive_s = self.duration_s
        self.ok = bool(self.ok)

        if self.terminal_state is not None:
            coerced = _coerce_terminal_state(self.terminal_state)
            if coerced is None:
                raise ValueError(f'invalid terminal_state: {self.terminal_state!r}')
            self.terminal_state = coerced

        if self.receipt_status is not None and self.receipt_status != '':
            coerced_rs = _coerce_receipt_status(self.receipt_status)
            if coerced_rs is None:
                raise ValueError(f'invalid receipt_status: {self.receipt_status!r}')
            self.receipt_status = coerced_rs
        else:
            self.receipt_status = None

        self.stage_id = str(self.stage_id).strip() if self.stage_id else None
        self.zone_key = str(self.zone_key).strip().lower() if self.zone_key else None
        self.profile = str(self.profile).strip() if self.profile else None
        self.source_report = str(self.source_report).strip() if self.source_report else None
        self.notes = str(self.notes or '')
        self.run_id = str(self.run_id).strip() if self.run_id else None
        self.started_wall = (
            _safe_float(self.started_wall, 0.0)
            if self.started_wall is not None and not isinstance(self.started_wall, bool)
            else None
        )
        self.level_start = _safe_int(self.level_start, 0) if self.level_start is not None else None
        self.level_end = _safe_int(self.level_end, 0) if self.level_end is not None else None
        self.safe_terminal = None if self.safe_terminal is None else bool(self.safe_terminal)
        self.menu_button_inactive = bool(self.menu_button_inactive)
        self.first_attempt = None if self.first_attempt is None else bool(self.first_attempt)
        if not self.dedup_key:
            self.dedup_key = self.compute_dedup_key()

    def compute_dedup_key(self) -> Optional[str]:
        """Compute deterministic idempotency key from ``(run_id, started_wall)`` or ``source_report``."""
        if self.run_id and self.started_wall is not None and self.started_wall > 0:
            return f'run:{self.run_id}:{round(self.started_wall, 2)}'
        if self.run_id:
            return f'run:{self.run_id}'
        if self.source_report:
            return f'source:{self.source_report}'
        return None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'ts': round(self.ts, 3),
            'player_guid': self.player_guid,
            'event_type': self.event_type,
            'stage_id': self.stage_id,
            'zone_key': self.zone_key,
            'profile': self.profile,
            'duration_s': round(self.duration_s, 3),
            'active_combat_s': round(self.active_combat_s, 3),
            'xp_gain': int(self.xp_gain),
            'kills': int(self.kills),
            'deaths': int(self.deaths),
            'retreats': int(self.retreats),
            'non_productive_s': round(self.non_productive_s, 3),
            'ok': bool(self.ok),
            'terminal_state': (
                self.terminal_state.value if isinstance(self.terminal_state, TerminalState) else None
            ),
            'receipt_status': self.receipt_status,
            'source_report': self.source_report,
            'notes': self.notes,
        }
        if self.run_id is not None:
            payload['run_id'] = self.run_id
        if self.started_wall is not None:
            payload['started_wall'] = round(self.started_wall, 3)
        if self.level_start is not None:
            payload['level_start'] = int(self.level_start)
        if self.level_end is not None:
            payload['level_end'] = int(self.level_end)
        if self.safe_terminal is not None:
            payload['safe_terminal'] = bool(self.safe_terminal)
        if self.menu_button_inactive:
            payload['menu_button_inactive'] = True
        if self.first_attempt is not None:
            payload['first_attempt'] = bool(self.first_attempt)
        if self.dedup_key is not None:
            payload['dedup_key'] = self.dedup_key
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> 'LedgerEvent':
        if not isinstance(raw, Mapping):
            raise ValueError('LedgerEvent.from_dict expects a mapping')
        return cls(
            ts=_safe_float(raw.get('ts'), 0.0),
            player_guid=raw.get('player_guid'),
            event_type=str(raw.get('event_type') or ''),
            stage_id=raw.get('stage_id'),
            zone_key=raw.get('zone_key'),
            profile=raw.get('profile'),
            duration_s=_safe_float(raw.get('duration_s'), 0.0),
            active_combat_s=_safe_float(raw.get('active_combat_s'), 0.0),
            xp_gain=_safe_int(raw.get('xp_gain'), 0),
            kills=_safe_int(raw.get('kills'), 0),
            deaths=_safe_int(raw.get('deaths'), 0),
            retreats=_safe_int(raw.get('retreats'), 0),
            non_productive_s=_safe_float(raw.get('non_productive_s'), 0.0),
            ok=bool(raw.get('ok', True)),
            terminal_state=_coerce_terminal_state(raw.get('terminal_state')),
            receipt_status=_coerce_receipt_status(raw.get('receipt_status')),
            source_report=raw.get('source_report'),
            notes=str(raw.get('notes') or ''),
            run_id=raw.get('run_id'),
            started_wall=raw.get('started_wall'),
            level_start=raw.get('level_start'),
            level_end=raw.get('level_end'),
            safe_terminal=raw.get('safe_terminal'),
            menu_button_inactive=bool(raw.get('menu_button_inactive', False)),
            first_attempt=raw.get('first_attempt'),
            dedup_key=raw.get('dedup_key'),
        )

    @classmethod
    def from_receipt(
        cls,
        receipt: ActionReceipt,
        *,
        player_guid: Any,
        event_type: str,
        ts: Optional[float] = None,
        stage_id: Optional[str] = None,
        zone_key: Optional[str] = None,
        profile: Optional[str] = None,
        duration_s: float = 0.0,
        active_combat_s: float = 0.0,
        xp_gain: int = 0,
        kills: int = 0,
        deaths: int = 0,
        retreats: int = 0,
        non_productive_s: float = 0.0,
        source_report: Optional[str] = None,
        notes: str = '',
        first_attempt: Optional[bool] = None,
    ) -> 'LedgerEvent':
        """Build a ``LedgerEvent`` directly from a canonical ``ActionReceipt`` (HR-033)."""
        return cls(
            ts=time.time() if ts is None else ts,
            player_guid=player_guid,
            event_type=event_type,
            stage_id=stage_id,
            zone_key=zone_key,
            profile=profile,
            duration_s=duration_s,
            active_combat_s=active_combat_s,
            xp_gain=xp_gain,
            kills=kills,
            deaths=deaths,
            retreats=retreats,
            non_productive_s=non_productive_s,
            ok=receipt.ok,
            terminal_state=receipt.terminal_state,
            receipt_status=receipt.status,
            source_report=source_report,
            notes=notes or receipt.reason,
            first_attempt=first_attempt,
        )


def _event_identity_tokens(ev: LedgerEvent) -> set[str]:
    """Return all identity tokens that match duplicates of ``ev``."""
    tokens: set[str] = set()
    if ev.dedup_key:
        tokens.add(ev.dedup_key)
    if ev.run_id:
        tokens.add(f'run:{ev.run_id}')
        if ev.started_wall is not None and ev.started_wall > 0:
            tokens.add(f'run:{ev.run_id}:{round(ev.started_wall, 2)}')
    if ev.source_report:
        tokens.add(f'source:{ev.source_report}')
    return tokens


def record_ledger_event(
    event: LedgerEvent | Mapping[str, Any],
    ledger_dir: Path | str = DEFAULT_LEDGER_DIR,
    *,
    skip_duplicate: bool = False,
) -> Path:
    """Atomically append a single ``LedgerEvent`` JSONL line to the character's ledger.

    Uses ``os.makedirs(..., exist_ok=True)`` and a single UTF-8 encoded binary write
    with flush + fsync so partial writes are avoided even under concurrent readers.
    """
    ev = event if isinstance(event, LedgerEvent) else LedgerEvent.from_dict(event)
    path = ledger_path_for_guid(ev.player_guid, ledger_dir=ledger_dir)
    os.makedirs(path.parent, exist_ok=True)

    if skip_duplicate and path.is_file():
        ev_tokens = _event_identity_tokens(ev)
        if ev_tokens:
            existing = read_ledger_events(ev.player_guid, ledger_dir=ledger_dir)
            seen: set[str] = set()
            for row in existing:
                seen.update(_event_identity_tokens(row))
            if ev_tokens & seen:
                return path

    line = (json.dumps(ev.to_dict(), ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
    with open(path, 'ab') as fh:
        fh.write(line)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    return path


def read_ledger_events(
    player_guid: Any,
    ledger_dir: Path | str = DEFAULT_LEDGER_DIR,
    *,
    since_ts: Optional[float] = None,
    event_types: Optional[Iterable[str]] = None,
    deduplicate: bool = False,
) -> list[LedgerEvent]:
    """Read events from ``campaign_ledger_<guid>.jsonl`` safely.

    Silently skips blank lines and partial/corrupt trailing (or mid-file) lines
    rather than crashing, preserving all valid records.
    """
    path = ledger_path_for_guid(player_guid, ledger_dir=ledger_dir)
    if not path.is_file():
        return []

    allowed_types: Optional[set[str]] = None
    if event_types is not None:
        allowed_types = {str(t).strip() for t in event_types if str(t or '').strip()}

    out: list[LedgerEvent] = []
    seen_tokens: set[str] = set()

    with open(path, 'rb') as fh:
        for raw_line in fh:
            line = raw_line.decode('utf-8', errors='replace').strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if not isinstance(parsed, dict):
                    continue
                ev = LedgerEvent.from_dict(parsed)
            except Exception:
                # Corrupt/truncated JSONL line -> skip safely.
                continue

            if since_ts is not None and ev.ts < since_ts:
                continue
            if allowed_types is not None and ev.event_type not in allowed_types:
                continue
            if deduplicate:
                tokens = _event_identity_tokens(ev)
                if tokens and (tokens & seen_tokens):
                    continue
                seen_tokens.update(tokens)
            out.append(ev)

    out.sort(key=lambda e: (e.ts, e.source_report or '', e.run_id or ''))
    return out


# ---------------------------------------------------------------------------
# Historical Report Backfill Parser
# ---------------------------------------------------------------------------

_PROFILE_TO_STAGE_CACHE: dict[str, tuple[str, str]] | None = None


def _get_profile_stage_map() -> dict[str, tuple[str, str]]:
    global _PROFILE_TO_STAGE_CACHE
    if _PROFILE_TO_STAGE_CACHE is not None:
        return _PROFILE_TO_STAGE_CACHE
    mapping: dict[str, tuple[str, str]] = {}
    try:
        idx = load_campaign_stages()
        for stage in idx.stages:
            if stage.field_profile:
                mapping[stage.field_profile.strip().lower()] = (stage.stage_id, stage.zone_key)
    except Exception:
        pass
    _PROFILE_TO_STAGE_CACHE = mapping
    return mapping


def _extract_player_guid(data: Mapping[str, Any]) -> Optional[str]:
    """Extract and normalize ``player_guid`` from all known wowclient report layouts."""
    direct = normalize_player_guid(data.get('player_guid'))
    if direct:
        return direct

    def _from_mapping(obj: Any) -> Optional[str]:
        if not isinstance(obj, Mapping):
            return None
        g = normalize_player_guid(obj.get('player_guid'))
        if g:
            return g
        for subkey in ('final', 'state', 'before', 'after', 'accepted', 'takeoff', 'durability_guard'):
            sub = obj.get(subkey)
            if isinstance(sub, Mapping):
                g2 = normalize_player_guid(sub.get('player_guid'))
                if g2:
                    return g2
        sf = obj.get('safe_finish') or obj.get('safety')
        if isinstance(sf, Mapping):
            g3 = _from_mapping(sf)
            if g3:
                return g3
        return None

    for key in (
        'durability_guard',
        'final',
        'safe_finish',
        'safety',
        'field_session',
        'entry',
        'enter',
        'sell_junk',
        'fly',
        'boat',
        'hearth',
        'recovery',
        'town',
        'training',
        'unlock_flight_master',
        'bind_hearthstone',
        'apply_talents',
        'walk',
        'dustwallow_to_gadgetzan',
        'interact',
        'armor',
        'state',
    ):
        sub = data.get(key)
        found = _from_mapping(sub)
        if found:
            return found

    patrol = data.get('patrol')
    if isinstance(patrol, Mapping):
        found = _from_mapping(patrol)
        if found:
            return found
    elif isinstance(patrol, list):
        for item in patrol:
            found = _from_mapping(item)
            if found:
                return found

    fs = data.get('field_session')
    if isinstance(fs, Mapping):
        fs_entry = fs.get('entry')
        found = _from_mapping(fs_entry)
        if found:
            return found
        fs_patrol = fs.get('patrol')
        if isinstance(fs_patrol, list):
            for item in fs_patrol:
                found = _from_mapping(item)
                if found:
                    return found
        elif isinstance(fs_patrol, Mapping):
            found = _from_mapping(fs_patrol)
            if found:
                return found

    return None


def _extract_final_telemetry(data: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the best available telemetry snapshot dict (final/state/accepted)."""
    for candidate in (
        data.get('final'),
        (data.get('safe_finish') or {}).get('final') if isinstance(data.get('safe_finish'), Mapping) else None,
        (data.get('safety') or {}).get('final') if isinstance(data.get('safety'), Mapping) else None,
        (data.get('field_session') or {}).get('safety', {}).get('final')
        if isinstance(data.get('field_session'), Mapping)
        and isinstance(data.get('field_session', {}).get('safety'), Mapping)
        else None,
        (data.get('field_session') or {}).get('final')
        if isinstance(data.get('field_session'), Mapping)
        else None,
        (data.get('fly') or {}).get('final') if isinstance(data.get('fly'), Mapping) else None,
        (data.get('boat') or {}).get('final') if isinstance(data.get('boat'), Mapping) else None,
        (data.get('sell_junk') or {}).get('final') if isinstance(data.get('sell_junk'), Mapping) else None,
        (data.get('recovery') or {}).get('final') if isinstance(data.get('recovery'), Mapping) else None,
        (data.get('hearth') or {}).get('state') if isinstance(data.get('hearth'), Mapping) else None,
        data.get('state'),
        (data.get('entry') or {}).get('state') if isinstance(data.get('entry'), Mapping) else None,
    ):
        if isinstance(candidate, Mapping) and candidate:
            return candidate
    patrol = data.get('patrol')
    if isinstance(patrol, Mapping) and isinstance(patrol.get('final'), Mapping):
        return patrol['final']
    if isinstance(patrol, list):
        for item in reversed(patrol):
            if isinstance(item, Mapping) and isinstance(item.get('final'), Mapping):
                return item['final']
    return {}


def _extract_patrol_dicts(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return deduplicated list of patrol summary dicts inside a report."""
    fs = data.get('field_session')
    fs_patrol = fs.get('patrol') if isinstance(fs, Mapping) else None
    top_patrol = data.get('patrol')

    items: list[Mapping[str, Any]] = []
    seen_monos: set[float] = set()

    def _add(p: Any) -> None:
        if not isinstance(p, Mapping):
            return
        if not any(k in p for k in ('elapsed_s', 'fights', 'kills_with_xp', 'xp_total_gain', 'laps', 'start_level')):
            return
        sm = p.get('started_mono')
        if isinstance(sm, (int, float)) and not isinstance(sm, bool):
            key = round(float(sm), 2)
            if key in seen_monos:
                return
            seen_monos.add(key)
        items.append(p)

    # Prefer field_session.patrol list when non-empty (captures multi-patrol runs),
    # then top-level patrol dict (deduped via started_mono).
    if isinstance(fs_patrol, list):
        for item in fs_patrol:
            _add(item)
    elif isinstance(fs_patrol, Mapping):
        _add(fs_patrol)

    if isinstance(top_patrol, list):
        for item in top_patrol:
            _add(item)
    elif isinstance(top_patrol, Mapping):
        _add(top_patrol)

    return items


def _extract_run_id(data: Mapping[str, Any], path: Path) -> Optional[str]:
    run_val = data.get('run')
    if isinstance(run_val, str) and run_val.strip():
        return run_val.strip()

    # Live stdout JSON dumps (asf_*_live.json) embed the run_id inside
    # atlas_hazards.last_event_id, e.g. "field_duskwood_28_29_1798500979733801500_add_5".
    for holder in (data, data.get('field_session')):
        if not isinstance(holder, Mapping):
            continue
        ah = holder.get('atlas_hazards')
        if isinstance(ah, Mapping):
            last_ev = str(ah.get('last_event_id') or '')
            m = _ATLAS_EVENT_RUN_RE.match(last_ev)
            if m:
                return m.group(1)

    if path.name == 'report.json' and path.parent.name:
        if _NS_TIMESTAMP_RE.search(path.parent.name):
            return path.parent.name
    return None


def _extract_timestamp(data: Mapping[str, Any], run_id: Optional[str], path: Path) -> tuple[float, Optional[float]]:
    started_wall_raw = data.get('started_wall')
    if isinstance(started_wall_raw, (int, float)) and not isinstance(started_wall_raw, bool) and started_wall_raw > 1e8:
        sw = float(started_wall_raw)
        return sw, sw

    ts_raw = data.get('ts')
    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool) and ts_raw > 1e8:
        return float(ts_raw), None

    for candidate in (run_id or '', path.parent.name, path.stem):
        m = _NS_TIMESTAMP_RE.search(candidate)
        if m:
            ns_val = int(m.group(1))
            if ns_val > 10**17:
                ts_val = ns_val / 1e9
                return ts_val, ts_val

    try:
        return float(path.stat().st_mtime), None
    except OSError:
        return 0.0, None


def _classify_event_type(data: Mapping[str, Any], path: Path, run_id: Optional[str]) -> Optional[str]:
    """Classify a raw report JSON dict into one of the 6 canonical event types (or None to skip)."""
    explicit = data.get('event_type')
    if isinstance(explicit, str) and explicit in LEDGER_EVENT_TYPES:
        return explicit

    name_l = (run_id or (path.parent.name if path.name == 'report.json' else path.stem)).lower()
    fname_l = path.name.lower()

    if fname_l in _NON_RUN_FILENAMES or fname_l.endswith('_status.json') or fname_l.startswith('capture_failure'):
        return None
    for prefix in _CALIBRATION_DIR_PREFIXES:
        if name_l.startswith(prefix):
            return None

    # 1. Explicit campaign_step
    if 'campaign_step' in data or ('decision' in data and 'action' in data and 'campaign' in name_l):
        return 'campaign_step'

    # 2. Field session (highest signal: field_session wrapper or patrol grind report)
    if isinstance(data.get('field_session'), Mapping):
        return 'field_session'
    if 'profile' in data and ('patrol' in data or 'task_result' in data):
        return 'field_session'
    if name_l.startswith(('field_', 'patrol_')) and ('patrol' in data or 'phase_seconds' in data):
        return 'field_session'

    phase_seconds = data.get('phase_seconds') if isinstance(data.get('phase_seconds'), Mapping) else {}
    phase_keys = set(phase_seconds.keys())

    # 3. Standalone recovery (corpse run / revive / recover / spirit healer)
    raw_res_l = str(data.get('result') or '').strip().lower()
    if isinstance(data.get('recovery'), Mapping) and 'field_session' not in data:
        return 'recovery'
    if 'spirit_healer' in raw_res_l or raw_res_l in ('revived_safe', 'revived_unverified'):
        return 'recovery'
    if any(tok in name_l for tok in ('recover', 'revive', 'corpse', 'asf_rec_')):
        if 'patrol_fight' not in phase_keys and 'patrol_leg' not in phase_keys:
            return 'recovery'

    # 4. Town visit (sell/repair, train, unlock FM, bind hearth, talents, mail, spell bind)
    town_subkeys = (
        'sell_junk',
        'town',
        'training',
        'unlock_flight_master',
        'bind_hearthstone',
        'apply_talents',
        'mail_equip',
        'bind_spells',
    )
    if any(isinstance(data.get(k), Mapping) for k in town_subkeys):
        return 'town_visit'
    if raw_res_l in ('unlocked', 'already_unlocked', 'unlocked_unverified_close', 'sold_junk', 'trained', 'bound'):
        return 'town_visit'
    if any(k in data for k in ('sell_profile', 'sold', 'inn', 'inn_name', 'taxi_node_id', 'climb_tower')):
        return 'town_visit'
    if data.get('action') in ('train-mage', 'sell-junk', 'bind-hearthstone', 'unlock-flight', 'mail-equip'):
        return 'town_visit'
    if phase_keys & _TOWN_PHASE_KEYS:
        return 'town_visit'
    if any(name_l.startswith(p) for p in ('sell_junk_', 'town_', 'theramore_training_', 'unlock_flight_', 'bind_hearthstone_', 'apply_talents_', 'mail_equip_', 'bind_spells_')):
        return 'town_visit'
    if any(tok in name_l for tok in ('_sell_', '_train_', '_bind_', '_unlock_', '_mail_', '_talents_')):
        return 'town_visit'

    # 5. Transit (flight, boat, hearthstone, tram, guarded walk / overland / zone entry)
    transit_subkeys = ('fly', 'boat', 'hearth', 'walk', 'tram', 'dustwallow_to_gadgetzan')
    if any(isinstance(data.get(k), Mapping) for k in transit_subkeys):
        return 'transit'
    if any(k in data for k in ('from_node', 'dest_node_id', 'flight_elapsed_s', 'transport_entry', 'dest_zone_hash', 'segments')):
        return 'transit'
    if 'legs' in data and 'waypoints' in data and 'result' in data:
        return 'transit'
    if 'hearth_cast_guarded' in phase_keys or ('walk_route_guarded' in phase_keys and 'patrol_fight' not in phase_keys):
        return 'transit'
    if any(
        name_l.startswith(p)
        for p in (
            'fly_',
            'boat_',
            'hearth_',
            'walk_',
            'tram_',
            'asf_tram_',
            'asf_to_',
            'asf_exit_',
            'asf_enter_',
            'dustwallow_to_',
        )
    ):
        return 'transit'
    if any(tok in name_l for tok in ('_fly_', '_boat_', '_hearth_', '_tram_', '_walk_', '_entry')):
        if 'result' in data or 'phase_seconds' in data:
            return 'transit'

    # 6. Fallback from phase_seconds for unnamed/custom runs
    if 'patrol_fight' in phase_keys or 'patrol_leg' in phase_keys:
        return 'field_session'
    if phase_keys & _RECOVERY_PHASE_KEYS:
        return 'recovery'

    return None


def _resolve_stage_and_zone(
    *,
    profile: Optional[str],
    zone_hash: Optional[int],
    level: Optional[int],
    hint_text: str,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve ``(stage_id, zone_key)`` from profile, zone_hash, level, and path/run hints."""
    stage_id: Optional[str] = None
    zone_key: Optional[str] = None

    if profile:
        p_norm = profile.strip().lower()
        pmap = _get_profile_stage_map()
        if p_norm in pmap:
            stage_id, zone_key = pmap[p_norm]

    if zone_key is None and zone_hash is not None and zone_hash > 0:
        try:
            spec = get_zone_spec(int(zone_hash))
            zone_key = spec.key
        except KeyError:
            pass

    if zone_key is None:
        haystack = f'{profile or ""} {hint_text}'.lower()
        for token, zkey in _ZONE_HINTS:
            if token in haystack:
                zone_key = zkey
                break

    if stage_id is None and level is not None and level > 0:
        try:
            stage = resolve_stage_for_level(int(level))
            if stage is not None and (zone_key is None or stage.zone_key == zone_key):
                stage_id = stage.stage_id
                if zone_key is None:
                    zone_key = stage.zone_key
        except Exception:
            pass

    return stage_id, zone_key


def _count_patrol_retreats(patrols: Sequence[Mapping[str, Any]], data: Mapping[str, Any]) -> int:
    total = _safe_int(data.get('retreats'), 0)
    if total > 0:
        return total

    retreats = 0
    for pat in patrols:
        if isinstance(pat.get('retreats'), int):
            retreats += max(0, pat['retreats'])
            continue
        incidents = pat.get('incidents')
        if isinstance(incidents, list):
            for inc in incidents:
                if not isinstance(inc, Mapping):
                    continue
                actions = inc.get('actions')
                has_retreat_action = isinstance(actions, list) and any(
                    'retreat' in str(a).lower() for a in actions
                )
                if (
                    has_retreat_action
                    or inc.get('retreat_mode')
                    or str(inc.get('kind') or '').lower() == 'retreat'
                ):
                    retreats += 1

    # Also count safe_finish / safety escape cycles.
    for holder in (data, data.get('field_session')):
        if not isinstance(holder, Mapping):
            continue
        for sk in ('safety', 'safe_finish'):
            sec = holder.get(sk)
            if isinstance(sec, Mapping):
                esc = sec.get('escape_cycles')
                if isinstance(esc, list):
                    retreats += len(esc)
    return retreats


def _detect_menu_button_inactive(data: Mapping[str, Any]) -> bool:
    for holder in (data, data.get('field_session')):
        if not isinstance(holder, Mapping):
            continue
        for sk in ('safety', 'safe_finish'):
            sec = holder.get(sk)
            if not isinstance(sec, Mapping):
                continue
            if str(sec.get('result') or '') == 'menu_button_inactive':
                return True
            logout = sec.get('logout')
            if isinstance(logout, Mapping):
                if str(logout.get('reason') or '') == 'menu_button_inactive' or str(logout.get('result') or '') == 'menu_button_inactive':
                    return True
    return False


def _extract_sub_payload(data: Mapping[str, Any], event_type: str) -> Mapping[str, Any]:
    """Return the primary nested action dict for non-field_session reports (or ``data`` itself)."""
    if event_type == 'field_session':
        fs = data.get('field_session')
        return fs if isinstance(fs, Mapping) else data
    if event_type == 'town_visit':
        for k in ('sell_junk', 'town', 'training', 'unlock_flight_master', 'bind_hearthstone', 'apply_talents', 'mail_equip', 'bind_spells'):
            if isinstance(data.get(k), Mapping):
                return data[k]
        return data
    if event_type == 'transit':
        for k in ('fly', 'boat', 'hearth', 'walk', 'tram', 'dustwallow_to_gadgetzan'):
            if isinstance(data.get(k), Mapping):
                return data[k]
        return data
    if event_type == 'recovery':
        if isinstance(data.get('recovery'), Mapping):
            return data['recovery']
        return data
    return data


def parse_field_report_to_event(
    report_path: Path | str,
    *,
    default_player_guid: Any = None,
    base_dir: Path | str | None = None,
) -> Optional[LedgerEvent]:
    """Parse a historical wowclient JSON report into a canonical ``LedgerEvent``.

    Supports:
      - ``field_*/report.json`` and top-level ``asf_*_live.json`` (field sessions)
      - ``sell_junk_*/report.json``, ``town_*/report.json``, ``theramore_training_*/report.json``,
        ``unlock_flight_master_*/report.json``, ``bind_hearthstone_*/report.json``,
        ``apply_talents_*/report.json``, and top-level ``asf_lv*_sell/train/bind/unlock*.json``
      - ``fly_*/report.json``, ``boat_*/report.json``, ``hearth_*/report.json``,
        ``walk_*/report.json``, ``dustwallow_to_*/report.json``, and ``asf_*_fly/hearth/entry*.json``
      - ``recover_*/report.json``, ``*corpse*/report.json``, ``*revive*/report.json``

    Returns ``None`` if the file is unreadable, not a recognized run report,
    or lacks any resolvable ``player_guid``.
    """
    path = Path(report_path)
    if not path.is_file():
        return None
    try:
        raw_text = path.read_text(encoding='utf-8', errors='replace')
        data = json.loads(raw_text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    run_id = _extract_run_id(data, path)
    event_type = _classify_event_type(data, path, run_id)
    if event_type is None:
        return None

    player_guid = _extract_player_guid(data) or normalize_player_guid(default_player_guid)
    if player_guid is None:
        return None

    ts, started_wall = _extract_timestamp(data, run_id, path)
    source_report = _normalize_source_report(path, base_dir=base_dir)
    sub = _extract_sub_payload(data, event_type)
    fs = data.get('field_session') if isinstance(data.get('field_session'), Mapping) else (data if event_type == 'field_session' else {})
    final = _extract_final_telemetry(data)
    patrols = _extract_patrol_dicts(data)

    # Profile & route
    profile: Optional[str] = None
    for candidate in (data.get('profile'), fs.get('profile') if isinstance(fs, Mapping) else None, sub.get('sell_profile')):
        if isinstance(candidate, str) and candidate.strip():
            profile = candidate.strip()
            break

    # Levels
    level_start: Optional[int] = None
    for cand in (
        patrols[0].get('start_level') if patrols else None,
        (fs.get('live_char_parity') or {}).get('level') if isinstance(fs, Mapping) and isinstance(fs.get('live_char_parity'), Mapping) else None,
        (fs.get('entry') or {}).get('state', {}).get('level') if isinstance(fs, Mapping) and isinstance(fs.get('entry'), Mapping) and isinstance(fs.get('entry', {}).get('state'), Mapping) else None,
        (data.get('entry') or {}).get('state', {}).get('level') if isinstance(data.get('entry'), Mapping) and isinstance(data.get('entry', {}).get('state'), Mapping) else None,
        final.get('level'),
    ):
        lv = _safe_int(cand, 0)
        if lv > 0:
            level_start = lv
            break

    level_end: Optional[int] = None
    lv_end_cand = _safe_int(final.get('level'), 0)
    if lv_end_cand > 0:
        level_end = lv_end_cand
    elif level_start is not None:
        level_end = level_start

    # Zone & stage
    zone_hash: Optional[int] = None
    for zh_cand in (
        final.get('zone_hash'),
        sub.get('dest_zone_hash'),
        sub.get('origin_zone_hash'),
    ):
        zh = _safe_int(zh_cand, 0)
        if zh > 0:
            zone_hash = zh
            break

    hint_text = ' '.join(
        str(x or '')
        for x in (
            run_id,
            path.parent.name if path.name == 'report.json' else path.stem,
            data.get('route'),
            fs.get('route') if isinstance(fs, Mapping) else '',
            sub.get('from_node'),
            sub.get('dest_name'),
            sub.get('hub'),
            sub.get('node'),
            sub.get('inn'),
            sub.get('direction'),
        )
    )
    stage_id, zone_key = _resolve_stage_and_zone(
        profile=profile,
        zone_hash=zone_hash,
        level=level_end or level_start,
        hint_text=hint_text,
    )

    # Durations & phase_seconds
    phase_seconds = data.get('phase_seconds') if isinstance(data.get('phase_seconds'), Mapping) else {}
    phase_total_s = sum(
        _safe_float(v, 0.0)
        for v in phase_seconds.values()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
    )
    patrol_elapsed_s = sum(max(0.0, _safe_float(p.get('elapsed_s'), 0.0)) for p in patrols)
    sub_elapsed_s = max(
        _safe_float(data.get('duration_s'), 0.0),
        _safe_float(data.get('elapsed_s'), 0.0),
        _safe_float(data.get('flight_elapsed_s'), 0.0),
        _safe_float(sub.get('duration_s'), 0.0),
        _safe_float(sub.get('elapsed_s'), 0.0),
        _safe_float(sub.get('flight_elapsed_s'), 0.0),
    )

    if phase_total_s > 0.0:
        duration_s = max(phase_total_s, patrol_elapsed_s, sub_elapsed_s)
    elif patrol_elapsed_s > 0.0:
        duration_s = max(patrol_elapsed_s, sub_elapsed_s)
    else:
        duration_s = sub_elapsed_s

    # Active combat / field grinding duration
    active_combat_s = 0.0
    if event_type == 'field_session':
        productive_phase_s = sum(
            _safe_float(v, 0.0)
            for k, v in phase_seconds.items()
            if k in _PRODUCTIVE_FIELD_PHASES and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
        )
        if patrol_elapsed_s > 0.0:
            active_combat_s = min(patrol_elapsed_s, duration_s) if duration_s > 0 else patrol_elapsed_s
        elif productive_phase_s > 0.0:
            active_combat_s = min(productive_phase_s, duration_s) if duration_s > 0 else productive_phase_s
        else:
            active_combat_s = duration_s

    # XP & kills
    xp_gain = sum(max(0, _safe_int(p.get('xp_total_gain'), 0)) for p in patrols)
    if xp_gain == 0 and isinstance(data.get('xp_gain'), int):
        xp_gain = max(0, data['xp_gain'])
    if xp_gain == 0 and patrols and final:
        st_xp = _safe_int(patrols[0].get('start_xp'), -1)
        st_lv = _safe_int(patrols[0].get('start_level'), -1)
        en_xp = _safe_int(final.get('xp'), -1)
        en_lv = _safe_int(final.get('level'), -1)
        if st_xp >= 0 and en_xp > st_xp and st_lv > 0 and st_lv == en_lv:
            xp_gain = en_xp - st_xp

    kills = 0
    for p in patrols:
        if p.get('kills_with_xp') is not None:
            kills += max(0, _safe_int(p.get('kills_with_xp'), 0))
        elif p.get('kills') is not None:
            kills += max(0, _safe_int(p.get('kills'), 0))
    if kills == 0 and isinstance(data.get('kills'), int):
        kills = max(0, data['kills'])

    # Deaths & retreats
    deaths = max(0, _safe_int(data.get('deaths'), 0))
    if deaths == 0 and isinstance(fs, Mapping):
        deaths = max(deaths, _safe_int(fs.get('deaths'), 0))
        recs = fs.get('recoveries')
        if deaths == 0 and isinstance(recs, list) and recs:
            deaths = len(recs)
        elif deaths == 0 and isinstance(fs.get('recovery'), Mapping) and fs.get('recovery'):
            deaths = 1
    if deaths == 0 and bool(final.get('dead')):
        deaths = 1

    retreats = _count_patrol_retreats(patrols, data)

    # Terminal state, ok, receipt_status, menu_button_inactive
    menu_button_inactive = _detect_menu_button_inactive(data)
    explicit_ts = _coerce_terminal_state(data.get('terminal_state'))
    sub_result = str(sub.get('result') or data.get('task_result') or data.get('result') or '').strip()

    if explicit_ts is not None:
        terminal_state = explicit_ts
    else:
        # Build a non-mutating view so canonical classify_field_terminal_state handles
        # both field_session reports and town/transit/recovery wrappers cleanly.
        view: dict[str, Any] = dict(data)
        if not view.get('task_result') and sub_result:
            if sub_result in _SUCCESS_RESULTS_BY_TYPE.get(event_type, frozenset()):
                view['task_result'] = 'completed'
            elif sub_result in _FAILED_RECOVERY_RESULTS:
                view['task_result'] = 'recovery_failed'
            else:
                view['task_result'] = sub_result
        if 'safety' not in view and 'safe_finish' not in view:
            if isinstance(sub.get('safe_finish'), Mapping):
                view['safe_finish'] = sub['safe_finish']
            elif isinstance(sub.get('safety'), Mapping):
                view['safety'] = sub['safety']
        if 'final' not in view and final:
            view['final'] = final
        terminal_state = classify_field_terminal_state(view)

    # Determine ok boolean from action-specific result / receipt / terminal_state
    explicit_ok = sub.get('ok') if 'ok' in sub else data.get('ok')
    errors_list = data.get('errors') if isinstance(data.get('errors'), list) else []
    has_errors = bool(errors_list) or bool(data.get('error'))

    if isinstance(explicit_ok, bool):
        ok = explicit_ok and not has_errors
    elif sub_result:
        if event_type == 'recovery':
            ok = (sub_result in _SUCCESS_RESULTS_BY_TYPE['recovery']) and (sub_result not in _FAILED_RECOVERY_RESULTS) and not bool(final.get('dead'))
        else:
            ok = sub_result in _SUCCESS_RESULTS_BY_TYPE.get(event_type, frozenset())
    else:
        ok = (
            terminal_state in (
                TerminalState.TASK_COMPLETED,
                TerminalState.SAFE_OWNED,
                TerminalState.HANDOFF_CONFIRMED,
                TerminalState.LOGOUT_CONFIRMED,
            )
            and not has_errors
        )

    # For recovery events, ensure dead/combat final state never marks ok=True.
    if event_type == 'recovery' and (bool(final.get('dead')) or terminal_state in (TerminalState.RECOVERY_REQUIRED, TerminalState.BLOCKED)):
        ok = False

    # Receipt status (3-state canonical: 'ok' | 'degraded' | 'failed')
    receipt_obj = data.get('receipt') or sub.get('receipt')
    receipt_status: Optional[str] = None
    if isinstance(receipt_obj, Mapping):
        receipt_status = _coerce_receipt_status(receipt_obj.get('status'))
    if receipt_status is None:
        if not ok or terminal_state in (TerminalState.BLOCKED, TerminalState.RECOVERY_REQUIRED):
            receipt_status = 'failed'
        elif (
            menu_button_inactive
            or 'unverified' in sub_result
            or 'degraded' in sub_result
            or (sub_result == 'walk_out_route_no_progress' and isinstance(sub.get('service'), Mapping) and bool(sub['service'].get('ok')))
        ):
            receipt_status = 'degraded'
        else:
            receipt_status = 'ok'

    # First-attempt flag for transit events
    first_attempt: Optional[bool] = None
    if event_type == 'transit':
        attempts_val = sub.get('attempts')
        if isinstance(attempts_val, int):
            first_attempt = ok and attempts_val <= 1
        elif isinstance(attempts_val, list):
            first_attempt = ok and len(attempts_val) <= 1
        else:
            first_attempt = ok

    # Safe terminal
    safe_terminal: Optional[bool] = None
    if 'safe_terminal' in data:
        safe_terminal = bool(data['safe_terminal'])
    elif isinstance(fs, Mapping) and 'safe_terminal' in fs:
        safe_terminal = bool(fs['safe_terminal'])
    else:
        safe_terminal = terminal_state in (
            TerminalState.TASK_COMPLETED,
            TerminalState.SAFE_OWNED,
            TerminalState.HANDOFF_CONFIRMED,
            TerminalState.LOGOUT_CONFIRMED,
        )

    # Non-productive time calculation
    non_productive_s = sum(
        _safe_float(v, 0.0)
        for k, v in phase_seconds.items()
        if k in _NON_PRODUCTIVE_PHASES and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
    )
    # Long initial stall (> 5s) or failed-run overhead counts as non-productive.
    init_s = _safe_float(phase_seconds.get('initial'), 0.0)
    if init_s > 5.0:
        non_productive_s += init_s
    if event_type == 'recovery':
        # Entire corpse-recovery window is non-productive overhead.
        non_productive_s = max(non_productive_s, duration_s)
    elif not ok and event_type in ('transit', 'town_visit', 'campaign_step'):
        # Failed retry attempt is non-productive time.
        non_productive_s = max(non_productive_s, duration_s)
    elif event_type == 'field_session' and duration_s > 0 and active_combat_s > 0:
        # Never undercount unattributed non-productive overhead when phase_seconds is absent.
        if not phase_seconds and duration_s > active_combat_s:
            non_productive_s = max(non_productive_s, duration_s - active_combat_s)
    if duration_s > 0.0:
        non_productive_s = min(non_productive_s, duration_s)

    notes_parts: list[str] = []
    if sub_result:
        notes_parts.append(f'result={sub_result}')
    if menu_button_inactive:
        notes_parts.append('menu_button_inactive')
    if level_start is not None and level_end is not None and level_end != level_start:
        notes_parts.append(f'lv{level_start}->{level_end}')
    elif level_end is not None:
        notes_parts.append(f'lv{level_end}')

    return LedgerEvent(
        ts=ts,
        player_guid=player_guid,
        event_type=event_type,
        stage_id=stage_id,
        zone_key=zone_key,
        profile=profile,
        duration_s=duration_s,
        active_combat_s=active_combat_s,
        xp_gain=xp_gain,
        kills=kills,
        deaths=deaths,
        retreats=retreats,
        non_productive_s=non_productive_s,
        ok=ok,
        terminal_state=terminal_state,
        receipt_status=receipt_status,
        source_report=source_report,
        notes='; '.join(notes_parts),
        run_id=run_id,
        started_wall=started_wall,
        level_start=level_start,
        level_end=level_end,
        safe_terminal=safe_terminal,
        menu_button_inactive=menu_button_inactive,
        first_attempt=first_attempt,
    )


def _iter_candidate_report_paths(dirs: Sequence[Path | str]) -> list[Path]:
    """Discover candidate report JSON files, prioritizing canonical ``*/report.json`` first."""
    report_jsons: list[Path] = []
    top_jsons: list[Path] = []

    for raw_dir in dirs:
        d = Path(raw_dir)
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            name_l = entry.name.lower()
            if entry.is_dir():
                if any(name_l.startswith(pref) for pref in _CALIBRATION_DIR_PREFIXES):
                    continue
                rep = entry / 'report.json'
                if rep.is_file():
                    report_jsons.append(rep)
            elif entry.is_file() and name_l.endswith('.json'):
                if name_l in _NON_RUN_FILENAMES or name_l.endswith('_status.json'):
                    continue
                if any(name_l.startswith(pref) for pref in _CALIBRATION_DIR_PREFIXES):
                    continue
                top_jsons.append(entry)

    return report_jsons + top_jsons


def scan_historical_reports(
    dirs: Sequence[Path | str] = DEFAULT_REPORT_DIRS,
    *,
    player_guid: Any = None,
    since_ts: Optional[float] = None,
    base_dir: Path | str | None = None,
    max_file_bytes: int = MAX_SCAN_REPORT_BYTES,
) -> list[LedgerEvent]:
    """Scan historical report directories and return deduplicated ``LedgerEvent`` rows.

    Prioritizes canonical ``*/report.json`` over top-level CLI dumps (e.g.
    ``asf_*_live.json``) and deduplicates by ``(run_id, started_wall)``,
    ``run_id``, and ``source_report`` so live stdout dumps of the same run are
    never double-counted.
    """
    target_guid = normalize_player_guid(player_guid) if player_guid is not None else None
    target_guid_lower = target_guid.lower() if target_guid else None

    events: list[LedgerEvent] = []
    seen_tokens: set[str] = set()
    # Cross-file fingerprint for top-level asf_*_live.json that duplicate a report.json
    # without carrying atlas_hazards.last_event_id: (event_type, profile, xp_gain, kills, round(active_combat_s, 1))
    seen_field_fingerprints: set[tuple[Any, ...]] = set()

    for candidate in _iter_candidate_report_paths(dirs):
        try:
            size = candidate.stat().st_size
        except OSError:
            continue
        if size <= 2 or size > max_file_bytes:
            continue

        # Fast substring prefilter when scanning for a specific GUID across thousands of files.
        if target_guid is not None:
            try:
                raw_bytes = candidate.read_bytes()
            except OSError:
                continue
            raw_lower = raw_bytes.lower()
            if target_guid_lower.encode('ascii') not in raw_lower:
                continue

        ev = parse_field_report_to_event(candidate, base_dir=base_dir)
        if ev is None:
            continue
        if target_guid is not None and ev.player_guid != target_guid:
            continue
        if since_ts is not None and ev.ts < since_ts:
            continue

        tokens = _event_identity_tokens(ev)
        if tokens and (tokens & seen_tokens):
            continue

        # Secondary dedup: top-level CLI dump matching an already-ingested report.json field session.
        if candidate.name != 'report.json' and ev.event_type == 'field_session' and ev.active_combat_s > 0:
            fp = (ev.player_guid, ev.profile, ev.xp_gain, ev.kills, round(ev.active_combat_s, 1))
            if fp in seen_field_fingerprints:
                continue

        seen_tokens.update(tokens)
        if ev.event_type == 'field_session' and ev.active_combat_s > 0:
            seen_field_fingerprints.add(
                (ev.player_guid, ev.profile, ev.xp_gain, ev.kills, round(ev.active_combat_s, 1))
            )
        events.append(ev)

    events.sort(key=lambda e: (e.ts, e.source_report or '', e.run_id or ''))
    return events


def backfill_historical_reports(
    dirs: Sequence[Path | str] = DEFAULT_REPORT_DIRS,
    *,
    player_guid: Any = DEFAULT_ASF_GUID,
    ledger_dir: Path | str = DEFAULT_LEDGER_DIR,
    since_ts: Optional[float] = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Idempotently backfill scanned historical reports into the per-GUID JSONL ledger."""
    norm_guid = normalize_player_guid(player_guid)
    if norm_guid is None:
        raise ValueError(f'invalid player_guid for backfill: {player_guid!r}')

    existing = read_ledger_events(norm_guid, ledger_dir=ledger_dir)
    seen_tokens: set[str] = set()
    for row in existing:
        seen_tokens.update(_event_identity_tokens(row))

    scanned = scan_historical_reports(
        dirs=dirs,
        player_guid=norm_guid,
        since_ts=since_ts,
        base_dir=base_dir,
    )

    appended = 0
    skipped_duplicate = 0
    ledger_path = ledger_path_for_guid(norm_guid, ledger_dir=ledger_dir)

    for ev in scanned:
        tokens = _event_identity_tokens(ev)
        if tokens and (tokens & seen_tokens):
            skipped_duplicate += 1
            continue
        record_ledger_event(ev, ledger_dir=ledger_dir, skip_duplicate=False)
        seen_tokens.update(tokens)
        appended += 1

    return {
        'player_guid': norm_guid,
        'ledger_path': str(ledger_path),
        'scanned': len(scanned),
        'appended': appended,
        'skipped_duplicate': skipped_duplicate,
        'total_in_ledger': len(existing) + appended,
    }


# ---------------------------------------------------------------------------
# 9-Metric Efficiency Aggregator & Markdown Formatter
# ---------------------------------------------------------------------------

def _safe_div(num: float, denom: float, digits: int = 2) -> Optional[float]:
    if denom <= 0.0:
        return None
    return round(num / denom, digits)


def _count_inferred_interventions(
    sorted_events: Sequence[LedgerEvent],
    *,
    auto_recovery_window_s: float = 300.0,
) -> int:
    """Count unresolved automation failures requiring human/agent intervention.

    An event ``e`` (excluding explicit ``manual_intervention``) counts as 1
    inferred intervention when:
      - ``e.terminal_state in (TerminalState.BLOCKED, TerminalState.RECOVERY_REQUIRED)``, OR
      - ``e.event_type == 'recovery'`` and ``not e.ok``, OR
      - ``e.terminal_state is None`` and ``not e.ok`` and ``e.event_type != 'field_session'``
    EXCEPT when a subsequent automated ``recovery`` event with ``ok=True`` starts
    within ``auto_recovery_window_s`` of ``e``'s end (proving self-recovery), or an
    explicit ``manual_intervention`` is already logged within ``auto_recovery_window_s``
    (preventing double-counting explicit + inferred on the same incident).
    """
    inferred = 0
    for idx, ev in enumerate(sorted_events):
        if ev.event_type == 'manual_intervention':
            continue
        needs_intervention = (
            ev.terminal_state in (TerminalState.BLOCKED, TerminalState.RECOVERY_REQUIRED)
            or (ev.event_type == 'recovery' and not ev.ok)
            or (ev.terminal_state is None and not ev.ok and ev.event_type != 'field_session')
        )
        if not needs_intervention:
            continue

        ev_end = ev.ts + ev.duration_s
        resolved_or_logged = False
        for nxt in sorted_events[idx + 1:]:
            if nxt.ts > ev_end + auto_recovery_window_s:
                break
            if nxt.event_type == 'manual_intervention':
                resolved_or_logged = True
                break
            if ev.event_type != 'recovery' and nxt.event_type == 'recovery' and nxt.ok:
                resolved_or_logged = True
                break
        if not resolved_or_logged:
            inferred += 1
    return inferred


def _compute_group_slice(group_events: Sequence[LedgerEvent]) -> dict[str, Any]:
    field_events = [e for e in group_events if e.event_type == 'field_session']
    total_wall_s = sum(e.duration_s for e in group_events)
    active_field_s = sum(
        (e.active_combat_s if e.active_combat_s > 0.0 else e.duration_s)
        for e in field_events
    )
    total_xp = sum(e.xp_gain for e in group_events)
    field_xp = sum(e.xp_gain for e in field_events)
    total_kills = sum(e.kills for e in group_events)
    field_kills = sum(e.kills for e in field_events)
    total_deaths = sum(e.deaths for e in group_events)
    total_retreats = sum(e.retreats for e in group_events)
    non_prod_s = sum(e.non_productive_s for e in group_events)

    wall_h = total_wall_s / 3600.0
    field_h = active_field_s / 3600.0
    field_m = active_field_s / 60.0

    return {
        'events': len(group_events),
        'field_sessions': len(field_events),
        'duration_s': round(total_wall_s, 2),
        'active_combat_s': round(active_field_s, 2),
        'xp_gain': total_xp,
        'kills': total_kills,
        'deaths': total_deaths,
        'retreats': total_retreats,
        'combat_xp_per_hour': _safe_div(field_xp, field_h, 2),
        'wall_clock_xp_per_hour': _safe_div(total_xp, wall_h, 2),
        'kills_per_minute': _safe_div(field_kills, field_m, 3),
        'deaths_per_hour': _safe_div(total_deaths, wall_h, 3),
        'non_productive_minutes_per_hour': _safe_div(non_prod_s / 60.0, wall_h, 2),
    }


def compute_campaign_metrics(
    events: Sequence[LedgerEvent | Mapping[str, Any]],
    *,
    infer_interventions: bool = True,
    player_guid: Optional[str] = None,
) -> dict[str, Any]:
    """Aggregate all 9 review metrics + stage/zone/event breakdowns from ledger events.

    Zero-division contract:
      Whenever a metric's denominator is 0 (e.g. empty ledger, 0 field hours,
      0 town visits, 0 transits, or 0 recovery events), the metric value is
      returned as ``None`` rather than raising ``ZeroDivisionError`` or fabricating
      a misleading ``0.0``.
    """
    normalized: list[LedgerEvent] = [
        e if isinstance(e, LedgerEvent) else LedgerEvent.from_dict(e)
        for e in events
    ]
    normalized.sort(key=lambda e: (e.ts, e.source_report or '', e.run_id or ''))

    inferred_guid = normalize_player_guid(player_guid) if player_guid else None
    if inferred_guid is None and normalized:
        guids = {e.player_guid for e in normalized}
        inferred_guid = next(iter(guids)) if len(guids) == 1 else 'multiple'

    field_events = [e for e in normalized if e.event_type == 'field_session']
    town_events = [e for e in normalized if e.event_type == 'town_visit']
    transit_events = [e for e in normalized if e.event_type == 'transit']
    recovery_events = [e for e in normalized if e.event_type == 'recovery']
    manual_events = [e for e in normalized if e.event_type == 'manual_intervention']

    total_wall_s = sum(e.duration_s for e in normalized)
    total_wall_hours = total_wall_s / 3600.0

    active_field_s = sum(
        (e.active_combat_s if e.active_combat_s > 0.0 else e.duration_s)
        for e in field_events
    )
    active_field_hours = active_field_s / 3600.0
    active_field_minutes = active_field_s / 60.0

    total_xp = sum(e.xp_gain for e in normalized)
    field_xp = sum(e.xp_gain for e in field_events)
    total_kills = sum(e.kills for e in normalized)
    field_kills = sum(e.kills for e in field_events)
    total_deaths = sum(e.deaths for e in normalized)
    total_retreats = sum(e.retreats for e in normalized)
    total_non_productive_s = sum(e.non_productive_s for e in normalized)

    # 1. combat_xp_per_hour
    combat_xp_per_hour = _safe_div(field_xp, active_field_hours, 2)
    # 2. wall_clock_xp_per_hour
    wall_clock_xp_per_hour = _safe_div(total_xp, total_wall_hours, 2)
    # 3. kills_per_minute
    kills_per_minute = _safe_div(field_kills, active_field_minutes, 3)
    # 4. deaths_per_hour
    deaths_per_hour = _safe_div(total_deaths, total_wall_hours, 3)
    # 5. manual_interventions_per_hour (#1 autonomy KPI)
    explicit_interventions = len(manual_events)
    inferred_interventions = _count_inferred_interventions(normalized) if infer_interventions else 0
    total_interventions = explicit_interventions + inferred_interventions
    manual_interventions_per_hour = _safe_div(total_interventions, total_wall_hours, 3)
    # 6. non_productive_minutes_per_hour
    non_productive_minutes_per_hour = _safe_div(total_non_productive_s / 60.0, total_wall_hours, 2)
    # 7. avg_town_prep_seconds (+ median)
    positive_town_durations = [e.duration_s for e in town_events if e.duration_s > 0.0]
    town_durations = positive_town_durations if positive_town_durations else [e.duration_s for e in town_events]
    avg_town_prep_seconds = round(statistics.mean(town_durations), 2) if town_durations else None
    median_town_prep_seconds = round(statistics.median(town_durations), 2) if town_durations else None
    # 8. cross_zone_first_pass_rate (%)
    transit_first_pass = sum(
        1 for e in transit_events
        if e.ok and (e.first_attempt is None or e.first_attempt is True)
    )
    cross_zone_first_pass_rate = _safe_div(100.0 * transit_first_pass, float(len(transit_events)), 2)
    # 9. auto_recovery_success_rate (%)
    clean_recoveries = sum(
        1 for e in recovery_events
        if e.ok and e.terminal_state not in (TerminalState.BLOCKED, TerminalState.RECOVERY_REQUIRED)
    )
    auto_recovery_success_rate = _safe_div(100.0 * clean_recoveries, float(len(recovery_events)), 2)

    # Breakdowns by stage_id, zone_key, event_type, terminal_state, receipt_status
    stage_buckets: dict[str, list[LedgerEvent]] = {}
    zone_buckets: dict[str, list[LedgerEvent]] = {}
    type_buckets: dict[str, dict[str, Any]] = {}
    terminal_counts: dict[str, int] = {}
    receipt_counts: dict[str, int] = {'ok': 0, 'degraded': 0, 'failed': 0, 'unknown': 0}
    menu_inactive_count = 0

    for ev in normalized:
        stage_buckets.setdefault(ev.stage_id or 'unassigned', []).append(ev)
        zone_buckets.setdefault(ev.zone_key or 'unknown', []).append(ev)

        tb = type_buckets.setdefault(
            ev.event_type,
            {'count': 0, 'ok': 0, 'degraded': 0, 'failed': 0, 'duration_s': 0.0},
        )
        tb['count'] += 1
        tb['duration_s'] = round(tb['duration_s'] + ev.duration_s, 2)
        rs = ev.receipt_status or ('ok' if ev.ok else 'failed')
        if rs == 'degraded':
            tb['degraded'] += 1
        elif rs == 'ok':
            tb['ok'] += 1
        else:
            tb['failed'] += 1

        ts_key = ev.terminal_state.value if isinstance(ev.terminal_state, TerminalState) else 'UNKNOWN'
        terminal_counts[ts_key] = terminal_counts.get(ts_key, 0) + 1

        if ev.receipt_status in receipt_counts:
            receipt_counts[ev.receipt_status] += 1
        else:
            receipt_counts['unknown'] += 1

        if ev.menu_button_inactive:
            menu_inactive_count += 1

    by_stage = {k: _compute_group_slice(v) for k, v in sorted(stage_buckets.items())}
    by_zone = {k: _compute_group_slice(v) for k, v in sorted(zone_buckets.items())}

    ts_values = [e.ts for e in normalized if e.ts > 0]
    first_ts = min(ts_values) if ts_values else None
    last_ts = max(ts_values) if ts_values else None

    return {
        'player_guid': inferred_guid,
        'event_count': len(normalized),
        'first_ts': first_ts,
        'last_ts': last_ts,
        'infer_interventions': bool(infer_interventions),
        'metrics': {
            'combat_xp_per_hour': combat_xp_per_hour,
            'wall_clock_xp_per_hour': wall_clock_xp_per_hour,
            'kills_per_minute': kills_per_minute,
            'deaths_per_hour': deaths_per_hour,
            'manual_interventions_per_hour': manual_interventions_per_hour,
            'non_productive_minutes_per_hour': non_productive_minutes_per_hour,
            'avg_town_prep_seconds': avg_town_prep_seconds,
            'median_town_prep_seconds': median_town_prep_seconds,
            'cross_zone_first_pass_rate': cross_zone_first_pass_rate,
            'auto_recovery_success_rate': auto_recovery_success_rate,
        },
        'totals': {
            'total_wall_seconds': round(total_wall_s, 2),
            'total_wall_hours': round(total_wall_hours, 4),
            'active_field_seconds': round(active_field_s, 2),
            'active_field_hours': round(active_field_hours, 4),
            'non_productive_seconds': round(total_non_productive_s, 2),
            'total_xp': total_xp,
            'field_xp': field_xp,
            'total_kills': total_kills,
            'field_kills': field_kills,
            'total_deaths': total_deaths,
            'total_retreats': total_retreats,
            'field_sessions': len(field_events),
            'town_visits': len(town_events),
            'transits': len(transit_events),
            'transit_first_pass_ok': transit_first_pass,
            'recoveries': len(recovery_events),
            'clean_recoveries': clean_recoveries,
            'explicit_interventions': explicit_interventions,
            'inferred_interventions': inferred_interventions,
            'total_interventions': total_interventions,
            'menu_button_inactive_count': menu_inactive_count,
        },
        'by_event_type': dict(sorted(type_buckets.items())),
        'by_stage': by_stage,
        'by_zone': by_zone,
        'terminal_state_counts': dict(sorted(terminal_counts.items())),
        'receipt_status_counts': receipt_counts,
    }


def _fmt_num(val: Optional[float], suffix: str = '', digits: int = 2) -> str:
    if val is None:
        return 'N/A'
    return f'{val:,.{digits}f}{suffix}'


def _fmt_ts_utc(ts: Optional[float]) -> str:
    if ts is None or ts <= 0:
        return 'N/A'
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    except (OSError, OverflowError, ValueError):
        return f'{ts:.0f}'


def format_metrics_markdown(summary: Mapping[str, Any]) -> str:
    """Render a ``compute_campaign_metrics`` summary as a GitHub-Flavored Markdown report."""
    m = summary.get('metrics') or {}
    t = summary.get('totals') or {}
    guid = summary.get('player_guid') or 'unknown'

    lines: list[str] = [
        f'# Campaign Efficiency Ledger Report (`{guid}`)',
        '',
        f"- **Events**: `{summary.get('event_count', 0)}` "
        f"(field={t.get('field_sessions', 0)}, town={t.get('town_visits', 0)}, "
        f"transit={t.get('transits', 0)}, recovery={t.get('recoveries', 0)}, "
        f"manual={t.get('explicit_interventions', 0)})",
        f"- **Time Window**: `{_fmt_ts_utc(summary.get('first_ts'))}` -> `{_fmt_ts_utc(summary.get('last_ts'))}`",
        f"- **Totals**: Wall `{t.get('total_wall_hours', 0.0):.2f} h` | "
        f"Active Field `{t.get('active_field_hours', 0.0):.2f} h` | "
        f"XP `{t.get('total_xp', 0):,}` | Kills `{t.get('total_kills', 0):,}` | "
        f"Deaths `{t.get('total_deaths', 0)}` | Retreats `{t.get('total_retreats', 0)}`",
        '',
        '## 9-Metric Efficiency Baseline',
        '',
        '| # | Metric | Value | Denominator / Detail |',
        '|---|---|---|---|',
        f"| 1 | Combat XP/h (`combat_xp_per_hour`) | **{_fmt_num(m.get('combat_xp_per_hour'), ' XP/h', 1)}** | {t.get('field_xp', 0):,} XP / {t.get('active_field_hours', 0.0):.2f} active field h |",
        f"| 2 | Wall-Clock XP/h (`wall_clock_xp_per_hour`) | **{_fmt_num(m.get('wall_clock_xp_per_hour'), ' XP/h', 1)}** | {t.get('total_xp', 0):,} XP / {t.get('total_wall_hours', 0.0):.2f} total wall h |",
        f"| 3 | Kills/Min (`kills_per_minute`) | **{_fmt_num(m.get('kills_per_minute'), ' KPM', 3)}** | {t.get('field_kills', 0):,} kills / {t.get('active_field_seconds', 0.0) / 60.0:.1f} active min |",
        f"| 4 | Deaths/Hour (`deaths_per_hour`) | **{_fmt_num(m.get('deaths_per_hour'), ' /h', 3)}** | {t.get('total_deaths', 0)} deaths / {t.get('total_wall_hours', 0.0):.2f} wall h |",
        f"| 5 | Manual Interventions/h (`manual_interventions_per_hour`) | **{_fmt_num(m.get('manual_interventions_per_hour'), ' /h', 3)}** | {t.get('total_interventions', 0)} total (explicit={t.get('explicit_interventions', 0)}, inferred={t.get('inferred_interventions', 0)}) / {t.get('total_wall_hours', 0.0):.2f} wall h |",
        f"| 6 | Non-Productive Time (`non_productive_minutes_per_hour`) | **{_fmt_num(m.get('non_productive_minutes_per_hour'), ' min/h', 2)}** | {t.get('non_productive_seconds', 0.0) / 60.0:.1f} min / {t.get('total_wall_hours', 0.0):.2f} wall h |",
        f"| 7 | Town Prep Duration (`avg_town_prep_seconds`) | **{_fmt_num(m.get('avg_town_prep_seconds'), ' s', 1)}** (median {_fmt_num(m.get('median_town_prep_seconds'), ' s', 1)}) | {t.get('town_visits', 0)} town visits |",
        f"| 8 | Cross-Zone First-Pass Rate (`cross_zone_first_pass_rate`) | **{_fmt_num(m.get('cross_zone_first_pass_rate'), '%', 2)}** | {t.get('transit_first_pass_ok', 0)}/{t.get('transits', 0)} transits |",
        f"| 9 | Auto-Recovery Success Rate (`auto_recovery_success_rate`) | **{_fmt_num(m.get('auto_recovery_success_rate'), '%', 2)}** | {t.get('clean_recoveries', 0)}/{t.get('recoveries', 0)} recoveries |",
    ]

    by_type = summary.get('by_event_type') or {}
    if by_type:
        lines.extend([
            '',
            '## Breakdown by Event Type',
            '',
            '| Event Type | Count | OK | Degraded | Failed | Wall Time (min) |',
            '|---|---:|---:|---:|---:|---:|',
        ])
        for et, info in by_type.items():
            lines.append(
                f"| `{et}` | {info.get('count', 0)} | {info.get('ok', 0)} | "
                f"{info.get('degraded', 0)} | {info.get('failed', 0)} | "
                f"{info.get('duration_s', 0.0) / 60.0:.1f} |"
            )

    by_stage = summary.get('by_stage') or {}
    if by_stage:
        lines.extend([
            '',
            '## Breakdown by Stage (`stage_id`)',
            '',
            '| Stage | Events | Field | Wall (min) | XP | Kills | Deaths | Combat XP/h | Wall XP/h | KPM | Non-Prod (min/h) |',
            '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
        ])
        for st, info in by_stage.items():
            lines.append(
                f"| `{st}` | {info['events']} | {info['field_sessions']} | "
                f"{info['duration_s'] / 60.0:.1f} | {info['xp_gain']:,} | {info['kills']} | "
                f"{info['deaths']} | {_fmt_num(info['combat_xp_per_hour'], '', 1)} | "
                f"{_fmt_num(info['wall_clock_xp_per_hour'], '', 1)} | "
                f"{_fmt_num(info['kills_per_minute'], '', 3)} | "
                f"{_fmt_num(info['non_productive_minutes_per_hour'], '', 2)} |"
            )

    by_zone = summary.get('by_zone') or {}
    if by_zone:
        lines.extend([
            '',
            '## Breakdown by Zone (`zone_key`)',
            '',
            '| Zone | Events | Field | Wall (min) | XP | Kills | Deaths | Combat XP/h | Wall XP/h | KPM | Non-Prod (min/h) |',
            '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
        ])
        for zk, info in by_zone.items():
            lines.append(
                f"| `{zk}` | {info['events']} | {info['field_sessions']} | "
                f"{info['duration_s'] / 60.0:.1f} | {info['xp_gain']:,} | {info['kills']} | "
                f"{info['deaths']} | {_fmt_num(info['combat_xp_per_hour'], '', 1)} | "
                f"{_fmt_num(info['wall_clock_xp_per_hour'], '', 1)} | "
                f"{_fmt_num(info['kills_per_minute'], '', 3)} | "
                f"{_fmt_num(info['non_productive_minutes_per_hour'], '', 2)} |"
            )

    ts_counts = summary.get('terminal_state_counts') or {}
    rs_counts = summary.get('receipt_status_counts') or {}
    if ts_counts or rs_counts:
        lines.extend([
            '',
            '## Receipt & Terminal State Distribution',
            '',
            '- **TerminalState**: ' + ', '.join(f'`{k}`={v}' for k, v in ts_counts.items()),
            '- **ReceiptStatus**: ' + ', '.join(f'`{k}`={v}' for k, v in rs_counts.items() if v > 0),
            f"- **menu_button_inactive occurrences**: `{t.get('menu_button_inactive_count', 0)}`",
        ])

    return '\n'.join(lines) + '\n'


__all__ = [
    'DEFAULT_ASF_GUID',
    'DEFAULT_LEDGER_DIR',
    'DEFAULT_REPORT_DIRS',
    'LEDGER_EVENT_TYPES',
    'MAX_SCAN_REPORT_BYTES',
    'RECEIPT_STATUSES',
    'LedgerEvent',
    'backfill_historical_reports',
    'compute_campaign_metrics',
    'format_metrics_markdown',
    'ledger_path_for_guid',
    'parse_field_report_to_event',
    'read_ledger_events',
    'record_ledger_event',
    'scan_historical_reports',
]
