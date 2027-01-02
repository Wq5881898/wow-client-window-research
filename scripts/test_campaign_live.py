"""Offline & mocked unit tests for Phase 3A live Unified 1-60 Campaign adapter (`campaign_live.py` + `cli.py`).

Zero live WoW window access, zero `ClientRuntime.live()` calls, 100% deterministic.
"""
from __future__ import annotations

from contextlib import contextmanager
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient import cli
from wowclient.campaign_live import (
    LiveCampaignConfig,
    _load_overland_waypoints_norm,
    build_live_grind_fn,
    build_live_town_handlers,
    build_live_transit_handlers,
    campaign_exit_code,
    classify_world_route_zones,
    load_overland_waypoints_world,
    run_live_campaign,
)
from wowclient.char_progress import CharacterProgressStore
from wowclient.constants import (
    HASH_ZONE_DUN_MOROGH,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_IRONFORGE,
    HASH_ZONE_LOCH_MODAN,
    HASH_ZONE_STORMWIND,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
)
from wowclient.receipts import ActionReceipt, SubcheckReceipt, TerminalState
from wowclient.travel.router import TransitLeg


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += float(dt)


class _FakeRuntime:
    """Single mocked `ClientRuntime` shared across entry, town, transit, grind, and safe finish."""

    def __init__(
        self,
        initial_state: dict,
        *,
        clock: _FakeClock | None = None,
    ) -> None:
        self.state = dict(initial_state)
        self.clock = clock or _FakeClock()
        self.report: dict = {}
        self.deaths: int = 0
        self.handed_off: bool = False
        self.command: str = 'run'
        self.running: bool = True
        self.expected_player_guid = initial_state.get('player_guid')
        self.keys_sent: list[tuple[int, bool]] = []
        self.sleeps: list[float] = []
        self.read_calls: int = 0

    @property
    def latest(self) -> dict:
        return dict(self.state)

    def read_state(self) -> dict:
        self.read_calls += 1
        return dict(self.state)

    def read(self, *, allow_ui_open: bool = False, **_kwargs) -> dict:
        self.read_calls += 1
        return dict(self.state)

    def send_key(self, vk: int, down: bool) -> None:
        self.keys_sent.append((int(vk), bool(down)))

    def sleep(self, dt: float) -> None:
        self.sleeps.append(float(dt))
        self.clock.advance(float(dt))


def _safe_finish_ok(rt, *, after='guard', guard_duration_s=120.0, guard_no_logout=False):
    return {
        'result': 'guard_completed' if after == 'guard' else 'drained_no_logout',
        'after': after,
        'guard_duration_s': guard_duration_s,
        'guard_no_logout': guard_no_logout,
        'final': dict(rt.state),
    }


class TestCampaignLiveDryRun(unittest.TestCase):
    def test_dry_run_offline_levels_1_to_58_never_opens_live_runtime(self):
        expected = [
            (1, 'elwynn_northshire_01_04', 'elwynn-forest', 'elwynn-northshire-1-4', 'verified_offline'),
            (10, 'westfall_10_15', 'westfall', 'westfall-10-15', 'verified'),
            (25, 'duskwood_24_26', 'duskwood', 'duskwood-28-30', 'verified'),
            (35, 'stv_34_35', 'stranglethorn', 'stv-nesingwary-34-36', 'verified'),
            (44, 'tanaris_43_46', 'tanaris', 'tanaris-43-46', 'verified'),
            (50, 'tanaris_50_51', 'tanaris', 'tanaris-47-49', 'verified'),
            (52, 'wpl_51_53', 'western-plaguelands', 'wpl-sorrowhill3', 'verified'),
            (58, 'winterspring_56_58', 'winterspring', 'winterspring-fs-1', 'verified'),
        ]
        with mock.patch('wowclient.campaign_live.ClientRuntime.live') as live_mock:
            for lv, exp_stage, exp_zone, exp_prof, exp_status in expected:
                with self.subTest(level=lv):
                    res = run_live_campaign(
                        LiveCampaignConfig(
                            dry_run=True,
                            offline_level=lv,
                            progress_file=None,
                        )
                    )
                    self.assertTrue(res['ok'])
                    self.assertTrue(res['dry_run'])
                    self.assertTrue(res['offline'])
                    self.assertEqual(res['reason'], 'dry_run_planned')
                    self.assertEqual(res['terminal_state'], TerminalState.SAFE_OWNED.value)
                    self.assertEqual(res['stage']['stage_id'], exp_stage)
                    self.assertEqual(res['stage']['zone_key'], exp_zone)
                    self.assertEqual(res['stage']['field_profile'], exp_prof)
                    self.assertEqual(res['stage']['status'], exp_status)
                    self.assertEqual(res['decision']['stage_id'], exp_stage)
                    if lv == 1:
                        self.assertEqual(res['decision']['action'], 'grind')
                        self.assertTrue(res['guards']['unverified_stage_gated'])
                    elif lv in (25, 35, 44, 52):
                        self.assertEqual(res['decision']['action'], 'grind')
                        self.assertEqual(res['decision']['field_profile'], exp_prof)
                        self.assertFalse(res['guards']['unverified_stage_gated'])
                    else:
                        # Milestone levels (Lv10, Lv58) with no prior training plan a town_service visit.
                        self.assertEqual(res['decision']['action'], 'town_service')
                        self.assertIsNotNone(res['town_plan'])
            live_mock.assert_not_called()

    def test_dry_run_offline_cross_zone_plans_transit_and_flags_canary_gate(self):
        with mock.patch('wowclient.campaign_live.ClientRuntime.live') as live_mock:
            res = run_live_campaign(
                LiveCampaignConfig(
                    dry_run=True,
                    offline_level=25,
                    offline_zone_hash=HASH_ZONE_WESTFALL,
                    allow_zone_transition=False,
                    progress_file=None,
                )
            )
            live_mock.assert_not_called()
        self.assertTrue(res['ok'])
        self.assertEqual(res['decision']['action'], 'travel_to_zone')
        self.assertIsNotNone(res['transit_plan'])
        self.assertTrue(res['transit_plan']['ok'])
        self.assertTrue(res['guards']['zone_transition_gated'])


