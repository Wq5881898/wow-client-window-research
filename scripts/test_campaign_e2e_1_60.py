"""Phase 4B-2 (P2-3): Full Lv1-60 Campaign E2E Replay & Static Transit Continuity Gate.

100% offline & deterministic (zero live WoW window access, zero chat commands per HR-004):
- Drives `run_campaign_loop` across EVERY stage in `campaign_stages_v1.json` (Lv1 -> Lv60)
  verifying HR-022 level-band alignment, zero-None profiles, training/mail/flight-unlock
  milestones, optional Lv20/40 riding (both gold-sufficient & gold-insufficient non-blocking),
  7200s window handoff + disk `CharacterProgressStore` reload, and full 9-KPI `metrics_ledger.py`
  observability integration.
- Enforces the Static Transit Continuity Gate over `STATIC_TRANSIT_EDGES` in `travel/router.py`,
  validating every overland route file exists, loads non-empty 3D waypoints via the upgraded
  `campaign_live.load_overland_waypoints_world`, and meets world-coordinate endpoint continuity
  (with explicit `PENDING_OVERLAND_BAKE_EDGES` allowlist for known Phase-4-pending placeholders).
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.campaign import (
    CampaignConfig,
    evaluate_optional_riding_milestone,
    load_campaign_stages,
    resolve_stage_for_level,
)
from wowclient.campaign_live import (
    _ROUTES_DIR,
    _node_anchor_world_xy,
    load_overland_waypoints_world,
)
from wowclient.campaign_runner import run_campaign_loop
from wowclient.char_progress import CharacterProgressStore
from wowclient.constants import HASH_ZONE_ELWYNN_FOREST
from wowclient.field_session import FIELD_PROFILES, load_field_profile
from wowclient.metrics_ledger import (
    LedgerEvent,
    compute_campaign_metrics,
    format_metrics_markdown,
    read_ledger_events,
    record_ledger_event,
)
from wowclient.receipts import ActionReceipt, SubcheckReceipt, TerminalState
from wowclient.run_context import RunContext
from wowclient.town_service import FlightUnlockTracker
from wowclient.travel.router import STATIC_TRANSIT_EDGES, TRANSIT_NODES, TransitLeg, plan_transit
from wowclient.zone_registry import get_zone_spec


# All 1-60 overland corridors are now baked & verified end-to-end (ZERO pending placeholders!).
# Any NEW discontinuous placeholder added to STATIC_TRANSIT_EDGES fails CI immediately.
PENDING_OVERLAND_BAKE_EDGES: frozenset[tuple[str, str]] = frozenset()

# Tight hub-to-hub verified overland corridors expected to anchor within 600 yd.
TIGHT_HUB_CORRIDOR_EDGES: frozenset[tuple[str, str]] = frozenset({
    ('goldshire', 'stormwind'),
    ('stormwind', 'goldshire'),
    ('stormwind', 'darkshire'),
    ('darkshire', 'stormwind'),
    ('darkshire', 'rebel_camp'),
    ('rebel_camp', 'darkshire'),
    ('rebel_camp', 'nesingwary'),
    ('nesingwary', 'rebel_camp'),
    ('ironforge', 'menethil'),
    ('menethil', 'ironforge'),
    ('menethil', 'chillwind_camp'),
    ('chillwind_camp', 'menethil'),
    ('theramore', 'dustwallow'),
    ('dustwallow', 'theramore'),
    ('tanaris_field', 'gadgetzan'),
    ('gadgetzan', 'tanaris_field'),
    ('wpl_field', 'chillwind_camp'),
    ('chillwind_camp', 'wpl_field'),
    ('auberdine', 'talonbranch_glade'),
    ('talonbranch_glade', 'auberdine'),
    ('talonbranch_glade', 'everlook'),
    ('everlook', 'talonbranch_glade'),
    ('auberdine', 'everlook'),
    ('everlook', 'auberdine'),
})

MAX_OVERLAND_ANCHOR_GAP_YD: float = 2000.0
TIGHT_OVERLAND_ANCHOR_GAP_YD: float = 600.0


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += float(dt)


def _build_campaign_harness(
    *,
    guid: str,
    start_level: int = 1,
    start_zone_hash: int = HASH_ZONE_ELWYNN_FOREST,
    start_copper: int = 1000,
    copper_per_level: int = 25000,
    inject_death_at_level: int | None = None,
    ledger_dir: Path | None = None,
    clock: _FakeClock | None = None,
) -> dict:
    """Build a deterministic offline mocked world + handlers for `run_campaign_loop`."""
    clk = clock or _FakeClock()
    state: dict = {
        'player_guid': guid,
        'char_name': 'E2EMage',
        'class_name': 'MAGE',
        'level': int(start_level),
        'xp': 0,
        'xp_max': 1000,
        'zone_hash': int(start_zone_hash),
        'health': 120 + int(start_level) * 35,
        'max_health': 120 + int(start_level) * 35,
        'bag_items': 10,
        'min_durability_pct': 100.0,
        'copper': int(start_copper),
        'learned_riding_skills': [],
        'dead': False,
        'ghost': False,
        'combat': False,
        'chat_open': False,
        'game_menu': False,
        'in_field': True,
        'at_hub_key': None,
        'hearth_ready': True,
    }

    records: dict = {
        'stages_visited': [],
        'profiles_ground': [],
        'grind_level_checks': [],
        'trained_levels': [],
        'mail_milestones': [],
        'flights_unlocked': [],
        'riding_observations': [],
        'riding_learned': [],
        'transit_legs': [],
        'recoveries': 0,
        'death_injected': False,
    }

    def _emit_ledger(ev: LedgerEvent) -> None:
        if ledger_dir is not None:
            record_ledger_event(ev, ledger_dir=ledger_dir)

    def read_state() -> dict:
        return dict(state)

    def release_fn(_st: dict | None = None) -> dict:
        state['ghost'] = True
        clk.advance(15.0)
        return {'ok': True, 'result': 'spirit_released'}

    def corpse_run_fn(_st: dict | None = None) -> dict:
        state['dead'] = False
        state['ghost'] = False
        state['corpse_exists'] = False
        state['health'] = state['max_health']
        records['recoveries'] += 1
        clk.advance(45.0)
        _emit_ledger(LedgerEvent(
            ts=clk(),
            player_guid=guid,
            event_type='recovery',
            stage_id=(resolve_stage_for_level(state['level']).stage_id if resolve_stage_for_level(state['level']) else None),
            zone_key=(resolve_stage_for_level(state['level']).zone_key if resolve_stage_for_level(state['level']) else None),
            duration_s=60.0,
            deaths=1,
            non_productive_s=60.0,
            ok=True,
            terminal_state=TerminalState.SAFE_OWNED,
            receipt_status='ok',
            notes='revived_safe',
        ))
        return {'ok': True, 'result': 'revived_safe'}

    def _exec_leg(leg: TransitLeg) -> dict:
        records['transit_legs'].append((leg.kind, leg.from_node, leg.to_node))
        clk.advance(35.0 if leg.kind == 'overland' else 50.0)
        dest = TRANSIT_NODES.get(leg.to_node)
        if dest is not None:
            if dest.zone_hash is not None:
                state['zone_hash'] = int(dest.zone_hash)
            if dest.is_field:
                state['in_field'] = True
                state['at_hub_key'] = None
            else:
                state['in_field'] = False
                state['at_hub_key'] = dest.key
        if leg.kind == 'hearth':
            state['hearth_ready'] = False
        st_stage = resolve_stage_for_level(state['level'])
        _emit_ledger(LedgerEvent(
            ts=clk(),
            player_guid=guid,
            event_type='transit',
            stage_id=(st_stage.stage_id if st_stage else None),
            zone_key=(st_stage.zone_key if st_stage else None),
            duration_s=40.0,
            non_productive_s=10.0,
            ok=True,
            terminal_state=TerminalState.TASK_COMPLETED,
            receipt_status='ok',
            first_attempt=True,
            notes=f'{leg.kind}:{leg.from_node}->{leg.to_node}',
        ))
        return {'ok': True, 'result': 'arrived'}

    def _town_step(name: str):
        def _fn(step: dict) -> dict:
            clk.advance(18.0)
            hub_key = step.get('hub_key')
            if hub_key and hub_key in TRANSIT_NODES:
                node = TRANSIT_NODES[hub_key]
                if node.zone_hash is not None:
                    state['zone_hash'] = int(node.zone_hash)
                state['in_field'] = False
                state['at_hub_key'] = hub_key

            if name == 'unlock_flight':
                fm_key = step.get('flight_master_key')
                if fm_key:
                    records['flights_unlocked'].append(str(fm_key))
            elif name == 'vendor_sell_repair':
                state['bag_items'] = 12
                state['min_durability_pct'] = 100.0
                state['copper'] = int(state['copper']) + 3500
            elif name == 'train_mage':
                records['trained_levels'].append(int(state['level']))
            elif name == 'mailbox_loot_equip':
                mlv = step.get('mail_milestone_level') or state['level']
                records['mail_milestones'].append(int(mlv))

            st_stage = resolve_stage_for_level(state['level'])
            _emit_ledger(LedgerEvent(
                ts=clk(),
                player_guid=guid,
                event_type='town_visit',
                stage_id=(st_stage.stage_id if st_stage else None),
                zone_key=(st_stage.zone_key if st_stage else None),
                duration_s=24.0,
                non_productive_s=4.0,
                ok=True,
                terminal_state=TerminalState.TASK_COMPLETED,
                receipt_status='ok',
                notes=f'{hub_key}:{name}',
            ))
            return {
                'ok': True,
                'result': 'ok',
                'receipt': ActionReceipt.build(
                    name,
                    [SubcheckReceipt(name=name, ok=True, required=True)],
                ).to_dict(),
            }
        return _fn

    def grind_fn(dec, run_ctx: RunContext) -> dict:
        lv = int(state['level'])
        stage = resolve_stage_for_level(lv)
        records['grind_level_checks'].append({
            'level': lv,
            'stage_id': dec.stage_id,
            'field_profile': dec.field_profile,
            'target_zone': dec.target_zone.key if dec.target_zone else None,
            'stage_min': stage.level_min if stage else None,
            'stage_max': stage.level_max if stage else None,
            'optional_riding': dec.optional_riding,
        })
        if dec.stage_id and dec.stage_id not in records['stages_visited']:
            records['stages_visited'].append(dec.stage_id)
        if dec.field_profile:
            records['profiles_ground'].append((lv, dec.field_profile))

        # Track optional Lv20/40 riding milestone evaluation & simulate purchase when eligible.
        if dec.optional_riding is not None:
            records['riding_observations'].append((lv, dict(dec.optional_riding)))
            if dec.optional_riding.get('status') == 'eligible':
                skill = str(dec.optional_riding['skill'])
                cost = int(dec.optional_riding.get('min_copper', 0) or 0)
                if skill not in state['learned_riding_skills'] and int(state['copper']) >= cost:
                    state['copper'] = int(state['copper']) - cost
                    state['learned_riding_skills'] = list(state['learned_riding_skills']) + [skill]
                    records['riding_learned'].append((lv, skill))
                    setattr(run_ctx, 'riding_skill_level', 150 if skill == 'journeyman_riding' else 75)

        # Simulate field grind: 180s active combat, XP + kills + copper gain, level up by +1.
        clk.advance(180.0)
        xp_gain = 1200 + lv * 450
        kills = 12 + (lv % 5)
        state['in_field'] = True
        state['at_hub_key'] = None
        state['level'] = lv + 1
        state['max_health'] = 120 + (lv + 1) * 35
        state['health'] = state['max_health']
        state['copper'] = int(state['copper']) + int(copper_per_level)
        state['hearth_ready'] = True
        # Periodically fill bags to exercise vendor sell/repair flow.
        if (lv + 1) % 7 == 0:
            state['bag_items'] = 76
            state['min_durability_pct'] = 42.0

        # Optionally inject one death so entry-gate recovery path & KPI #9 are verified end-to-end.
        if (
            inject_death_at_level is not None
            and not records['death_injected']
            and state['level'] == int(inject_death_at_level)
        ):
            state['dead'] = True
            state['ghost'] = True
            state['corpse_exists'] = True
            records['death_injected'] = True

        _emit_ledger(LedgerEvent(
            ts=clk(),
            player_guid=guid,
            event_type='field_session',
            stage_id=dec.stage_id,
            zone_key=(dec.target_zone.key if dec.target_zone else None),
            profile=dec.field_profile,
            duration_s=180.0,
            active_combat_s=162.0,
            xp_gain=xp_gain,
            kills=kills,
            deaths=0,
            non_productive_s=18.0,
            ok=True,
            terminal_state=TerminalState.TASK_COMPLETED,
            receipt_status='ok',
            level_start=lv,
            level_end=lv + 1,
        ))
        return {'ok': True, 'result': 'level_up', 'kills': kills, 'xp_gained': xp_gain}

    return {
        'state': state,
        'records': records,
        'clock': clk,
        'read_state': read_state,
        'entry_handlers': {
            'release_fn': release_fn,
            'corpse_run_fn': corpse_run_fn,
        },
        'town_handlers': {
            'unlock_flight': _town_step('unlock_flight'),
            'vendor_sell_repair': _town_step('vendor_sell_repair'),
            'bind_hearthstone': _town_step('bind_hearthstone'),
            'train_mage': _town_step('train_mage'),
            'mailbox_loot_equip': _town_step('mailbox_loot_equip'),
            'sync_consumables': _town_step('sync_consumables'),
            'sync_mana_gem': _town_step('sync_mana_gem'),
            'optional_riding': _town_step('optional_riding'),
        },
        'transit_handlers': {
            'hearth': _exec_leg,
            'flight': _exec_leg,
            'tram': _exec_leg,
            'boat': _exec_leg,
            'overland': _exec_leg,
        },
        'grind_fn': grind_fn,
    }


class TestCampaignE2ELv1To60Replay(unittest.TestCase):
    def test_full_lv1_to_lv60_replay_visits_all_21_stages_milestones_and_metrics_ledger(self):
        guid = '0x000000000000E2E1'
        idx = load_campaign_stages(force_reload=True)
        expected_stage_ids = [s.stage_id for s in idx.stages]
        self.assertEqual(len(expected_stage_ids), 22)

        with tempfile.TemporaryDirectory() as td:
            ledger_dir = Path(td) / 'ledger'
            progress_path = Path(td) / 'char_progress_v1.json'
            store = CharacterProgressStore(path=progress_path)

            h = _build_campaign_harness(
                guid=guid,
                start_level=1,
                start_zone_hash=HASH_ZONE_ELWYNN_FOREST,
                start_copper=25000,
                copper_per_level=22000,  # Enough for Lv20 (50k) & Lv40 (600k) riding milestones!
                inject_death_at_level=27,
                ledger_dir=ledger_dir,
            )
            ctx = RunContext()
            tracker = FlightUnlockTracker(['stormwind'])

            res = run_campaign_loop(
                h['read_state'],
                cfg=CampaignConfig(target_level=60),
                ctx=ctx,
                entry_handlers=h['entry_handlers'],
                town_handlers=h['town_handlers'],
                transit_handlers=h['transit_handlers'],
                grind_fn=h['grind_fn'],
                unlocked_flights=tracker,
                progress_store=store,
                player_guid=guid,
                max_steps=400,
                clock=h['clock'],
            )

            self.assertTrue(res['ok'], res)
            self.assertEqual(res['reason'], 'target_level_reached:60')
            self.assertEqual(res['terminal_state'], TerminalState.TASK_COMPLETED.value)
            self.assertEqual(h['state']['level'], 60)

            rec = h['records']
            # 1. Every stage in campaign_stages_v1.json visited (except Lv59-60 starts at 59 -> reaches 60).
            self.assertEqual(rec['stages_visited'], expected_stage_ids)

            # 2. HR-022 & zero-None profile verification across EVERY grind step Lv1..59.
            self.assertEqual(len(rec['grind_level_checks']), 59)
            for chk in rec['grind_level_checks']:
                lv = chk['level']
                prof = chk['field_profile']
                self.assertIsNotNone(prof, f'Lv{lv} resolved None field_profile')
                self.assertIn(prof, FIELD_PROFILES, f'Lv{lv} unknown profile {prof}')
                loaded_prof = load_field_profile(prof)
                self.assertIsNotNone(loaded_prof)
                # HR-022: player level strictly within stage [level_min, level_max] (zero outleveled lag > 2).
                self.assertLessEqual(chk['stage_min'], lv, f'Lv{lv} below stage_min {chk}')
                self.assertGreaterEqual(chk['stage_max'], lv, f'Lv{lv} exceeded stage_max {chk}')
                # Zero Wetlands leveling detour for Human Mage.
                self.assertNotEqual(chk['target_zone'], 'wetlands')

            # 3. Milestones verified: training, all 5 mail tiers, HR-026 flight unlocks, Lv20/40 riding.
            self.assertIn(10, rec['trained_levels'])
            self.assertIn(20, rec['trained_levels'])
            self.assertIn(40, rec['trained_levels'])
            self.assertIn(58, rec['trained_levels'])
            self.assertEqual(sorted(set(rec['mail_milestones'])), [10, 20, 30, 40, 50])
            for expected_fm in (
                'sentinel_hill', 'darkshire', 'rebel_camp',
                'theramore', 'gadgetzan', 'chillwind_camp', 'everlook',
            ):
                self.assertIn(expected_fm, tracker, f'HR-026 missing unlock: {expected_fm}')
            learned_skills = {skill for _lv, skill in rec['riding_learned']}
            self.assertEqual(learned_skills, {'apprentice_riding', 'journeyman_riding'})
            self.assertEqual(rec['recoveries'], 1)

            # 4. Metrics ledger integration: all 9 KPIs computed cleanly from disk JSONL!
            events = read_ledger_events(guid, ledger_dir=ledger_dir)
            self.assertGreater(len(events), 100)
            summary = compute_campaign_metrics(events, player_guid=guid)
            metrics = summary['metrics']
            required_9_kpis = (
                'combat_xp_per_hour',
                'wall_clock_xp_per_hour',
                'kills_per_minute',
                'deaths_per_hour',
                'manual_interventions_per_hour',
                'non_productive_minutes_per_hour',
                'avg_town_prep_seconds',
                'cross_zone_first_pass_rate',
                'auto_recovery_success_rate',
            )
            for kpi in required_9_kpis:
                self.assertIn(kpi, metrics)
                self.assertIsNotNone(metrics[kpi], f'KPI {kpi} unexpectedly None')
            self.assertGreater(metrics['combat_xp_per_hour'], 0.0)
            self.assertGreater(metrics['wall_clock_xp_per_hour'], 0.0)
            self.assertGreater(metrics['kills_per_minute'], 0.0)
            self.assertGreater(metrics['deaths_per_hour'], 0.0)
            self.assertEqual(metrics['manual_interventions_per_hour'], 0.0)
            self.assertGreater(metrics['avg_town_prep_seconds'], 0.0)
            self.assertEqual(metrics['cross_zone_first_pass_rate'], 100.0)
            self.assertEqual(metrics['auto_recovery_success_rate'], 100.0)
            md = format_metrics_markdown(summary)
            self.assertIn('combat_xp_per_hour', md)
            self.assertIn('auto_recovery_success_rate', md)

    def test_optional_riding_gold_insufficient_is_non_blocking_through_lv20_and_lv40(self):
        guid = '0x000000000000E2E2'
        h = _build_campaign_harness(
            guid=guid,
            start_level=19,
            start_zone_hash=get_zone_spec('duskwood').zone_hash,
            start_copper=1000,
            copper_per_level=100,  # Intentionally far below 50,000c (Lv20) & 600,000c (Lv40)
        )
        ctx = RunContext(last_trained_level=18, last_mail_level=10)
        tracker = FlightUnlockTracker(['stormwind', 'darkshire'])

        res = run_campaign_loop(
            h['read_state'],
            cfg=CampaignConfig(target_level=45),
            ctx=ctx,
            entry_handlers=h['entry_handlers'],
            town_handlers=h['town_handlers'],
            transit_handlers=h['transit_handlers'],
            grind_fn=h['grind_fn'],
            unlocked_flights=tracker,
            player_guid=guid,
            max_steps=250,
            clock=h['clock'],
        )
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'target_level_reached:45')
        self.assertEqual(res['terminal_state'], TerminalState.TASK_COMPLETED.value)
        self.assertEqual(h['records']['riding_learned'], [])

        # Confirm both Lv20 apprentice_riding and Lv40 journeyman_riding were seen as non-blocking skips.
        skipped_skills = {
            obs['skill']
            for _lv, obs in h['records']['riding_observations']
            if obs.get('status') == 'skipped_insufficient_gold' and not obs.get('blocking')
        }
        self.assertEqual(skipped_skills, {'apprentice_riding', 'journeyman_riding'})
        # Direct sanity check on helper as well.
        self.assertEqual(
            evaluate_optional_riding_milestone(20, copper=49999)['status'],
            'skipped_insufficient_gold',
        )
        self.assertEqual(
            evaluate_optional_riding_milestone(40, copper=599999)['status'],
            'skipped_insufficient_gold',
        )

    def test_mid_campaign_7200s_handoff_and_disk_restart_preserves_zero_lost_progress(self):
        guid = '0x000000000000E2E3'
        with tempfile.TemporaryDirectory() as td:
            progress_path = Path(td) / 'char_progress_v1.json'
            clock = _FakeClock(start=1_700_000_000.0)
            h = _build_campaign_harness(
                guid=guid,
                start_level=1,
                start_zone_hash=HASH_ZONE_ELWYNN_FOREST,
                start_copper=30000,
                copper_per_level=22000,
                clock=clock,
            )
            store_w1 = CharacterProgressStore(path=progress_path)
            ctx_w1 = RunContext()
            setattr(ctx_w1, 'hearthstone_hub_key', 'stormwind')
            tracker_w1 = FlightUnlockTracker(['stormwind'])

            # Window 1: 7200s budget window (stops cleanly mid-campaign with SAFE_OWNED).
            res_w1 = run_campaign_loop(
                h['read_state'],
                cfg=CampaignConfig(target_level=60),
                ctx=ctx_w1,
                entry_handlers=h['entry_handlers'],
                town_handlers=h['town_handlers'],
                transit_handlers=h['transit_handlers'],
                grind_fn=h['grind_fn'],
                unlocked_flights=tracker_w1,
                progress_store=store_w1,
                player_guid=guid,
                budget_s=7200.0,
                max_steps=400,
                clock=clock,
            )
            self.assertTrue(res_w1['ok'], res_w1)
            self.assertEqual(res_w1['reason'], 'budget_exhausted')
            self.assertEqual(res_w1['terminal_state'], TerminalState.SAFE_OWNED.value)
            handoff_level = int(h['state']['level'])
            self.assertGreater(handoff_level, 15)
            self.assertLess(handoff_level, 60)

            disk_mid = CharacterProgressStore.load(progress_path).get(guid)
            self.assertIsNotNone(disk_mid)
            self.assertEqual(disk_mid['state']['level'], handoff_level)
            self.assertEqual(disk_mid['state']['zone_hash'], h['state']['zone_hash'])
            saved_trained = disk_mid['milestones']['last_trained_level']
            saved_mail = disk_mid['milestones']['last_mail_level']
            saved_flights = set(disk_mid['milestones']['unlocked_flights'])
            saved_riding = disk_mid['milestones']['riding_skill_level']
            self.assertGreaterEqual(saved_trained, 14)
            self.assertGreaterEqual(saved_mail, 10)
            self.assertIn('stormwind', saved_flights)
            self.assertEqual(disk_mid['milestones']['hearthstone_hub_key'], 'stormwind')

            # Window 2: Brand-new process (fresh RunContext & reloaded store from disk!).
            trained_before_w2 = list(h['records']['trained_levels'])
            mail_before_w2 = list(h['records']['mail_milestones'])
            unlocked_before_w2 = list(h['records']['flights_unlocked'])

            store_w2 = CharacterProgressStore.load(progress_path)
            ctx_w2 = RunContext()
            res_w2 = run_campaign_loop(
                h['read_state'],
                cfg=CampaignConfig(target_level=60),
                ctx=ctx_w2,
                entry_handlers=h['entry_handlers'],
                town_handlers=h['town_handlers'],
                transit_handlers=h['transit_handlers'],
                grind_fn=h['grind_fn'],
                progress_store=store_w2,
                player_guid=guid,
                budget_s=14400.0,
                max_steps=400,
                clock=clock,
            )
            self.assertTrue(res_w2['ok'], res_w2)
            self.assertEqual(res_w2['reason'], 'target_level_reached:60')
            self.assertEqual(res_w2['terminal_state'], TerminalState.TASK_COMPLETED.value)
            self.assertEqual(h['state']['level'], 60)

            # Verify zero lost progress / zero duplicate milestone execution across restart!
            new_trained = h['records']['trained_levels'][len(trained_before_w2):]
            new_mail = h['records']['mail_milestones'][len(mail_before_w2):]
            new_unlocks = h['records']['flights_unlocked'][len(unlocked_before_w2):]
            self.assertTrue(all(lv > saved_trained for lv in new_trained), (saved_trained, new_trained))
            self.assertTrue(all(lv > saved_mail for lv in new_mail), (saved_mail, new_mail))
            self.assertFalse(set(new_unlocks) & saved_flights, (saved_flights, new_unlocks))
            self.assertEqual(getattr(ctx_w2, 'hearthstone_hub_key', None), 'stormwind')
            self.assertGreaterEqual(int(getattr(ctx_w2, 'riding_skill_level', 0) or 0), saved_riding)

            # Final disk state reflects Lv60 TASK_COMPLETED.
            disk_final = CharacterProgressStore.load(progress_path).get(guid)
            self.assertEqual(disk_final['state']['level'], 60)
            self.assertEqual(disk_final['state']['last_terminal_state'], TerminalState.TASK_COMPLETED.value)


class TestStaticTransitContinuityGate(unittest.TestCase):
    def test_every_static_transit_edge_route_file_exists_and_overland_parses_non_empty(self):
        overland_edges = [e for e in STATIC_TRANSIT_EDGES if e.kind == 'overland']
        self.assertGreater(len(overland_edges), 20)

        for edge in STATIC_TRANSIT_EDGES:
            if edge.route_ref:
                path = _ROUTES_DIR / edge.route_ref
                self.assertTrue(
                    path.is_file(),
                    f'Missing route_ref file for {edge.kind} {edge.from_node}->{edge.to_node}: {path}',
                )

        for edge in overland_edges:
            with self.subTest(edge=f'{edge.from_node}->{edge.to_node}', route_ref=edge.route_ref):
                self.assertTrue(edge.route_ref, f'Overland edge missing route_ref: {edge}')
                pts = load_overland_waypoints_world(
                    edge.route_ref,
                    from_node=edge.from_node,
                    to_node=edge.to_node,
                )
                self.assertGreaterEqual(
                    len(pts),
                    2,
                    f'Overland route parsed < 2 world waypoints: {edge.from_node}->{edge.to_node} ({edge.route_ref})',
                )
                for pt in pts:
                    self.assertEqual(len(pt), 3)
                    self.assertTrue(all(math.isfinite(c) for c in pt), f'Non-finite coordinate in {edge.route_ref}: {pt}')

    def test_overland_world_coordinate_continuity_and_pending_bake_allowlist(self):
        overland_pairs = {(e.from_node, e.to_node) for e in STATIC_TRANSIT_EDGES if e.kind == 'overland'}
        # Every allowlisted pending edge must still exist in STATIC_TRANSIT_EDGES.
        for pair in PENDING_OVERLAND_BAKE_EDGES:
            self.assertIn(pair, overland_pairs, f'Stale allowlist entry not in STATIC_TRANSIT_EDGES: {pair}')

        for edge in STATIC_TRANSIT_EDGES:
            if edge.kind != 'overland':
                continue
            pair = (edge.from_node, edge.to_node)
            pts = load_overland_waypoints_world(
                edge.route_ref,
                from_node=edge.from_node,
                to_node=edge.to_node,
            )
            fa = _node_anchor_world_xy(edge.from_node)
            ta = _node_anchor_world_xy(edge.to_node)
            self.assertIsNotNone(fa, f'Missing anchor world_xy for node {edge.from_node}')
            self.assertIsNotNone(ta, f'Missing anchor world_xy for node {edge.to_node}')

            d_from = math.hypot(pts[0][0] - fa[0], pts[0][1] - fa[1])
            d_to = math.hypot(pts[-1][0] - ta[0], pts[-1][1] - ta[1])
            max_gap = max(d_from, d_to)

            if pair in PENDING_OVERLAND_BAKE_EDGES:
                # Guard against stale allowlist: once baked in Phase 4, this assertion prompts removal!
                self.assertGreater(
                    max_gap,
                    MAX_OVERLAND_ANCHOR_GAP_YD,
                    f'Pending edge {pair} ({edge.route_ref}) now appears continuous (gap={max_gap:.1f}yd) — remove from PENDING_OVERLAND_BAKE_EDGES!',
                )
            else:
                self.assertLessEqual(
                    max_gap,
                    MAX_OVERLAND_ANCHOR_GAP_YD,
                    f'Discontinuous overland edge {pair} ({edge.route_ref}): d_from={d_from:.1f}yd, d_to={d_to:.1f}yd > {MAX_OVERLAND_ANCHOR_GAP_YD}yd',
                )
                if pair in TIGHT_HUB_CORRIDOR_EDGES:
                    self.assertLessEqual(
                        max_gap,
                        TIGHT_OVERLAND_ANCHOR_GAP_YD,
                        f'Tight corridor {pair} ({edge.route_ref}) exceeded {TIGHT_OVERLAND_ANCHOR_GAP_YD}yd: d_from={d_from:.1f}yd, d_to={d_to:.1f}yd',
                    )

    def test_campaign_zone_progression_transit_plans_succeed_first_time_and_unlocked(self):
        # Every consecutive zone hop in Alliance Human Mage 1-60 campaign must plan cleanly!
        zone_hops = (
            ('elwynn-forest', 'westfall'),
            ('westfall', 'duskwood'),
            ('duskwood', 'stranglethorn'),
            ('stranglethorn', 'dustwallow'),
            ('dustwallow', 'tanaris'),
            ('tanaris', 'western-plaguelands'),
            ('western-plaguelands', 'winterspring'),
        )
        progressive_flights = FlightUnlockTracker(['stormwind'])
        zone_fm = {
            'westfall': 'sentinel_hill',
            'duskwood': 'darkshire',
            'stranglethorn': 'rebel_camp',
            'dustwallow': 'theramore',
            'tanaris': 'gadgetzan',
            'western-plaguelands': 'chillwind_camp',
            'winterspring': 'everlook',
        }
        for src_zone, dst_zone in zone_hops:
            with self.subTest(hop=f'{src_zone}->{dst_zone}'):
                p_zero = plan_transit(src_zone, dst_zone, unlocked_flights=())
                self.assertTrue(p_zero.ok, f'Zero-unlock transit failed {src_zone}->{dst_zone}: {p_zero}')
                self.assertGreater(len(p_zero.legs), 0)

                p_prog = plan_transit(src_zone, dst_zone, unlocked_flights=progressive_flights)
                self.assertTrue(p_prog.ok, f'Progressive transit failed {src_zone}->{dst_zone}: {p_prog}')
                self.assertGreater(len(p_prog.legs), 0)

                if dst_zone in zone_fm:
                    progressive_flights.mark_unlocked(zone_fm[dst_zone])


if __name__ == '__main__':
    unittest.main()
