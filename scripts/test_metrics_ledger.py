"""Offline unit tests for Phase 3B per-GUID 9-Metric Efficiency Ledger & CLI.

Covers:
  1. Per-GUID JSONL path canonicalization & GUID validation (HR-033 reuse).
  2. Atomic JSONL write/read roundtrip + canonical TerminalState & ActionReceipt reuse.
  3. Corrupt / partial trailing & mid-file JSONL line resilience.
  4. Idempotent deduplication by (run_id, started_wall), run_id, and source_report.
  5. Exact arithmetic verification of all 9 metrics on multi-stage synthetic events.
  6. Inferred intervention logic (auto-recovery suppression & explicit dedup).
  7. Edge cases: empty ledger, zero duration, 0 deaths, 0 transits, 0 recoveries, degraded receipts.
  8. Real historical report parsing: field_session report.json, asf_*_live.json dedup,
     sell_junk, unlock_flight_master (degraded), fly, boat, recovery.
  9. GUID filtering & skipping non-run status / calibration files.
 10. Markdown formatter & standalone CLI (--scan-only, --backfill, --record-manual-intervention).
"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import campaign_metrics
from wowclient.char_progress import normalize_player_guid
from wowclient.metrics_ledger import (
    DEFAULT_ASF_GUID,
    LEDGER_EVENT_TYPES,
    LedgerEvent,
    backfill_historical_reports,
    compute_campaign_metrics,
    format_metrics_markdown,
    ledger_path_for_guid,
    parse_field_report_to_event,
    read_ledger_events,
    record_ledger_event,
    scan_historical_reports,
)
from wowclient.receipts import ActionReceipt, SubcheckReceipt, TerminalState


class TestMetricsLedgerIO(unittest.TestCase):
    def test_01_ledger_path_and_guid_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_hex = ledger_path_for_guid('0xf', ledger_dir=tmp)
            p_int = ledger_path_for_guid(15, ledger_dir=tmp)
            self.assertEqual(p_hex, p_int)
            self.assertEqual(p_hex.name, f'campaign_ledger_{DEFAULT_ASF_GUID}.jsonl')
            self.assertEqual(normalize_player_guid('0x000000000000000f'), DEFAULT_ASF_GUID)

            for bad in (None, 0, '0', '0x0', False, ''):
                with self.assertRaises(ValueError):
                    ledger_path_for_guid(bad, ledger_dir=tmp)

    def test_02_jsonl_write_read_roundtrip_and_canonical_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipt = ActionReceipt.build(
                'field_session',
                [
                    SubcheckReceipt('entered_world', True, required=True),
                    SubcheckReceipt('logout_menu', True, required=False),
                ],
                terminal_state=TerminalState.LOGOUT_CONFIRMED,
                reason='time_budget_complete',
            )
            ev = LedgerEvent.from_receipt(
                receipt,
                player_guid=15,
                event_type='field_session',
                ts=1798500000.0,
                stage_id='duskwood_28_29',
                zone_key='duskwood',
                profile='duskwood-28-29',
                duration_s=1800.0,
                active_combat_s=1680.0,
                xp_gain=12000,
                kills=56,
                deaths=0,
                retreats=2,
                non_productive_s=120.0,
                source_report='.cache/desktop-check/field_duskwood_28_29_1/report.json',
            )
            out_path = record_ledger_event(ev, ledger_dir=tmp)
            self.assertTrue(out_path.is_file())

            rows = read_ledger_events('0xF', ledger_dir=tmp)
            self.assertEqual(len(rows), 1)
            loaded = rows[0]
            self.assertEqual(loaded.player_guid, DEFAULT_ASF_GUID)
            self.assertIs(loaded.terminal_state, TerminalState.LOGOUT_CONFIRMED)
            self.assertEqual(loaded.receipt_status, 'ok')
            self.assertEqual(loaded.xp_gain, 12000)
            self.assertEqual(loaded.kills, 56)
            self.assertEqual(loaded.retreats, 2)
            self.assertEqual(loaded.stage_id, 'duskwood_28_29')

    def test_03_corrupt_and_partial_trailing_line_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev1 = LedgerEvent(
                ts=1000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                duration_s=600.0,
                xp_gain=4000,
                kills=20,
                terminal_state=TerminalState.SAFE_OWNED,
                receipt_status='ok',
                source_report='r1.json',
            )
            ev2 = LedgerEvent(
                ts=2000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='town_visit',
                duration_s=90.0,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
                source_report='r2.json',
            )
            path = record_ledger_event(ev1, ledger_dir=tmp)
            # Inject corrupt JSON, non-dict JSON, invalid event_type, valid ev2, then partial trailing line.
            with open(path, 'ab') as fh:
                fh.write(b'{not valid json at all\n')
                fh.write(b'[1, 2, 3]\n')
                fh.write(b'{"ts": 1500, "player_guid": "0xF", "event_type": "bogus_type"}\n')
            record_ledger_event(ev2, ledger_dir=tmp)
            with open(path, 'ab') as fh:
                fh.write(b'{"ts": 3000.0, "player_guid": "0x000000000000000F", "event_ty')

            rows = read_ledger_events(DEFAULT_ASF_GUID, ledger_dir=tmp)
            self.assertEqual([r.source_report for r in rows], ['r1.json', 'r2.json'])

    def test_04_idempotent_dedup_on_write_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ev_a = LedgerEvent(
                ts=1798501000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                duration_s=1200.0,
                xp_gain=8000,
                kills=40,
                run_id='field_duskwood_1798501000000000000',
                started_wall=1798501000.25,
                source_report='a/report.json',
            )
            # Same run_id & started_wall from different file path -> duplicate.
            ev_b = LedgerEvent(
                ts=1798501000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                duration_s=1200.0,
                xp_gain=8000,
                kills=40,
                run_id='field_duskwood_1798501000000000000',
                started_wall=1798501000.25,
                source_report='asf_live_dump.json',
            )
            record_ledger_event(ev_a, ledger_dir=tmp, skip_duplicate=True)
            record_ledger_event(ev_b, ledger_dir=tmp, skip_duplicate=True)
            self.assertEqual(len(read_ledger_events(DEFAULT_ASF_GUID, ledger_dir=tmp)), 1)

            # Force raw duplicate append, verify read_ledger_events(deduplicate=True) collapses it.
            record_ledger_event(ev_b, ledger_dir=tmp, skip_duplicate=False)
            self.assertEqual(len(read_ledger_events(DEFAULT_ASF_GUID, ledger_dir=tmp, deduplicate=False)), 2)
            self.assertEqual(len(read_ledger_events(DEFAULT_ASF_GUID, ledger_dir=tmp, deduplicate=True)), 1)


class TestNineMetricsAggregator(unittest.TestCase):
    def test_05_all_nine_metrics_exact_arithmetic(self) -> None:
        # Total active_field_s = 1500 + 2100 = 3600s (1.0 h, 60.0 min)
        # Total field_xp = 10000 + 14000 = 24000 -> combat_xp_per_hour = 24000.0
        # Total field_kills = 45 + 75 = 120 -> kills_per_minute = 120 / 60 = 2.0
        # Town visits: 60s, 90s, 150s -> sum=300s, avg=100.0, median=90.0
        # Transits: 4 events, durations 100+100+100+100 = 400s
        #   2 ok first_attempt=True, 1 ok first_attempt=False, 1 failed -> rate = 50.0%
        # Recoveries: 4 events, durations 50+50+50+50 = 200s (all non-productive)
        #   3 clean ok=True TASK_COMPLETED, 1 failed ok=False RECOVERY_REQUIRED -> rate = 75.0%
        # Manual intervention: 1 event, duration 100s (non-productive)
        # Total wall_s = (1800 + 2100) + 300 + 400 + 200 + 100 = 4900? Let's make total_wall_s = 7200s (exact 2.0 h)!
        # Field: 1800 + 2100 = 3900
        # Town: 60 + 90 + 150 = 300
        # Transit: 4 * 450 = 1800
        # Recovery: 4 * 250 = 1000
        # Manual: 200
        # Sum = 3900 + 300 + 1800 + 1000 + 200 = 7200.0s = exact 2.0 hours!
        # Non-productive_s:
        #   Field1=300, Field2=0, Town=0, Transit_failed=450, Recoveries=1000, Manual=200
        #   Sum = 1950s = 32.5 min -> 32.5 / 2.0 h = 16.25 min/h!
        # Deaths: Field1=2, Recovery_failed=1 -> total=3 -> 3 / 2.0 h = 1.5 /h!
        # Interventions:
        #   Explicit = 1 (at ts=50000)
        #   Inferred = 1 (failed transit BLOCKED at ts=10000, NOT followed by recovery/manual within 300s)
        #   + 1 (failed recovery RECOVERY_REQUIRED at ts=20000, NOT followed by manual within 300s)
        #   Total interventions (infer=True) = 3 -> 3 / 2.0 h = 1.5 /h!
        #   Total interventions (infer=False) = 1 -> 1 / 2.0 h = 0.5 /h!
        events = [
            LedgerEvent(
                ts=1000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                stage_id='duskwood_28_29',
                zone_key='duskwood',
                profile='duskwood-28-29',
                duration_s=1800.0,
                active_combat_s=1500.0,
                xp_gain=10000,
                kills=45,
                deaths=2,
                retreats=3,
                non_productive_s=300.0,
                ok=True,
                terminal_state=TerminalState.SAFE_OWNED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=4000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='town_visit',
                stage_id='duskwood_28_29',
                zone_key='duskwood',
                duration_s=60.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=4200.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='town_visit',
                stage_id='duskwood_28_29',
                zone_key='duskwood',
                duration_s=90.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=4400.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='town_visit',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=150.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=5000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='transit',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=450.0,
                ok=True,
                first_attempt=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=6000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='transit',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=450.0,
                ok=True,
                first_attempt=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=7000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='transit',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=450.0,
                ok=True,
                first_attempt=False,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='degraded',
            ),
            LedgerEvent(
                ts=10000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='transit',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=450.0,
                non_productive_s=450.0,
                ok=False,
                first_attempt=False,
                terminal_state=TerminalState.BLOCKED,
                receipt_status='failed',
            ),
            LedgerEvent(
                ts=15000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='recovery',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=250.0,
                non_productive_s=250.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=16000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='recovery',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=250.0,
                non_productive_s=250.0,
                ok=True,
                terminal_state=TerminalState.SAFE_OWNED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=17000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='recovery',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=250.0,
                non_productive_s=250.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=20000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='recovery',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=250.0,
                non_productive_s=250.0,
                deaths=1,
                ok=False,
                terminal_state=TerminalState.RECOVERY_REQUIRED,
                receipt_status='failed',
            ),
            LedgerEvent(
                ts=30000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                profile='stv-nesingwary-30-32',
                duration_s=2100.0,
                active_combat_s=2100.0,
                xp_gain=14000,
                kills=75,
                deaths=0,
                retreats=1,
                non_productive_s=0.0,
                ok=True,
                terminal_state=TerminalState.LOGOUT_CONFIRMED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=50000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='manual_intervention',
                stage_id='stv_30_31',
                zone_key='stranglethorn',
                duration_s=200.0,
                non_productive_s=200.0,
                ok=True,
                terminal_state=TerminalState.HANDOFF_CONFIRMED,
                receipt_status='ok',
                notes='manual bridge unstuck',
            ),
        ]

        summary = compute_campaign_metrics(events, infer_interventions=True)
        m = summary['metrics']
        t = summary['totals']

        self.assertEqual(t['total_wall_seconds'], 7200.0)
        self.assertEqual(t['active_field_seconds'], 3600.0)
        self.assertEqual(m['combat_xp_per_hour'], 24000.0)
        self.assertEqual(m['wall_clock_xp_per_hour'], 12000.0)
        self.assertEqual(m['kills_per_minute'], 2.0)
        self.assertEqual(m['deaths_per_hour'], 1.5)
        self.assertEqual(m['manual_interventions_per_hour'], 1.5)
        self.assertEqual(t['explicit_interventions'], 1)
        self.assertEqual(t['inferred_interventions'], 2)
        self.assertEqual(m['non_productive_minutes_per_hour'], 16.25)
        self.assertEqual(m['avg_town_prep_seconds'], 100.0)
        self.assertEqual(m['median_town_prep_seconds'], 90.0)
        self.assertEqual(m['cross_zone_first_pass_rate'], 50.0)
        self.assertEqual(m['auto_recovery_success_rate'], 75.0)

        # Breakdowns by stage_id & zone_key
        self.assertIn('duskwood_28_29', summary['by_stage'])
        self.assertIn('stv_30_31', summary['by_stage'])
        self.assertEqual(summary['by_stage']['duskwood_28_29']['combat_xp_per_hour'], 24000.0)
        self.assertEqual(summary['by_stage']['stv_30_31']['combat_xp_per_hour'], 24000.0)
        self.assertIn('duskwood', summary['by_zone'])
        self.assertIn('stranglethorn', summary['by_zone'])

        # Explicit-only toggle
        summary_explicit = compute_campaign_metrics(events, infer_interventions=False)
        self.assertEqual(summary_explicit['metrics']['manual_interventions_per_hour'], 0.5)
        self.assertEqual(summary_explicit['totals']['inferred_interventions'], 0)

    def test_06_inferred_intervention_suppressed_by_auto_recovery_and_explicit(self) -> None:
        events = [
            # Incident 1: field session dies -> RECOVERY_REQUIRED, immediately auto-recovered 30s later -> 0 inferred!
            LedgerEvent(
                ts=1000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                duration_s=600.0,
                deaths=1,
                ok=False,
                terminal_state=TerminalState.RECOVERY_REQUIRED,
                receipt_status='failed',
            ),
            LedgerEvent(
                ts=1630.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='recovery',
                duration_s=60.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
            # Incident 2: blocked transit followed 20s later by explicit manual_intervention -> 1 explicit, 0 inferred!
            LedgerEvent(
                ts=5000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='transit',
                duration_s=100.0,
                ok=False,
                terminal_state=TerminalState.BLOCKED,
                receipt_status='failed',
            ),
            LedgerEvent(
                ts=5120.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='manual_intervention',
                duration_s=40.0,
                ok=True,
                terminal_state=TerminalState.HANDOFF_CONFIRMED,
                receipt_status='ok',
            ),
        ]
        summary = compute_campaign_metrics(events, infer_interventions=True)
        self.assertEqual(summary['totals']['explicit_interventions'], 1)
        self.assertEqual(summary['totals']['inferred_interventions'], 0)
        self.assertEqual(summary['totals']['total_interventions'], 1)

    def test_07_edge_case_empty_ledger(self) -> None:
        summary = compute_campaign_metrics([], player_guid=DEFAULT_ASF_GUID)
        self.assertEqual(summary['event_count'], 0)
        for key, val in summary['metrics'].items():
            self.assertIsNone(val, f'expected None for empty ledger metric {key}')

    def test_08_edge_cases_zero_duration_zero_deaths_zero_transits(self) -> None:
        # Zero-duration events -> all rate metrics safely None
        zero_dur = [
            LedgerEvent(
                ts=100.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                duration_s=0.0,
                active_combat_s=0.0,
                xp_gain=0,
                kills=0,
                deaths=0,
            )
        ]
        s0 = compute_campaign_metrics(zero_dur)
        self.assertIsNone(s0['metrics']['combat_xp_per_hour'])
        self.assertIsNone(s0['metrics']['wall_clock_xp_per_hour'])
        self.assertIsNone(s0['metrics']['kills_per_minute'])
        self.assertIsNone(s0['metrics']['deaths_per_hour'])
        self.assertIsNone(s0['metrics']['avg_town_prep_seconds'])
        self.assertIsNone(s0['metrics']['cross_zone_first_pass_rate'])
        self.assertIsNone(s0['metrics']['auto_recovery_success_rate'])

        # Positive duration, 0 deaths, 0 transits, 0 recoveries, 0 town visits
        clean_field = [
            LedgerEvent(
                ts=200.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                duration_s=3600.0,
                active_combat_s=3600.0,
                xp_gain=18000,
                kills=90,
                deaths=0,
                ok=True,
                terminal_state=TerminalState.LOGOUT_CONFIRMED,
                receipt_status='ok',
            )
        ]
        s1 = compute_campaign_metrics(clean_field)
        self.assertEqual(s1['metrics']['deaths_per_hour'], 0.0)
        self.assertEqual(s1['metrics']['manual_interventions_per_hour'], 0.0)
        self.assertEqual(s1['metrics']['non_productive_minutes_per_hour'], 0.0)
        self.assertIsNone(s1['metrics']['avg_town_prep_seconds'])
        self.assertIsNone(s1['metrics']['cross_zone_first_pass_rate'])
        self.assertIsNone(s1['metrics']['auto_recovery_success_rate'])

    def test_09_degraded_receipt_tracking(self) -> None:
        degraded_receipt = ActionReceipt.build(
            'unlock_flight_master',
            [
                SubcheckReceipt('taxi_unlocked', True, required=True),
                SubcheckReceipt('close_taxi_frame', False, required=False, reason='frame_close_unverified'),
            ],
            terminal_state=TerminalState.SAFE_OWNED,
            reason='unlocked_unverified_close',
        )
        self.assertEqual(degraded_receipt.status, 'degraded')
        self.assertTrue(degraded_receipt.ok)

        ev = LedgerEvent.from_receipt(
            degraded_receipt,
            player_guid=DEFAULT_ASF_GUID,
            event_type='town_visit',
            ts=500.0,
            duration_s=42.0,
            zone_key='dustwallow',
        )
        self.assertTrue(ev.ok)
        self.assertEqual(ev.receipt_status, 'degraded')
        summary = compute_campaign_metrics([ev])
        self.assertEqual(summary['receipt_status_counts']['degraded'], 1)
        self.assertEqual(summary['by_event_type']['town_visit']['degraded'], 1)
        self.assertEqual(summary['metrics']['avg_town_prep_seconds'], 42.0)


class TestHistoricalReportParsing(unittest.TestCase):
    def test_10_parse_field_session_report_json_with_menu_inactive_and_retreats(self) -> None:
        report = {
            'run': 'field_duskwood_28_29_1798500979733801500',
            'started_wall': 1798500979.73,
            'deaths': 1,
            'errors': [],
            'phase_seconds': {
                'initial': 0.3,
                'world_entry_preflight': 0.5,
                'world_entry_wait_frames': 4.5,
                'patrol_leg': 600.0,
                'patrol_fight': 1100.0,
                'loot': 100.0,
                'rest': 200.0,
                'ghost_to_corpse': 55.0,
                'guard_standby': 60.0,
                'safe_menu_logout': 10.0,
            },
            'field_session': {
                'profile': 'duskwood-28-29',
                'route': 'duskwood_28_29_v1.json',
                'task_result': 'time_budget_complete',
                'safe_terminal': True,
                'durability_guard': {'player_guid': '0x000000000000000F'},
                'safety': {
                    'after': 'logout',
                    'result': 'menu_button_inactive',
                    'logout': {'ok': False, 'reason': 'menu_button_inactive'},
                    'escape_cycles': [{'reason': 'ambush'}],
                    'final': {
                        'player_guid': '0x000000000000000F',
                        'dead': False,
                        'combat': False,
                        'level': 30,
                        'xp': 1263,
                        'zone_hash': 16437,
                    },
                },
                'patrol': [
                    {
                        'started_mono': 5897899.29,
                        'elapsed_s': 2000.0,
                        'start_level': 29,
                        'start_xp': 14654,
                        'xp_total_gain': 22909,
                        'kills_with_xp': 136,
                        'incidents': [
                            {'kind': 'ambush', 'actions': ['fight', 'retreat'], 'retreat_mode': 'nav3d_retreat'},
                            {'kind': 'dynamic_hazard_recorded'},
                        ],
                    }
                ],
            },
            'patrol': {
                'started_mono': 5897899.29,
                'elapsed_s': 2000.0,
                'xp_total_gain': 22909,
                'kills_with_xp': 136,
            },
            'final': {
                'player_guid': '0x000000000000000F',
                'dead': False,
                'combat': False,
                'level': 30,
                'zone_hash': 16437,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            rep_dir = Path(tmp) / 'field_duskwood_28_29_1798500979733801500'
            rep_dir.mkdir()
            rep_path = rep_dir / 'report.json'
            rep_path.write_text(json.dumps(report), encoding='utf-8')

            ev = parse_field_report_to_event(rep_path, base_dir=tmp)
            self.assertIsNotNone(ev)
            assert ev is not None
            self.assertEqual(ev.event_type, 'field_session')
            self.assertEqual(ev.player_guid, DEFAULT_ASF_GUID)
            self.assertEqual(ev.stage_id, 'duskwood_28_29')
            self.assertEqual(ev.zone_key, 'duskwood')
            self.assertEqual(ev.profile, 'duskwood-28-29')
            # Ensure patrol was NOT double counted across field_session.patrol + top-level patrol.
            self.assertEqual(ev.xp_gain, 22909)
            self.assertEqual(ev.kills, 136)
            self.assertEqual(ev.deaths, 1)
            self.assertEqual(ev.retreats, 2)  # 1 incident retreat + 1 safety escape_cycle
            self.assertEqual(ev.level_start, 29)
            self.assertEqual(ev.level_end, 30)
            self.assertTrue(ev.menu_button_inactive)
            self.assertIs(ev.terminal_state, TerminalState.SAFE_OWNED)
            self.assertEqual(ev.receipt_status, 'degraded')
            self.assertAlmostEqual(ev.duration_s, 2130.3, places=2)
            self.assertAlmostEqual(ev.active_combat_s, 2000.0, places=2)
            # non-prod: 0.5 + 4.5 + 55.0 + 60.0 + 10.0 = 130.0
            self.assertAlmostEqual(ev.non_productive_s, 130.0, places=2)

    def test_11_dedup_report_json_and_asf_live_json_for_same_run(self) -> None:
        run_id = 'field_duskwood_28_29_1798500979733801500'
        report_json = {
            'run': run_id,
            'started_wall': 1798500979.73,
            'deaths': 0,
            'errors': [],
            'phase_seconds': {'patrol_leg': 500.0, 'patrol_fight': 700.0},
            'field_session': {
                'profile': 'duskwood-28-29',
                'task_result': 'time_budget_complete',
                'durability_guard': {'player_guid': DEFAULT_ASF_GUID},
                'atlas_hazards': {'last_event_id': f'{run_id}_add_5'},
                'patrol': [{'started_mono': 12345.0, 'elapsed_s': 1200.0, 'xp_total_gain': 9000, 'kills_with_xp': 45}],
            },
            'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 29, 'zone_hash': 16437},
        }
        live_dump = {
            'profile': 'duskwood-28-29',
            'task_result': 'time_budget_complete',
            'durability_guard': {'player_guid': DEFAULT_ASF_GUID},
            'atlas_hazards': {'last_event_id': f'{run_id}_add_5'},
            'patrol': [{'started_mono': 12345.0, 'elapsed_s': 1200.0, 'xp_total_gain': 9000, 'kills_with_xp': 45}],
            'safety': {'after': 'guard', 'result': 'guard_completed', 'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 29}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            rep_dir = Path(tmp) / run_id
            rep_dir.mkdir()
            (rep_dir / 'report.json').write_text(json.dumps(report_json), encoding='utf-8')
            (Path(tmp) / 'asf_duskwood_28_29_v1_live.json').write_text(json.dumps(live_dump), encoding='utf-8')

            events = scan_historical_reports([tmp], player_guid=DEFAULT_ASF_GUID, base_dir=tmp)
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0].source_report.endswith('report.json'))

    def test_12_parse_sell_junk_and_unlock_flight_master_reports(self) -> None:
        sell_report = {
            'run': 'sell_junk_1798449314377989600',
            'started_wall': 1798449314.38,
            'deaths': 0,
            'errors': [],
            'sell_junk': {
                'result': 'sold_junk',
                'npc_name': 'Edwina Monzor',
                'sell_profile': 'aggressive_leveling',
                'elapsed_s': 83.02,
            },
            'phase_seconds': {'initial': 0.25, 'town_target_npc': 2.0, 'town_sell_junk': 60.0, 'town_repair_after_sell': 6.0},
            'safe_finish': {'after': 'none', 'result': 'drained_no_logout', 'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 24, 'zone_hash': 27655}},
            'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 24, 'zone_hash': 27655},
        }
        unlock_report = {
            'run': 'unlock_flight_master_theramore_1798592678174006700',
            'started_wall': 1798592678.17,
            'deaths': 0,
            'errors': [],
            'unlock_flight_master': {
                'node': 'theramore',
                'result': 'unlocked_unverified_close',
            },
            'phase_seconds': {'initial': 0.3, 'walk_route_guarded': 2.2, 'town_target_npc': 3.5, 'town_interact_npc': 2.8, 'town_close_taxi_frame': 6.1, 'guard_standby': 19.1},
            'safe_finish': {'after': 'guard', 'result': 'character_selection_confirmed'},
            'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 36, 'zone_hash': 2294},
        }
        with tempfile.TemporaryDirectory() as tmp:
            d1 = Path(tmp) / 'sell_junk_1798449314377989600'
            d1.mkdir()
            p1 = d1 / 'report.json'
            p1.write_text(json.dumps(sell_report), encoding='utf-8')

            d2 = Path(tmp) / 'unlock_flight_master_theramore_1798592678174006700'
            d2.mkdir()
            p2 = d2 / 'report.json'
            p2.write_text(json.dumps(unlock_report), encoding='utf-8')

            ev1 = parse_field_report_to_event(p1, base_dir=tmp)
            ev2 = parse_field_report_to_event(p2, base_dir=tmp)
            assert ev1 is not None and ev2 is not None
            self.assertEqual(ev1.event_type, 'town_visit')
            self.assertTrue(ev1.ok)
            self.assertEqual(ev1.receipt_status, 'ok')
            self.assertAlmostEqual(ev1.duration_s, 83.02, places=2)

            self.assertEqual(ev2.event_type, 'town_visit')
            self.assertTrue(ev2.ok)
            self.assertEqual(ev2.receipt_status, 'degraded')
            self.assertIs(ev2.terminal_state, TerminalState.LOGOUT_CONFIRMED)
            self.assertEqual(ev2.zone_key, 'dustwallow')

    def test_13_parse_flight_boat_and_recovery_reports(self) -> None:
        fly_json = {
            'ok': True,
            'result': 'arrival_confirmed',
            'from_node': 'stormwind',
            'dest_name': 'Darkshire, Duskwood',
            'dest_node_id': 12,
            'flight_elapsed_s': 148.44,
            'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 30, 'zone_hash': 16437},
        }
        boat_json = {
            'run': 'boat_menethil_to_theramore_1798588800557712600',
            'started_wall': 1798588800.56,
            'deaths': 0,
            'errors': [],
            'boat': {
                'direction': 'menethil_to_theramore',
                'origin_zone_hash': 27655,
                'dest_zone_hash': 2294,
                'result': 'boat_transition_timeout',
            },
            'phase_seconds': {'initial': 0.4, 'walk_route_guarded': 200.0, 'guard_standby': 100.0},
            'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 36, 'zone_hash': 27655},
        }
        rec_json = {
            'run': 'recover_1798554500908222800',
            'started_wall': 1798554500.91,
            'deaths': 0,
            'errors': [],
            'recovery': {
                'result': 'exit_combat_unresolved',
            },
            'phase_seconds': {'initial': 0.4, 'ghost_to_corpse': 18.8, 'corpse_popup_accept': 2.1, 'live_corpse_exit': 7.2, 'safe_finish_ambush_defense': 17.0},
            'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': True, 'level': 32, 'zone_hash': 7960},
        }
        with tempfile.TemporaryDirectory() as tmp:
            p_fly = Path(tmp) / 'asf_lv30_fly_darkshire_v2.json'
            p_fly.write_text(json.dumps(fly_json), encoding='utf-8')

            d_boat = Path(tmp) / 'boat_menethil_to_theramore_1798588800557712600'
            d_boat.mkdir()
            p_boat = d_boat / 'report.json'
            p_boat.write_text(json.dumps(boat_json), encoding='utf-8')

            d_rec = Path(tmp) / 'recover_1798554500908222800'
            d_rec.mkdir()
            p_rec = d_rec / 'report.json'
            p_rec.write_text(json.dumps(rec_json), encoding='utf-8')

            ev_fly = parse_field_report_to_event(p_fly, base_dir=tmp)
            ev_boat = parse_field_report_to_event(p_boat, base_dir=tmp)
            ev_rec = parse_field_report_to_event(p_rec, base_dir=tmp)
            assert ev_fly and ev_boat and ev_rec

            self.assertEqual(ev_fly.event_type, 'transit')
            self.assertTrue(ev_fly.ok)
            self.assertTrue(ev_fly.first_attempt)
            self.assertAlmostEqual(ev_fly.duration_s, 148.44, places=2)

            self.assertEqual(ev_boat.event_type, 'transit')
            self.assertFalse(ev_boat.ok)
            self.assertFalse(ev_boat.first_attempt)
            self.assertAlmostEqual(ev_boat.non_productive_s, ev_boat.duration_s, places=2)

            self.assertEqual(ev_rec.event_type, 'recovery')
            self.assertFalse(ev_rec.ok)
            self.assertIs(ev_rec.terminal_state, TerminalState.RECOVERY_REQUIRED)
            self.assertAlmostEqual(ev_rec.non_productive_s, ev_rec.duration_s, places=2)

            # Also verify revived_safe (clean recovery), spirit_healer timeout (failed recovery),
            # and walk stop_condition (clean first-pass transit).
            p_rev_ok = Path(tmp) / 'asf_revive_ok.json'
            p_rev_ok.write_text(
                json.dumps({
                    'result': 'revived_safe',
                    'elapsed_s': 28.5,
                    'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 32, 'zone_hash': 7960},
                }),
                encoding='utf-8',
            )
            p_sh_fail = Path(tmp) / 'asf_sh_fail.json'
            p_sh_fail.write_text(
                json.dumps({
                    'result': 'spirit_healer_confirm_timeout',
                    'elapsed_s': 45.0,
                    'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': True, 'combat': False, 'level': 32},
                }),
                encoding='utf-8',
            )
            p_walk_stop = Path(tmp) / 'asf_walk_zone_entry.json'
            p_walk_stop.write_text(
                json.dumps({
                    'result': 'stop_condition',
                    'legs': [1, 2],
                    'waypoints': [1, 2],
                    'elapsed_s': 95.0,
                    'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 32, 'zone_hash': 7960},
                }),
                encoding='utf-8',
            )
            ev_rev_ok = parse_field_report_to_event(p_rev_ok, base_dir=tmp)
            ev_sh_fail = parse_field_report_to_event(p_sh_fail, base_dir=tmp)
            ev_walk_stop = parse_field_report_to_event(p_walk_stop, base_dir=tmp)
            assert ev_rev_ok and ev_sh_fail and ev_walk_stop
            self.assertEqual(ev_rev_ok.event_type, 'recovery')
            self.assertTrue(ev_rev_ok.ok)
            self.assertEqual(ev_rev_ok.receipt_status, 'ok')
            self.assertEqual(ev_sh_fail.event_type, 'recovery')
            self.assertFalse(ev_sh_fail.ok)
            self.assertEqual(ev_walk_stop.event_type, 'transit')
            self.assertTrue(ev_walk_stop.ok)
            self.assertTrue(ev_walk_stop.first_attempt)

    def test_14_scan_filters_guid_and_skips_status_and_calibration(self) -> None:
        other_guid = '0x00000000000000AA'
        with tempfile.TemporaryDirectory() as tmp:
            # Valid Asf fly report
            (Path(tmp) / 'asf_fly_1.json').write_text(
                json.dumps({'ok': True, 'result': 'arrival_confirmed', 'from_node': 'a', 'flight_elapsed_s': 60.0, 'final': {'player_guid': DEFAULT_ASF_GUID}}),
                encoding='utf-8',
            )
            # Other character fly report
            (Path(tmp) / 'other_fly_1.json').write_text(
                json.dumps({'ok': True, 'result': 'arrival_confirmed', 'from_node': 'a', 'flight_elapsed_s': 60.0, 'final': {'player_guid': other_guid}}),
                encoding='utf-8',
            )
            # Status snapshot (must skip)
            (Path(tmp) / 'asf_boat_check_status.json').write_text(
                json.dumps({'player_guid': DEFAULT_ASF_GUID, 'result': 'ok'}),
                encoding='utf-8',
            )
            # Calibration dir (must skip)
            cal = Path(tmp) / 'fourway_continuous_1794907726483185200'
            cal.mkdir()
            (cal / 'report.json').write_text(
                json.dumps({'run': 'fourway_continuous_1794907726483185200', 'final': {'player_guid': DEFAULT_ASF_GUID}}),
                encoding='utf-8',
            )

            asf_events = scan_historical_reports([tmp], player_guid=DEFAULT_ASF_GUID, base_dir=tmp)
            self.assertEqual(len(asf_events), 1)
            self.assertEqual(asf_events[0].player_guid, DEFAULT_ASF_GUID)

            other_events = scan_historical_reports([tmp], player_guid=other_guid, base_dir=tmp)
            self.assertEqual(len(other_events), 1)
            self.assertEqual(other_events[0].player_guid, other_guid)


class TestMarkdownAndCLI(unittest.TestCase):
    def test_15_format_metrics_markdown_includes_all_nine_metrics(self) -> None:
        events = [
            LedgerEvent(
                ts=1798500000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='field_session',
                stage_id='duskwood_28_29',
                zone_key='duskwood',
                duration_s=1800.0,
                active_combat_s=1800.0,
                xp_gain=9000,
                kills=45,
                deaths=0,
                terminal_state=TerminalState.SAFE_OWNED,
                receipt_status='ok',
            ),
            LedgerEvent(
                ts=1798502000.0,
                player_guid=DEFAULT_ASF_GUID,
                event_type='town_visit',
                stage_id='duskwood_28_29',
                zone_key='duskwood',
                duration_s=75.0,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
            ),
        ]
        summary = compute_campaign_metrics(events)
        md = format_metrics_markdown(summary)
        for metric_key in (
            'combat_xp_per_hour',
            'wall_clock_xp_per_hour',
            'kills_per_minute',
            'deaths_per_hour',
            'manual_interventions_per_hour',
            'non_productive_minutes_per_hour',
            'avg_town_prep_seconds',
            'cross_zone_first_pass_rate',
            'auto_recovery_success_rate',
        ):
            self.assertIn(metric_key, md)
        self.assertIn('duskwood_28_29', md)
        self.assertIn('Breakdown by Zone', md)

    def test_16_cli_scan_only_backfill_and_record_manual_intervention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reports_dir = Path(tmp) / 'reports'
            ledger_dir = Path(tmp) / 'ledger'
            reports_dir.mkdir()
            (reports_dir / 'asf_fly_smoke.json').write_text(
                json.dumps({
                    'ok': True,
                    'result': 'arrival_confirmed',
                    'from_node': 'stormwind',
                    'dest_name': 'Darkshire, Duskwood',
                    'flight_elapsed_s': 120.0,
                    'final': {'player_guid': DEFAULT_ASF_GUID, 'level': 30, 'zone_hash': 16437},
                }),
                encoding='utf-8',
            )
            fs_dir = reports_dir / 'field_duskwood_28_29_1798500979733801500'
            fs_dir.mkdir()
            (fs_dir / 'report.json').write_text(
                json.dumps({
                    'run': 'field_duskwood_28_29_1798500979733801500',
                    'started_wall': 1798500979.73,
                    'deaths': 0,
                    'errors': [],
                    'phase_seconds': {'patrol_fight': 900.0, 'patrol_leg': 900.0},
                    'field_session': {
                        'profile': 'duskwood-28-29',
                        'task_result': 'time_budget_complete',
                        'durability_guard': {'player_guid': DEFAULT_ASF_GUID},
                        'patrol': [{'started_mono': 10.0, 'elapsed_s': 1800.0, 'xp_total_gain': 10000, 'kills_with_xp': 60}],
                    },
                    'final': {'player_guid': DEFAULT_ASF_GUID, 'dead': False, 'combat': False, 'level': 30, 'zone_hash': 16437},
                }),
                encoding='utf-8',
            )

            # 1. --scan-only --format json (must NOT create ledger file)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = campaign_metrics.main([
                    '--scan-only',
                    '--guid', DEFAULT_ASF_GUID,
                    '--dirs', str(reports_dir),
                    '--ledger-dir', str(ledger_dir),
                    '--format', 'json',
                ])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed['event_count'], 2)
            self.assertEqual(parsed['metrics']['combat_xp_per_hour'], 20000.0)
            self.assertEqual(parsed['metrics']['kills_per_minute'], 2.0)
            self.assertEqual(parsed['metrics']['cross_zone_first_pass_rate'], 100.0)
            self.assertFalse(ledger_path_for_guid(DEFAULT_ASF_GUID, ledger_dir=ledger_dir).exists())

            # 2. --scan-only --format markdown
            buf_md = io.StringIO()
            with contextlib.redirect_stdout(buf_md):
                rc_md = campaign_metrics.main([
                    '--scan-only',
                    '--guid', DEFAULT_ASF_GUID,
                    '--dirs', str(reports_dir),
                    '--format', 'markdown',
                ])
            self.assertEqual(rc_md, 0)
            self.assertIn('9-Metric Efficiency Baseline', buf_md.getvalue())

            # 3. --backfill idempotency (run twice)
            bf1 = backfill_historical_reports([reports_dir], player_guid=DEFAULT_ASF_GUID, ledger_dir=ledger_dir)
            self.assertEqual(bf1['appended'], 2)
            self.assertEqual(bf1['skipped_duplicate'], 0)
            bf2 = backfill_historical_reports([reports_dir], player_guid=DEFAULT_ASF_GUID, ledger_dir=ledger_dir)
            self.assertEqual(bf2['appended'], 0)
            self.assertEqual(bf2['skipped_duplicate'], 2)

            # 4. --record-manual-intervention via CLI
            buf_mi = io.StringIO()
            with contextlib.redirect_stdout(buf_mi):
                rc_mi = campaign_metrics.main([
                    '--record-manual-intervention',
                    '--guid', DEFAULT_ASF_GUID,
                    '--ledger-dir', str(ledger_dir),
                    '--note', 'operator rescued stuck boat',
                    '--duration', '35',
                    '--format', 'json',
                ])
            self.assertEqual(rc_mi, 0)
            mi_out = json.loads(buf_mi.getvalue())
            self.assertTrue(mi_out['recorded'])
            self.assertEqual(mi_out['event']['event_type'], 'manual_intervention')
            self.assertEqual(mi_out['event']['notes'], 'operator rescued stuck boat')
            self.assertEqual(len(read_ledger_events(DEFAULT_ASF_GUID, ledger_dir=ledger_dir)), 3)


if __name__ == '__main__':
    unittest.main()