class TestCampaignLiveCanaryAndGuards(unittest.TestCase):
    def test_single_zone_canary_blocks_cross_zone_travel_with_safe_owned(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000A1',
                'level': 25,
                'xp': 1200,
                'xp_max': 25000,
                'zone_hash': HASH_ZONE_WESTFALL,
                'pos_x': 0.50,
                'pos_y': 0.50,
                'health': 800,
                'max_health': 800,
                'bag_items': 10,
                'money': 5000,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        transit_called = []

        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / 'char_progress_v1.json'
            with mock.patch('wowclient.campaign_live.ClientRuntime.live') as live_mock:
                res = run_live_campaign(
                    LiveCampaignConfig(
                        target_level=60,
                        budget_s=6900.0,
                        handoff_margin_s=180.0,
                        allow_zone_transition=False,
                        progress_file=pfile,
                        after='guard',
                    ),
                    runtime=rt,
                    clock=clock,
                    transit_fn=lambda dec, ctx: transit_called.append(dec) or {'ok': True},
                    safe_finish_fn=_safe_finish_ok,
                )
                live_mock.assert_not_called()

            self.assertEqual(transit_called, [])
            self.assertTrue(res['ok'])
            self.assertEqual(res['reason'], 'zone_transition_gated')
            self.assertEqual(res['terminal_state'], TerminalState.SAFE_OWNED.value)
            self.assertEqual(res['consecutive_failures'], 0)
            self.assertEqual(campaign_exit_code(res), 0)

            reloaded = CharacterProgressStore.load(pfile)
            bucket = reloaded.get('0x00000000000000A1')
            self.assertIsNotNone(bucket)
            self.assertEqual(bucket['state']['last_terminal_state'], TerminalState.SAFE_OWNED.value)

    def test_single_zone_canary_also_gates_cross_zone_return_to_hub_for_training(self):
        clock = _FakeClock()
        # Lv20 in Duskwood needs Stormwind training + Lv20 mail -> cross-zone hub return gated.
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000A2',
                'level': 20,
                'xp': 100,
                'xp_max': 20000,
                'zone_hash': HASH_ZONE_DUSKWOOD,
                'pos_x': 0.55,
                'pos_y': 0.45,
                'health': 760,
                'max_health': 760,
                'bag_items': 20,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        rth_called = []
        res = run_live_campaign(
            LiveCampaignConfig(
                target_level=60,
                allow_zone_transition=False,
                progress_file=None,
                after='guard',
            ),
            runtime=rt,
            clock=clock,
            return_to_hub_fn=lambda dec, ctx: rth_called.append(dec) or {'ok': True},
            safe_finish_fn=_safe_finish_ok,
        )
        self.assertEqual(rth_called, [])
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'zone_transition_gated')
        self.assertEqual(res['terminal_state'], TerminalState.SAFE_OWNED.value)

    def test_allow_zone_transition_executes_transit_plan_and_resumes_grind(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000A3',
                'level': 25,
                'xp': 2000,
                'xp_max': 25000,
                'zone_hash': HASH_ZONE_WESTFALL,
                'pos_x': 0.50,
                'pos_y': 0.50,
                'health': 820,
                'max_health': 820,
                'bag_items': 12,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        executed_legs: list[str] = []

        def _fake_leg(leg: TransitLeg) -> dict:
            executed_legs.append(f'{leg.kind}:{leg.from_node}->{leg.to_node}')
            if leg.to_node == 'darkshire':
                rt.state['zone_hash'] = HASH_ZONE_DUSKWOOD
            return {'ok': True, 'result': 'arrived'}

        def _fake_field(runtime, profile, *, budget_s, stop_at_level=None, after='none', **_kw):
            self.assertIs(runtime, rt)
            self.assertEqual(after, 'none')
            self.assertEqual(profile['name'], 'duskwood-28-30')
            rt.state['level'] = 26
            rt.state['xp'] = 0
            return {
                'task_result': 'target_level_reached',
                'terminal_state': TerminalState.TASK_COMPLETED.value,
                'patrol': [{'gains': [{'xp_gain': 500}, {'xp_gain': 600}]}],
                'deaths': 0,
            }

        res = run_live_campaign(
            LiveCampaignConfig(
                target_level=26,
                allow_zone_transition=True,
                progress_file=None,
                after='none',
            ),
            runtime=rt,
            clock=clock,
            transit_handlers={
                'overland': _fake_leg,
                'flight': _fake_leg,
                'hearth': _fake_leg,
                'tram': _fake_leg,
                'boat': _fake_leg,
            },
            field_session_fn=_fake_field,
            load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_DUSKWOOD},
            safe_finish_fn=_safe_finish_ok,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['reason'], 'target_level_reached:26')
        self.assertEqual(res['terminal_state'], TerminalState.TASK_COMPLETED.value)
        self.assertTrue(len(executed_legs) >= 1)
        self.assertEqual(res['kills'], 2)
        self.assertEqual(res['xp_gained'], 1100)

    def test_full_mocked_live_loop_grind_town_visit_resume_grind_shares_one_runtime_and_persists(self):
        clock = _FakeClock()
        guid = '0x00000000000000B1'
        # Start Lv45 in Tanaris (odd level -> grinds first), bags fill up -> same-zone Gadgetzan
        # vendor sell/repair -> resume grind -> reach target Lv46!
        rt = _FakeRuntime(
            {
                'player_guid': guid,
                'char_name': 'Asf',
                'class_name': 'MAGE',
                'level': 45,
                'xp': 10000,
                'xp_max': 90000,
                'zone_hash': HASH_ZONE_TANARIS,
                'pos_x': 0.52,
                'pos_y': 0.35,
                'health': 1600,
                'max_health': 1600,
                'bag_items': 25,
                'money': 450000,
                'dead': False,
                'combat': False,
                'min_durability_pct': 95.0,
            },
            clock=clock,
        )

        grind_calls: list[dict] = []
        town_factory_runtimes: list[object] = []
        town_steps_executed: list[str] = []
        rth_calls: list[str] = []

        def _fake_field(runtime, profile, *, budget_s, stop_at_level=None, after='none', **_kw):
            self.assertIs(runtime, rt)
            self.assertEqual(after, 'none')
            idx = len(grind_calls) + 1
            grind_calls.append({'idx': idx, 'profile': profile['name'], 'budget_s': budget_s})
            clock.advance(120.0)
            if idx == 1:
                # Bag fills up -> triggers same-zone Gadgetzan town_service!
                rt.state['bag_items'] = 76
                rt.state['xp'] = 45000
                return {
                    'task_result': 'bag_full',
                    'terminal_state': TerminalState.SAFE_OWNED.value,
                    'kills': 18,
                    'xp_gained': 35000,
                    'deaths': 0,
                }
            # Second grind reaches target Lv46!
            rt.state['level'] = 46
            rt.state['xp'] = 1200
            return {
                'task_result': 'target_level_reached',
                'terminal_state': TerminalState.TASK_COMPLETED.value,
                'kills': 22,
                'xp_gained': 46200,
                'deaths': 0,
            }

        def _fake_town_factory(runtime, *, hub_key, **_kw):
            town_factory_runtimes.append(runtime)

            def _make_step(name: str):
                def _fn(step: dict):
                    town_steps_executed.append(f'{hub_key}:{name}')
                    if name == 'vendor_sell_repair':
                        rt.state['bag_items'] = 12
                        rt.state['money'] = 520000
                    return {
                        'ok': True,
                        'result': 'ok',
                        'receipt': ActionReceipt.build(
                            name,
                            [SubcheckReceipt(name=name, ok=True, required=True)],
                        ).to_dict(),
                    }
                return _fn

            return {
                'unlock_flight': _make_step('unlock_flight'),
                'vendor_sell_repair': _make_step('vendor_sell_repair'),
                'bind_hearthstone': _make_step('bind_hearthstone'),
                'train_mage': _make_step('train_mage'),
                'mailbox_loot_equip': _make_step('mailbox_loot_equip'),
                'sync_consumables': _make_step('sync_consumables'),
                'sync_mana_gem': _make_step('sync_mana_gem'),
                'optional_riding': _make_step('optional_riding'),
            }

        def _fake_rth(dec, ctx):
            rth_calls.append(str(dec.target_hub_key))
            rt.state['at_hub_key'] = dec.target_hub_key
            return {'ok': True, 'result': 'arrived_hub'}

        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / 'char_progress_v1.json'
            # Pre-seed gadgetzan flight unlock so HR-026 doesn't force unlock before first grind
            seed = CharacterProgressStore(path=pfile)
            seed.update(
                guid,
                milestones={'unlocked_flights': ['gadgetzan'], 'last_trained_level': 44, 'last_mail_level': 40},
                auto_save=True,
            )

            with mock.patch('wowclient.campaign_live.ClientRuntime.live') as live_mock:
                res = run_live_campaign(
                    LiveCampaignConfig(
                        target_level=46,
                        budget_s=6900.0,
                        handoff_margin_s=180.0,
                        allow_zone_transition=False,  # Same-zone Tanaris <-> Gadgetzan allowed!
                        progress_file=pfile,
                        after='none',
                    ),
                    runtime=rt,
                    clock=clock,
                    town_handlers_factory=_fake_town_factory,
                    field_session_fn=_fake_field,
                    load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_TANARIS},
                    return_to_hub_fn=_fake_rth,
                    safe_finish_fn=_safe_finish_ok,
                )
                live_mock.assert_not_called()

            self.assertTrue(res['ok'])
            self.assertEqual(res['reason'], 'target_level_reached:46')
            self.assertEqual(res['terminal_state'], TerminalState.TASK_COMPLETED.value)
            self.assertEqual(len(grind_calls), 2)
            self.assertEqual(grind_calls[0]['profile'], 'tanaris-43-46')
            self.assertEqual(grind_calls[1]['profile'], 'tanaris-43-46')
            self.assertEqual(rth_calls, ['gadgetzan'])
            self.assertIn('gadgetzan:vendor_sell_repair', town_steps_executed)
            self.assertTrue(all(r is rt for r in town_factory_runtimes))
            self.assertEqual(res['kills'], 40)
            self.assertEqual(res['xp_gained'], 81200)
            self.assertEqual(res['deaths'], 0)

            reloaded = CharacterProgressStore.load(pfile)
            bucket = reloaded.get(guid)
            self.assertIsNotNone(bucket)
            self.assertEqual(bucket['state']['level'], 46)
            self.assertEqual(bucket['state']['last_terminal_state'], TerminalState.TASK_COMPLETED.value)
            self.assertEqual(bucket['safety']['baseline_max_health'], 1600)

    def test_handoff_margin_stops_cleanly_before_deadline_and_caps_guard_window(self):
        clock = _FakeClock(start=5000.0)
        guid = '0x00000000000000C1'
        rt = _FakeRuntime(
            {
                'player_guid': guid,
                'level': 45,
                'xp': 1000,
                'xp_max': 90000,
                'zone_hash': HASH_ZONE_TANARIS,
                'pos_x': 0.52,
                'pos_y': 0.35,
                'health': 1600,
                'max_health': 1600,
                'bag_items': 20,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        observed_budgets: list[float] = []
        observed_guard: list[dict] = []

        def _fake_field(runtime, profile, *, budget_s, **_kw):
            observed_budgets.append(float(budget_s))
            # Advance clock into the handoff margin window: total budget 600s, margin 180s -> work 420s
            clock.advance(440.0)
            return {
                'task_result': 'time_budget_complete',
                'terminal_state': TerminalState.SAFE_OWNED.value,
                'kills': 12,
                'xp_gained': 14000,
                'deaths': 0,
            }

        def _spy_safe_finish(runtime, *, after='guard', guard_duration_s=120.0, guard_no_logout=False):
            observed_guard.append({'after': after, 'guard_duration_s': guard_duration_s})
            return _safe_finish_ok(runtime, after=after, guard_duration_s=guard_duration_s, guard_no_logout=guard_no_logout)

        with tempfile.TemporaryDirectory() as td:
            pfile = Path(td) / 'char_progress_v1.json'
            res = run_live_campaign(
                LiveCampaignConfig(
                    target_level=50,
                    budget_s=600.0,
                    handoff_margin_s=180.0,
                    slice_budget_s=1800.0,
                    progress_file=pfile,
                    after='guard',
                    guard_seconds=300.0,
                ),
                runtime=rt,
                clock=clock,
                field_session_fn=_fake_field,
                load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_TANARIS},
                safe_finish_fn=_spy_safe_finish,
            )

            # Step 1 received clamped budget (600 - 180 = 420s), and step 2 NEVER started!
            self.assertEqual(observed_budgets, [420.0])
            self.assertTrue(res['ok'])
            self.assertEqual(res['reason'], 'handoff_margin_reached')
            self.assertEqual(res['terminal_state'], TerminalState.SAFE_OWNED.value)
            self.assertEqual(res['steps'], 1)
            # Remaining total budget after 440s is 160s -> guard_duration_s capped at 155s (< 300s)!
            self.assertEqual(observed_guard[0]['after'], 'guard')
            self.assertLessEqual(observed_guard[0]['guard_duration_s'], 160.0)
            self.assertGreater(observed_guard[0]['guard_duration_s'], 0.0)

            reloaded = CharacterProgressStore.load(pfile)
            self.assertEqual(reloaded.get(guid)['state']['last_terminal_state'], TerminalState.SAFE_OWNED.value)

    def test_handoff_margin_transitions_to_handoff_confirmed_when_runtime_handed_off(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000C2',
                'level': 45,
                'zone_hash': HASH_ZONE_TANARIS,
                'health': 1600,
                'max_health': 1600,
                'dead': False,
                'combat': False,
                'casting': False,
            },
            clock=clock,
        )

        def _handoff_finish(runtime, *, after='guard', guard_duration_s=120.0, **_kw):
            runtime.handed_off = True
            return {'result': 'handoff_confirmed', 'after': after, 'final': dict(runtime.state)}

        # budget_s <= handoff_margin_s -> 0 steps started, immediate clean handoff!
        res = run_live_campaign(
            LiveCampaignConfig(
                target_level=50,
                budget_s=120.0,
                handoff_margin_s=180.0,
                progress_file=None,
                after='guard',
            ),
            runtime=rt,
            clock=clock,
            safe_finish_fn=_handoff_finish,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['steps'], 0)
        self.assertEqual(res['reason'], 'handoff_margin_reached')
        self.assertEqual(res['terminal_state'], TerminalState.HANDOFF_CONFIRMED.value)
        self.assertTrue(res['handed_off'])
        self.assertEqual(campaign_exit_code(res), 0)

    def test_circuit_breaker_trips_at_max_consecutive_failures_2(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000D1',
                'level': 45,
                'zone_hash': HASH_ZONE_TANARIS,
                'health': 1600,
                'max_health': 1600,
                'bag_items': 20,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        attempts = []
        safe_finish_called = []

        def _failing_field(runtime, profile, **_kw):
            attempts.append(profile['name'])
            return {
                'task_result': 'patrol_route_stalled',
                'terminal_state': TerminalState.BLOCKED.value,
                'kills': 0,
                'xp_gained': 0,
                'deaths': 0,
            }

        def _spy_finish(runtime, **kw):
            safe_finish_called.append(True)
            return _safe_finish_ok(runtime, **kw)

        res = run_live_campaign(
            LiveCampaignConfig(
                target_level=50,
                max_consecutive_failures=2,
                max_steps=10,
                progress_file=None,
                after='guard',
            ),
            runtime=rt,
            clock=clock,
            field_session_fn=_failing_field,
            load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_TANARIS},
            safe_finish_fn=_spy_finish,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(res['consecutive_failures'], 2)
        self.assertEqual(res['terminal_state'], TerminalState.BLOCKED.value)
        self.assertEqual(res['reason'], 'patrol_route_stalled')
        self.assertEqual(campaign_exit_code(res), 2)
        # HR-036: safe finish STILL runs on circuit-breaker exit.
        self.assertEqual(safe_finish_called, [True])

    def test_enable_riding_toggle_controls_optional_riding_handler(self):
        rt = _FakeRuntime({'zone_hash': HASH_ZONE_STORMWIND, 'level': 20, 'money': 60000})
        with_riding = build_live_town_handlers(rt, default_hub_key='stormwind', include_riding=True)
        without_riding = build_live_town_handlers(rt, default_hub_key='stormwind', include_riding=False)
        self.assertIn('optional_riding', with_riding)
        self.assertNotIn('optional_riding', without_riding)
        for core_key in ('unlock_flight', 'vendor_sell_repair', 'train_mage', 'mailbox_loot_equip'):
            self.assertIn(core_key, with_riding)
            self.assertIn(core_key, without_riding)

    def test_unverified_stage_gated_unless_allow_unverified_enabled(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000E1',
                'level': 2,
                'zone_hash': HASH_ZONE_ELWYNN_FOREST,
                'health': 120,
                'max_health': 120,
                'bag_items': 5,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        field_calls = []

        def _fake_field(runtime, profile, **_kw):
            field_calls.append(profile['name'])
            rt.state['level'] = 4
            return {'task_result': 'target_level_reached', 'terminal_state': TerminalState.TASK_COMPLETED.value}

        # Default allow_unverified=False blocks Lv2 verified_offline stage.
        res_blocked = run_live_campaign(
            LiveCampaignConfig(target_level=4, allow_unverified=False, progress_file=None, after='none'),
            runtime=rt,
            clock=clock,
            field_session_fn=_fake_field,
            load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_ELWYNN_FOREST},
            safe_finish_fn=_safe_finish_ok,
        )
        self.assertFalse(res_blocked['ok'])
        self.assertEqual(res_blocked['terminal_state'], TerminalState.BLOCKED.value)
        self.assertIn('unverified_stage_gated', res_blocked['reason'])
        self.assertEqual(field_calls, [])

        # Explicit allow_unverified=True permits grinding elwynn-northshire-1-4.
        res_ok = run_live_campaign(
            LiveCampaignConfig(target_level=4, allow_unverified=True, progress_file=None, after='none'),
            runtime=rt,
            clock=clock,
            field_session_fn=_fake_field,
            load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_ELWYNN_FOREST},
            safe_finish_fn=_safe_finish_ok,
        )
        self.assertTrue(res_ok['ok'])
        self.assertEqual(field_calls, ['elwynn-northshire-1-4'])

    def test_ledger_hook_receives_events_and_exceptions_never_crash_campaign(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000F1',
                'level': 45,
                'zone_hash': HASH_ZONE_TANARIS,
                'health': 1600,
                'max_health': 1600,
                'bag_items': 10,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )
        events: list[dict] = []

        def _hook(ev: dict) -> None:
            events.append(ev)
            if ev.get('event') == 'grind_complete':
                raise RuntimeError('transient_ledger_disk_error')

        def _fake_field(runtime, profile, **_kw):
            rt.state['level'] = 46
            return {'task_result': 'target_level_reached', 'terminal_state': TerminalState.TASK_COMPLETED.value, 'kills': 7, 'xp_gained': 9000}

        res = run_live_campaign(
            LiveCampaignConfig(target_level=46, progress_file=None, after='none'),
            runtime=rt,
            clock=clock,
            field_session_fn=_fake_field,
            load_profile_fn=lambda name: {'name': name, 'zone_hash': HASH_ZONE_TANARIS},
            safe_finish_fn=_safe_finish_ok,
            ledger_hook=_hook,
        )
        self.assertTrue(res['ok'])
        event_names = [e['event'] for e in events]
        self.assertEqual(event_names, ['campaign_start', 'grind_complete', 'campaign_finish'])
        self.assertIn('ledger_hook_errors', res)
        self.assertTrue(any('transient_ledger_disk_error' in err for err in res['ledger_hook_errors']))

    def test_hr004_transit_handlers_enforce_zero_chat_for_flight_and_hearth(self):
        rt = _FakeRuntime(
            {
                'zone_hash': HASH_ZONE_TANARIS,
                'pos_x': 0.50,
                'pos_y': 0.30,
                'dead': False,
                'combat': False,
            }
        )
        handlers = build_live_transit_handlers(rt)
        flight_leg = TransitLeg(kind='flight', from_node='gadgetzan', to_node='theramore', map_id=1)
        with mock.patch('wowclient.town.fly_to_taxi_node', return_value={'result': 'arrival_confirmed'}) as fly_mock:
            out = handlers['flight'](flight_leg)
        self.assertTrue(out['ok'])
        self.assertFalse(fly_mock.call_args.kwargs['allow_chat_probe'])

    def test_hr036_dead_or_combat_post_safety_forces_recovery_required(self):
        clock = _FakeClock()
        rt = _FakeRuntime(
            {
                'player_guid': '0x00000000000000F2',
                'level': 25,
                'zone_hash': HASH_ZONE_WESTFALL,
                'health': 800,
                'max_health': 800,
                'dead': False,
                'combat': False,
            },
            clock=clock,
        )

        def _combat_leftover_finish(runtime, **_kw):
            runtime.state['combat'] = True
            return {'result': 'combat_unresolved_timeout', 'final': dict(runtime.state)}

        res = run_live_campaign(
            LiveCampaignConfig(allow_zone_transition=False, progress_file=None, after='guard'),
            runtime=rt,
            clock=clock,
            safe_finish_fn=_combat_leftover_finish,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['terminal_state'], TerminalState.RECOVERY_REQUIRED.value)
        self.assertEqual(campaign_exit_code(res), 2)


