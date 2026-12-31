"""Offline CLI aggregator for the per-GUID 9-Metric Efficiency Ledger (Phase 3B).

Examples:
  python scripts/campaign_metrics.py --scan-only --guid 0x000000000000000F
  python scripts/campaign_metrics.py --backfill --guid 0x000000000000000F --format json
  python scripts/campaign_metrics.py --guid 0x000000000000000F --since-hours 24
  python scripts/campaign_metrics.py --record-manual-intervention --guid 0x000000000000000F --note "unstuck boat pier"
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Optional, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from wowclient.char_progress import normalize_player_guid
from wowclient.metrics_ledger import (
    DEFAULT_ASF_GUID,
    DEFAULT_LEDGER_DIR,
    DEFAULT_REPORT_DIRS,
    LedgerEvent,
    backfill_historical_reports,
    compute_campaign_metrics,
    format_metrics_markdown,
    read_ledger_events,
    record_ledger_event,
    scan_historical_reports,
)
from wowclient.receipts import TerminalState


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='campaign_metrics.py',
        description='Offline per-GUID 9-Metric Campaign Efficiency Ledger CLI (Phase 3B).',
    )
    parser.add_argument(
        '--guid',
        default=DEFAULT_ASF_GUID,
        help=f'Character player_guid (default: {DEFAULT_ASF_GUID} / Asf).',
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        '--backfill',
        action='store_true',
        help='Idempotently backfill historical reports from scan dirs into the JSONL ledger before aggregating.',
    )
    mode_group.add_argument(
        '--scan-only',
        action='store_true',
        help='Scan historical report dirs directly in memory without writing to the ledger.',
    )
    mode_group.add_argument(
        '--record-manual-intervention',
        action='store_true',
        help='Append a real manual_intervention event to the character JSONL ledger.',
    )
    parser.add_argument(
        '--dirs',
        nargs='+',
        default=None,
        help='Override historical report directories to scan (default: results/ and .cache/desktop-check/).',
    )
    parser.add_argument(
        '--ledger-dir',
        default=str(DEFAULT_LEDGER_DIR),
        help=f'Directory holding per-GUID JSONL ledgers (default: {DEFAULT_LEDGER_DIR}).',
    )
    parser.add_argument(
        '--format',
        choices=('json', 'markdown'),
        default='markdown',
        dest='output_format',
        help='Output format: markdown (default) or json.',
    )
    parser.add_argument(
        '--since-hours',
        type=float,
        default=None,
        help='Optional rolling window filter (hours before current time).',
    )
    parser.add_argument(
        '--no-infer-interventions',
        action='store_true',
        help='Count only explicit manual_intervention events (disable inferred unresolved-failure interventions).',
    )
    parser.add_argument(
        '--note',
        default='',
        help='Note text for --record-manual-intervention.',
    )
    parser.add_argument(
        '--stage',
        default=None,
        help='Optional stage_id when recording a manual intervention.',
    )
    parser.add_argument(
        '--zone',
        default=None,
        help='Optional zone_key when recording a manual intervention.',
    )
    parser.add_argument(
        '--profile',
        default=None,
        help='Optional field profile when recording a manual intervention.',
    )
    parser.add_argument(
        '--duration',
        type=float,
        default=0.0,
        help='Optional intervention duration in seconds (default: 0.0).',
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    norm_guid = normalize_player_guid(args.guid)
    if norm_guid is None:
        parser.error(f'invalid --guid: {args.guid!r}')

    ledger_dir = Path(args.ledger_dir)
    scan_dirs = [Path(d) for d in args.dirs] if args.dirs else list(DEFAULT_REPORT_DIRS)

    if args.record_manual_intervention:
        ev = LedgerEvent(
            ts=time.time(),
            player_guid=norm_guid,
            event_type='manual_intervention',
            stage_id=args.stage,
            zone_key=args.zone,
            profile=args.profile,
            duration_s=max(0.0, float(args.duration or 0.0)),
            non_productive_s=max(0.0, float(args.duration or 0.0)),
            ok=True,
            terminal_state=TerminalState.HANDOFF_CONFIRMED,
            receipt_status='ok',
            notes=str(args.note or '').strip() or 'manual_intervention',
        )
        ledger_path = record_ledger_event(ev, ledger_dir=ledger_dir)
        payload = {
            'recorded': True,
            'ledger_path': str(ledger_path),
            'event': ev.to_dict(),
        }
        if args.output_format == 'json':
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Recorded manual_intervention for `{norm_guid}` -> `{ledger_path}` (note: {ev.notes})")
        return 0

    since_ts: Optional[float] = None
    if args.since_hours is not None:
        if args.since_hours < 0:
            parser.error('--since-hours must be >= 0')
        since_ts = time.time() - float(args.since_hours) * 3600.0

    backfill_info: Optional[dict] = None
    if args.scan_only:
        events = scan_historical_reports(
            dirs=scan_dirs,
            player_guid=norm_guid,
            since_ts=since_ts,
        )
    else:
        if args.backfill:
            backfill_info = backfill_historical_reports(
                dirs=scan_dirs,
                player_guid=norm_guid,
                ledger_dir=ledger_dir,
            )
        events = read_ledger_events(
            norm_guid,
            ledger_dir=ledger_dir,
            since_ts=since_ts,
            deduplicate=True,
        )

    summary = compute_campaign_metrics(
        events,
        infer_interventions=not args.no_infer_interventions,
        player_guid=norm_guid,
    )
    if backfill_info is not None:
        summary['backfill'] = backfill_info

    if args.output_format == 'json':
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        output = format_metrics_markdown(summary)
        if backfill_info is not None:
            output = (
                f"> Backfill: scanned={backfill_info['scanned']}, "
                f"appended={backfill_info['appended']}, "
                f"skipped_duplicate={backfill_info['skipped_duplicate']}, "
                f"total_in_ledger={backfill_info['total_in_ledger']}\n\n"
                + output
            )
        print(output, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