class TestCampaignCliArgparseAndAutoCompat(unittest.TestCase):
    def test_cli_campaign_run_argparse_defaults_and_overrides(self):
        parser = cli.build_parser()
        args = parser.parse_args(['campaign-run'])
        self.assertIs(args.func, cli.cmd_campaign_run)
        self.assertFalse(args.enter_first)
        self.assertEqual(args.target_level, 60)
        self.assertEqual(args.budget, 6900.0)
        self.assertEqual(args.handoff_margin_s, 180.0)
        self.assertEqual(args.max_steps, 50)
        self.assertEqual(args.max_consecutive_failures, 2)
        self.assertFalse(args.allow_zone_transition)
        self.assertTrue(args.enable_riding)
        self.assertFalse(args.dry_run)
        self.assertIsNone(args.offline_level)
        self.assertIsNone(args.offline_zone_hash)
        self.assertIsNone(args.progress_file)
        self.assertFalse(args.allow_unverified)
        self.assertTrue(args.restore_foreground)

        custom = parser.parse_args([
            '--after', 'guard',
            '--guard-no-logout',
            'campaign-run',
            '--enter-first',
            '--target-level', '48',
            '--budget', '3600',
            '--handoff-margin-s', '240',
            '--max-steps', '12',
            '--max-consecutive-failures', '3',
            '--allow-zone-transition',
            '--no-riding',
            '--dry-run',
            '--offline-level', '44',
            '--offline-zone-hash', str(HASH_ZONE_TANARIS),
            '--progress-file', '/tmp/custom_progress.json',
            '--allow-unverified',
            '--no-restore-foreground',
        ])
        self.assertTrue(custom.enter_first)
        self.assertEqual(custom.target_level, 48)
        self.assertEqual(custom.budget, 3600.0)
        self.assertEqual(custom.handoff_margin_s, 240.0)
        self.assertEqual(custom.max_steps, 12)
        self.assertEqual(custom.max_consecutive_failures, 3)
        self.assertTrue(custom.allow_zone_transition)
        self.assertFalse(custom.enable_riding)
        self.assertTrue(custom.dry_run)
        self.assertEqual(custom.offline_level, 44)
        self.assertEqual(custom.offline_zone_hash, HASH_ZONE_TANARIS)
        self.assertEqual(custom.progress_file, '/tmp/custom_progress.json')
        self.assertTrue(custom.allow_unverified)
        self.assertFalse(custom.restore_foreground)
        self.assertTrue(custom.guard_no_logout)

    def test_cli_campaign_run_main_dry_run_offline_emits_valid_json(self):
        buf = io.StringIO()
        with mock.patch('sys.stdout', buf), mock.patch('wowclient.campaign_live.ClientRuntime.live') as live_mock:
            rc = cli.main(['campaign-run', '--dry-run', '--offline-level', '35'])
            live_mock.assert_not_called()
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['dry_run'])
        self.assertEqual(payload['stage']['stage_id'], 'stv_34_35')
        self.assertEqual(payload['decision']['field_profile'], 'stv-nesingwary-34-36')

    def test_cli_auto_deprecation_notice_and_backward_compatibility(self):
        parser = cli.build_parser()
        # Help string carries clear deprecation notice pointing to campaign-run.
        subparsers_action = next(
            a for a in parser._actions if isinstance(a, cli.argparse._SubParsersAction)
        )
        auto_choice_action = next(a for a in subparsers_action._choices_actions if a.dest == 'auto')
        self.assertIn('DEPRECATED', auto_choice_action.help)
        self.assertIn('campaign-run', auto_choice_action.help)

        # Existing flags parse identically (100% backward compatible).
        args = parser.parse_args(['auto', '--profile', 'westfall-south', '--target-level', '20', '--budget', '1800'])
        self.assertIs(args.func, cli.cmd_auto)
        self.assertEqual(args.profile, 'westfall-south')
        self.assertEqual(args.target_level, 20)
        self.assertEqual(args.budget, 1800.0)

        # Emitted report carries deprecation metadata without breaking existing fields/exit code.
        rt = _FakeRuntime({'zone_hash': HASH_ZONE_WESTFALL, 'level': 15, 'dead': False, 'combat': False})
        rt.io = mock.Mock()
        rt.telemetry = mock.Mock()
        emitted: list[dict] = []

        @contextmanager
        def _fake_live(*_a, **_kw):
            yield rt

        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_fake_live), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli.run_auto_leveling', return_value={'result': 'time_budget_complete', 'slices': []}), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'guard_completed'}), \
             mock.patch('wowclient.cli._emit', side_effect=lambda payload, _out: emitted.append(payload)):
            rc = cli.cmd_auto(args)
        self.assertEqual(rc, 0)
        self.assertTrue(emitted[-1]['deprecated'])
        self.assertIn('campaign-run', emitted[-1]['deprecation_notice'])
        self.assertEqual(emitted[-1]['result'], 'time_budget_complete')


class TestOverlandRouteLoaderAndMultiZoneExec(unittest.TestCase):
    def test_load_overland_supports_all_repo_schemas(self):
        # 1. route-plan/v2 (data.routes[].waypoints[].xyz): ironforge -> menethil
        if_pts = load_overland_waypoints_world('ironforge_tram_to_menethil_v1.json')
        self.assertGreater(len(if_pts), 100)
        self.assertAlmostEqual(if_pts[0][0], -4838.95, places=1)
        self.assertAlmostEqual(if_pts[-1][0], -3769.32, places=1)
        if_norm = _load_overland_waypoints_norm(
            'ironforge_tram_to_menethil_v1.json',
            zone_hash=HASH_ZONE_IRONFORGE,
        )
        self.assertEqual(len(if_norm), len(if_pts))

        # 2. multi-subroute route-plan/v2: stv_darkshire_rebel_nesingwary_v1.json
        ds_rc = load_overland_waypoints_world(
            'stv_darkshire_rebel_nesingwary_v1.json',
            from_node='darkshire',
            to_node='rebel_camp',
        )
        rc_nes = load_overland_waypoints_world(
            'stv_darkshire_rebel_nesingwary_v1.json',
            from_node='rebel_camp',
            to_node='nesingwary',
        )
        self.assertGreater(len(ds_rc), 50)
        self.assertGreater(len(rc_nes), 20)
        self.assertAlmostEqual(ds_rc[0][0], -10517.68, places=1)
        self.assertAlmostEqual(ds_rc[-1][0], -11322.4, places=1)
        self.assertAlmostEqual(rc_nes[0][0], -11322.4, places=1)
        self.assertAlmostEqual(rc_nes[-1][0], -11609.3, places=1)

        # 3. nested corridor schema: elwynn_goldshire_to_ironforge_v1.json
        gs_sw = load_overland_waypoints_world(
            'elwynn_goldshire_to_ironforge_v1.json',
            from_node='goldshire',
            to_node='stormwind',
        )
        self.assertGreater(len(gs_sw), 100)
        self.assertAlmostEqual(gs_sw[0][0], -9462.7, places=1)

        # 4. synthetic waypoints_annotated, patrol_route (list & dict), and top-level routes[].waypoints[].xyz
        with tempfile.TemporaryDirectory() as td:
            p_ann = Path(td) / 'annotated.json'
            p_ann.write_text(json.dumps({
                'zone_hash': HASH_ZONE_TANARIS,
                'waypoints_annotated': [
                    {'idx': 0, 'world_xyz': [-7230.0, -3740.0, 8.5]},
                    {'idx': 1, 'world_xyz': [-7310.0, -3765.0, 11.2]},
                ],
            }), encoding='utf-8')
            ann_pts = load_overland_waypoints_world(str(p_ann))
            self.assertEqual(len(ann_pts), 2)
            self.assertEqual(ann_pts[0], (-7230.0, -3740.0, 8.5))

            p_patrol = Path(td) / 'patrol.json'
            p_patrol.write_text(json.dumps({
                'patrol_route': {
                    'waypoints': [
                        {'xyz': [-9460.0, 90.0, 58.0]},
                        {'xyz': [-9500.0, 70.0, 57.0]},
                    ],
                },
            }), encoding='utf-8')
            pat_pts = load_overland_waypoints_world(str(p_patrol))
            self.assertEqual(len(pat_pts), 2)
            self.assertEqual(pat_pts[-1], (-9500.0, 70.0, 57.0))

            p_v2_top = Path(td) / 'v2_top.json'
            p_v2_top.write_text(json.dumps({
                'schema': 'route-plan/v2',
                'routes': [
                    {
                        'type': 'travel',
                        'waypoints': [
                            {'xyz': [-10517.0, -1268.0, 40.0]},
                            {'xyz': [-10600.0, -1180.0, 28.0]},
                        ],
                    },
                ],
            }), encoding='utf-8')
            v2_pts = load_overland_waypoints_world(str(p_v2_top))
            self.assertEqual(len(v2_pts), 2)
            self.assertEqual(v2_pts[0], (-10517.0, -1268.0, 40.0))

    def test_exec_overland_multi_zone_transitions_cleanly_across_zone_hashes(self):
        # Ironforge -> Menethil spans Ironforge -> Dun Morogh -> Loch Modan -> Wetlands.
        world_pts = load_overland_waypoints_world('ironforge_tram_to_menethil_v1.json')
        per_pt, unique_zones = classify_world_route_zones(
            world_pts,
            map_id=0,
            initial_zone_hash=HASH_ZONE_IRONFORGE,
        )
        self.assertGreaterEqual(len(unique_zones), 3)
        self.assertEqual(unique_zones[0], HASH_ZONE_IRONFORGE)
        self.assertIn(HASH_ZONE_WETLANDS, unique_zones)

        rt = _FakeRuntime({
            'zone_hash': HASH_ZONE_IRONFORGE,
            'pos_x': 0.50,
            'pos_y': 0.50,
            'world_xyz': list(world_pts[0]),
            'dead': False,
            'combat': False,
        })
        handlers = build_live_transit_handlers(rt)
        leg = TransitLeg(
            kind='overland',
            from_node='ironforge',
            to_node='menethil',
            map_id=0,
            route_ref='ironforge_tram_to_menethil_v1.json',
            forward_escape=True,
        )

        # Simulate mid-chunk zone transitions at each unique zone boundary.
        zone_seq = list(unique_zones)
        calls: list[dict] = []

        def _fake_walk(runtime, waypoints, **kwargs):
            # Ensure real walk_route_guarded kwargs only (no TypeError keys).
            self.assertNotIn('escape_heading_fn', kwargs)
            self.assertNotIn('escape_bounds_fn', kwargs)
            self.assertNotIn('transit_forward_escape', kwargs)
            cur_zh = runtime.state['zone_hash']
            calls.append({'zone_hash': cur_zh, 'wp_count': len(waypoints), 'has_stop_if': kwargs.get('stop_if') is not None})
            idx = zone_seq.index(cur_zh) if cur_zh in zone_seq else len(zone_seq) - 1
            if idx + 1 < len(zone_seq) and kwargs.get('stop_if') is not None:
                next_zh = zone_seq[idx + 1]
                # Find first world point in next_zh and simulate crossing border!
                first_next = next(pt for pt, z in zip(world_pts, per_pt) if z == next_zh)
                runtime.state['zone_hash'] = next_zh
                runtime.state['world_xyz'] = list(first_next)
                self.assertTrue(kwargs['stop_if'](runtime.state))
                return {'result': 'stop_condition', 'final': dict(runtime.state)}
            runtime.state['world_xyz'] = list(world_pts[-1])
            return {'result': 'arrived', 'final': dict(runtime.state)}

        with mock.patch('wowclient.campaign_live.walk_route_guarded', side_effect=_fake_walk):
            out = handlers['overland'](leg)

        self.assertTrue(out['ok'], out)
        self.assertTrue(out.get('multi_zone'))
        self.assertEqual(out['reason'], 'arrived')
        self.assertEqual([c['zone_hash'] for c in calls], zone_seq)

    def test_exec_overland_reverse_gadgetzan_to_dustwallow_uses_reversed_world_route(self):
        rev_pts = load_overland_waypoints_world(
            'theramore_to_gadgetzan_via_dustwallow_v1.json',
            from_node='gadgetzan',
            to_node='dustwallow',
            reverse_hint=True,
        )
        self.assertGreater(len(rev_pts), 100)
        # Reversed starts at Gadgetzan (~-7226) and ends near Dustwallow/Theramore (~-3644).
        self.assertAlmostEqual(rev_pts[0][0], -7226.48, places=1)
        self.assertAlmostEqual(rev_pts[-1][0], -3643.99, places=1)

        rt = _FakeRuntime({
            'zone_hash': HASH_ZONE_TANARIS,
            'pos_x': 0.51,
            'pos_y': 0.29,
            'world_xyz': list(rev_pts[0]),
            'dead': False,
            'combat': False,
        })
        handlers = build_live_transit_handlers(rt)
        leg = TransitLeg(
            kind='overland',
            from_node='gadgetzan',
            to_node='dustwallow',
            map_id=1,
            route_ref='theramore_to_gadgetzan_via_dustwallow_v1.json',
            forward_escape=True,
        )

        walk_calls = []

        def _fake_walk(runtime, waypoints, **kwargs):
            walk_calls.append((runtime.state['zone_hash'], len(waypoints)))
            # Jump straight to destination Dustwallow on final chunk.
            runtime.state['zone_hash'] = HASH_ZONE_DUSTWALLOW
            runtime.state['world_xyz'] = list(rev_pts[-1])
            if kwargs.get('stop_if') is not None and kwargs['stop_if'](runtime.state):
                return {'result': 'stop_condition', 'final': dict(runtime.state)}
            return {'result': 'arrived', 'final': dict(runtime.state)}

        with mock.patch('wowclient.campaign_live.walk_route_guarded', side_effect=_fake_walk):
            out = handlers['overland'](leg)

        self.assertTrue(out['ok'], out)
        self.assertTrue(out.get('multi_zone'))
        self.assertGreaterEqual(len(walk_calls), 2)
        self.assertEqual(walk_calls[0][0], HASH_ZONE_TANARIS)
        self.assertEqual(walk_calls[-1][0], HASH_ZONE_DUSTWALLOW)

    def test_exec_overland_menethil_to_chillwind_multi_zone_chunking_and_audit_metadata(self):
        import json
        from wowclient.campaign_live import _ROUTES_DIR, classify_world_route_zones
        from wowclient.constants import HASH_ZONE_WETLANDS, HASH_ZONE_WESTERN_PLAGUELANDS

        doc = json.loads((_ROUTES_DIR / 'menethil_to_chillwind_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(doc['map_id'], 0)
        self.assertEqual(doc['vmap_hit_count'], 0)
        self.assertEqual(doc['detour_bad_edge_count'], 0)
        self.assertLessEqual(doc['detour_fwd_max_slope_deg'], 44.0)
        self.assertLessEqual(doc['detour_rev_max_slope_deg'], 44.0)
        self.assertEqual(
            doc['zone_sequence'],
            ['Wetlands', 'Arathi Highlands', 'Hillsbrad Foothills', 'Alterac Mountains', 'Western Plaguelands'],
        )
        rl = doc.get('route_library') or {}
        self.assertEqual(rl.get('map'), 'eastern-mainland')
        self.assertIn('100.116.145.92:8817', str(rl.get('service_url', '')))
        self.assertTrue(rl.get('revision'))

        world_pts = load_overland_waypoints_world(
            'menethil_to_chillwind_v1.json',
            from_node='menethil',
            to_node='chillwind_camp',
        )
        rev_pts = load_overland_waypoints_world(
            'menethil_to_chillwind_v1.json',
            from_node='chillwind_camp',
            to_node='menethil',
        )
        self.assertGreater(len(world_pts), 300)
        self.assertEqual(world_pts[0], rev_pts[-1])
        self.assertEqual(world_pts[-1], rev_pts[0])

        per_pt, unique_zones = classify_world_route_zones(
            world_pts,
            map_id=0,
            initial_zone_hash=HASH_ZONE_WETLANDS,
        )
        self.assertNotIn(None, per_pt)
        self.assertEqual(unique_zones[0], HASH_ZONE_WETLANDS)
        self.assertIn(208, unique_zones)      # Arathi Highlands
        self.assertIn(13454, unique_zones)    # Hillsbrad Foothills
        self.assertIn(43775, unique_zones)    # Alterac Mountains

        # Simulate full live zone transitions including Alterac -> Western Plaguelands at Chillwind Camp.
        zone_seq = [HASH_ZONE_WETLANDS, 208, 13454, 43775, HASH_ZONE_WESTERN_PLAGUELANDS]
        rt = _FakeRuntime({
            'zone_hash': HASH_ZONE_WETLANDS,
            'pos_x': 0.095,
            'pos_y': 0.596,
            'world_xyz': list(world_pts[0]),
            'dead': False,
            'combat': False,
        })
        handlers = build_live_transit_handlers(rt)
        leg = TransitLeg(
            kind='overland',
            from_node='menethil',
            to_node='chillwind_camp',
            map_id=0,
            route_ref='menethil_to_chillwind_v1.json',
            forward_escape=True,
        )
        calls = []

        def _fake_walk(runtime, waypoints, **kwargs):
            cur_zh = runtime.state['zone_hash']
            calls.append(cur_zh)
            idx = zone_seq.index(cur_zh) if cur_zh in zone_seq else len(zone_seq) - 1
            if idx + 1 < len(zone_seq) and kwargs.get('stop_if') is not None:
                next_zh = zone_seq[idx + 1]
                if next_zh == HASH_ZONE_WESTERN_PLAGUELANDS:
                    first_next = world_pts[-5]
                else:
                    first_next = next(pt for pt, z in zip(world_pts, per_pt) if z == next_zh)
                runtime.state['zone_hash'] = next_zh
                runtime.state['world_xyz'] = list(first_next)
                self.assertTrue(kwargs['stop_if'](runtime.state))
                return {'result': 'stop_condition', 'final': dict(runtime.state)}
            runtime.state['world_xyz'] = list(world_pts[-1])
            return {'result': 'arrived', 'final': dict(runtime.state)}

        with mock.patch('wowclient.campaign_live.walk_route_guarded', side_effect=_fake_walk):
            out = handlers['overland'](leg)

        self.assertTrue(out['ok'], out)
        self.assertTrue(out.get('multi_zone'))
        self.assertEqual(out['reason'], 'arrived')
        self.assertEqual(calls, zone_seq)

    def test_exec_overland_auberdine_to_everlook_multi_zone_timbermaw_and_boat_transit(self):
        import json
        from wowclient.boat_transit import (
            STORMWIND_AUBERDINE_TAXI_PATH_ID,
            STORMWIND_AUBERDINE_TRANSPORT_ENTRY,
            VALID_BOAT_DIRECTIONS,
            build_boat_transit_plan,
            validate_boat_route_data,
        )
        from wowclient.campaign_live import (
            _ROUTES_DIR,
            classify_world_route_zones,
            load_overland_timbermaw_policy,
        )
        from wowclient.constants import (
            HASH_ZONE_ASHENVALE,
            HASH_ZONE_DARKSHORE,
            HASH_ZONE_FELWOOD,
            HASH_ZONE_STORMWIND,
            HASH_ZONE_WINTERSPRING,
        )

        # 1. Verify Stormwind Harbor <-> Auberdine boat route & boat_transit.py support
        self.assertIn('stormwind_to_auberdine', VALID_BOAT_DIRECTIONS)
        self.assertIn('auberdine_to_stormwind', VALID_BOAT_DIRECTIONS)
        plan_sa = build_boat_transit_plan('stormwind_to_auberdine')
        plan_as = build_boat_transit_plan('auberdine_to_stormwind')
        self.assertEqual(plan_sa.transport_entry, STORMWIND_AUBERDINE_TRANSPORT_ENTRY)
        self.assertEqual(plan_sa.origin_dock.zone_hash, HASH_ZONE_STORMWIND)
        self.assertEqual(plan_sa.dest_dock.zone_hash, HASH_ZONE_DARKSHORE)
        self.assertEqual(plan_as.origin_dock.zone_hash, HASH_ZONE_DARKSHORE)
        self.assertEqual(plan_as.dest_dock.zone_hash, HASH_ZONE_STORMWIND)
        val_sa = validate_boat_route_data(direction='stormwind_to_auberdine')
        self.assertTrue(val_sa['ok'], val_sa)
        self.assertEqual(val_sa['taxi_path_id'], STORMWIND_AUBERDINE_TAXI_PATH_ID)

        # 2. Verify Auberdine -> Everlook corridor metadata, Timbermaw Tunnel policy, & slicing
        doc = json.loads((_ROUTES_DIR / 'auberdine_to_everlook_v1.json').read_text(encoding='utf-8'))
        self.assertEqual(doc['map_id'], 1)
        self.assertEqual(doc['vmap_hit_count'], 0)
        self.assertEqual(doc['detour_bad_edge_count'], 0)
        self.assertLessEqual(doc['detour_fwd_max_slope_deg'], 44.0)
        self.assertLessEqual(doc['detour_rev_max_slope_deg'], 44.0)
        self.assertEqual(doc['zone_sequence'], ['Darkshore', 'Ashenvale', 'Felwood', 'Winterspring'])
        rl = doc.get('route_library') or {}
        self.assertEqual(rl.get('map'), 'kalimdor-mainland')
        self.assertEqual(rl.get('schema'), 'route-plan/v2')
        self.assertEqual(rl.get('route_type'), 'travel')
        self.assertFalse(rl.get('loop'))
        self.assertTrue(rl.get('revision'))

        pol = load_overland_timbermaw_policy('auberdine_to_everlook_v1.json')
        self.assertIsNotNone(pol)
        self.assertEqual(pol['sprint_mode'], 'ice_barrier_blink_nova')
        self.assertTrue(pol['winterspring_gy_fallback'])
        self.assertTrue(pol['forward_escape'])

        world_pts = load_overland_waypoints_world(
            'auberdine_to_everlook_v1.json',
            from_node='auberdine',
            to_node='everlook',
        )
        rev_pts = load_overland_waypoints_world(
            'auberdine_to_everlook_v1.json',
            from_node='everlook',
            to_node='auberdine',
        )
        leg_a = load_overland_waypoints_world(
            'auberdine_to_everlook_v1.json',
            from_node='auberdine',
            to_node='talonbranch_glade',
        )
        leg_b = load_overland_waypoints_world(
            'auberdine_to_everlook_v1.json',
            from_node='talonbranch_glade',
            to_node='everlook',
        )
        self.assertGreater(len(world_pts), 500)
        self.assertEqual(world_pts[0], rev_pts[-1])
        self.assertEqual(world_pts[-1], rev_pts[0])
        self.assertEqual(leg_a[0], world_pts[0])
        self.assertEqual(leg_a[-1], leg_b[0])
        self.assertEqual(leg_b[-1], world_pts[-1])

        per_pt, unique_zones = classify_world_route_zones(
            world_pts,
            map_id=1,
            initial_zone_hash=HASH_ZONE_DARKSHORE,
        )
        self.assertNotIn(None, per_pt)
        self.assertEqual(unique_zones[0], HASH_ZONE_DARKSHORE)
        self.assertIn(HASH_ZONE_ASHENVALE, unique_zones)
        self.assertIn(HASH_ZONE_FELWOOD, unique_zones)
        self.assertIn(HASH_ZONE_WINTERSPRING, unique_zones)

        # 3. Simulate full multi-zone chunked execution Darkshore -> Ashenvale -> Felwood -> Winterspring
        zone_seq = [HASH_ZONE_DARKSHORE, HASH_ZONE_ASHENVALE, HASH_ZONE_FELWOOD, HASH_ZONE_WINTERSPRING]
        rt = _FakeRuntime({
            'zone_hash': HASH_ZONE_DARKSHORE,
            'pos_x': 0.3634,
            'pos_y': 0.4558,
            'world_xyz': list(world_pts[0]),
            'dead': False,
            'combat': False,
        })
        handlers = build_live_transit_handlers(rt)
        leg = TransitLeg(
            kind='overland',
            from_node='auberdine',
            to_node='everlook',
            map_id=1,
            route_ref='auberdine_to_everlook_v1.json',
            forward_escape=True,
        )
        calls = []

        def _fake_walk(runtime, waypoints, **kwargs):
            cur_zh = runtime.state['zone_hash']
            calls.append(cur_zh)
            idx = zone_seq.index(cur_zh) if cur_zh in zone_seq else len(zone_seq) - 1
            if idx + 1 < len(zone_seq) and kwargs.get('stop_if') is not None:
                next_zh = zone_seq[idx + 1]
                first_next = next(pt for pt, z in zip(world_pts, per_pt) if z == next_zh)
                runtime.state['zone_hash'] = next_zh
                runtime.state['world_xyz'] = list(first_next)
                self.assertTrue(kwargs['stop_if'](runtime.state))
                return {'result': 'stop_condition', 'final': dict(runtime.state)}
            runtime.state['world_xyz'] = list(world_pts[-1])
            return {'result': 'arrived', 'final': dict(runtime.state)}

        with mock.patch('wowclient.campaign_live.walk_route_guarded', side_effect=_fake_walk):
            out = handlers['overland'](leg)

        self.assertTrue(out['ok'], out)
        self.assertTrue(out.get('multi_zone'))
        self.assertEqual(out['reason'], 'arrived')
        self.assertEqual(calls, zone_seq)
        self.assertEqual(out['timbermaw_tunnel_policy']['sprint_mode'], 'ice_barrier_blink_nova')
        self.assertTrue(out['timbermaw_tunnel_policy']['winterspring_gy_fallback'])


if __name__ == '__main__':
    unittest.main()
