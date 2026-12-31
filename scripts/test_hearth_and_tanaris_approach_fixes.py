"""Focused offline regression tests for Issue 1 (Hearthstone zero-chat / guarded fail-fast /
flight fallback / campaign_live report persistence) & Issue 2 (tanaris-43-46 approach from
(0.53545, 0.47471), safe_escape_anchor (0.54221, 0.475), and Gadgetzan South Gate).
"""
from __future__ import annotations

from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class _StepClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += float(dt)


class TestIssue1HearthstoneGuardedFailFast(unittest.TestCase):
    def test_non_transient_send_failure_fails_fast_records_reason_and_persists(self):
        from wowclient.recovery import cast_hearthstone_guarded

        clk = _StepClock(100.0)
        persist_calls = []

        class _RT:
            running = True
            latest = None
            report = {}

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                persist_calls.append(bool(force))

            def read(self, allow_ui_open=True):
                st = {
                    'combat': False,
                    'dead': False,
                    'health': 1500,
                    'max_health': 1500,
                    'zone_hash': 40151,
                    'casting': False,
                    'cast_started': 5837,
                }
                self.latest = st
                return st

        rt = _RT()
        send_calls = []

        def _send(_r):
            send_calls.append(clk())
            return {'ok': False, 'reason': 'hearthstone_not_found_in_bags'}

        res = cast_hearthstone_guarded(
            rt,
            arrived_fn=lambda s: s.get('zone_hash') == 2294,
            max_attempts=3,
            cast_wait_s=13.0,
            load_wait_s=25.0,
            send_hearth_fn=_send,
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'hearthstone_not_found_in_bags')
        self.assertEqual(res['attempts'], 1)
        self.assertEqual(len(send_calls), 1)
        # Zero 38s sleep!
        self.assertLess(clk() - 100.0, 1.0)
        self.assertEqual(len(res['send_attempts']), 1)
        self.assertEqual(res['send_attempts'][0]['reason'], 'hearthstone_not_found_in_bags')
        self.assertEqual(len(rt.report.get('hearth_attempts', [])), 1)
        self.assertIn(True, persist_calls)

    def test_transient_send_failure_retries_briefly_without_38s_sleep(self):
        from wowclient.recovery import cast_hearthstone_guarded

        clk = _StepClock(200.0)

        class _RT:
            running = True
            latest = None
            report = {}

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                pass

            def read(self, allow_ui_open=True):
                st = {
                    'combat': False,
                    'dead': False,
                    'health': 1500,
                    'max_health': 1500,
                    'zone_hash': 40151,
                    'casting': False,
                    'cast_started': 10,
                }
                self.latest = st
                return st

        rt = _RT()
        res = cast_hearthstone_guarded(
            rt,
            arrived_fn=lambda s: s.get('zone_hash') == 2294,
            max_attempts=3,
            cast_wait_s=13.0,
            load_wait_s=25.0,
            send_hearth_fn=lambda _r: {'ok': False, 'reason': 'hearth_scanner_strip_timeout'},
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'hearth_scanner_strip_timeout')
        self.assertEqual(res['attempts'], 3)
        self.assertEqual(len(res['send_attempts']), 3)
        # Only 2 x 0.5s inter-attempt pauses = 1.0s total (never 3 x 38s = 114s!)
        self.assertAlmostEqual(clk() - 200.0, 1.0, places=2)

    def test_cooldown_cast_never_starts_fails_fast_at_3_5s(self):
        from wowclient.recovery import cast_hearthstone_guarded

        clk = _StepClock(300.0)
        persist_calls = []

        class _RT:
            running = True
            latest = None
            report = {}

            def clock(self):
                return clk()

            def sleep(self, dt):
                clk.sleep(dt)

            def phase(self, _p):
                pass

            def persist(self, force=False):
                persist_calls.append(bool(force))

            def read(self, allow_ui_open=True):
                st = {
                    'combat': False,
                    'dead': False,
                    'health': 1500,
                    'max_health': 1500,
                    'zone_hash': 40151,
                    'casting': False,
                    'cast_started': 5837,
                }
                self.latest = st
                return st

        rt = _RT()
        res = cast_hearthstone_guarded(
            rt,
            arrived_fn=lambda s: s.get('zone_hash') == 2294,
            max_attempts=3,
            cast_wait_s=13.0,
            load_wait_s=25.0,
            poll_interval_s=0.25,
            send_hearth_fn=lambda _r: {'ok': True, 'reason': 'hearthstone_clicked', 'bag': 0, 'slot': 1},
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'hearth_on_cooldown_or_cast_not_started')
        self.assertEqual(res['attempts'], 1)
        elapsed = clk() - 300.0
        self.assertGreaterEqual(elapsed, 3.4)
        self.assertLess(elapsed, 5.0)
        # Persisted both click attempt and cast_start_check cooldown record
        reasons = [e['reason'] for e in rt.report.get('hearth_attempts', [])]
        self.assertEqual(reasons, ['hearthstone_clicked', 'hearth_on_cooldown_or_cast_not_started'])
        self.assertGreaterEqual(len(persist_calls), 2)


class TestIssue1CastHearthstoneZeroChatHardening(unittest.TestCase):
    def test_lua_town_probe_emits_hearthstone_6948_and_python_protects_it(self):
        from wowclient.town import DEFAULT_PROTECTED_ITEM_IDS

        lua_path = REPO_ROOT / 'probes' / 'WowProbeWotLK' / 'WowProbeTown.lua'
        text = lua_path.read_text(encoding='utf-8')
        m = re.search(r'local\s+ACTION_BAR_CONSUMABLE_IDS\s*=\s*\{(.*?)\}', text, re.S)
        self.assertIsNotNone(m)
        lua_ids = {int(tok) for tok in re.findall(r'\[(\d+)\]\s*=\s*true', m.group(1))}
        self.assertIn(6948, lua_ids)
        self.assertIn(6948, DEFAULT_PROTECTED_ITEM_IDS)

    def test_scanner_strip_timeout_caught_cleanly_and_uses_unoccluded_vk_b(self):
        from wowclient.campaign_live import cast_hearthstone_zero_chat
        from wowclient.constants import VK_B

        tap_calls = []

        class _FakeRt:
            latest = {'dead': False, 'combat': False}

            def tap_key(self, vk, duration=0.065, *, require_fresh=True):
                tap_calls.append((vk, require_fresh))

            def sleep(self, _s):
                pass

        class _TimeoutScanner:
            def __init__(self, _rt, **_kw):
                self._n = 0

            def setup(self):
                self._n += 1
                return {'ok': self._n >= 2, 'reason': 'ok' if self._n >= 2 else 'builtin_addon_strip_not_detected'}

            def read_merchant_status(self):
                return {'open_bags_mask': 1, 'bag_slots': [16, 0, 0, 0, 0]}

            def read_bag_bar_coords(self):
                return {0: (1400, 810)}

            def scan_bag(self, _bag_idx):
                raise RuntimeError('builtin_town_strip_timeout(err=strip_hidden)')

        with mock.patch('wowclient.town.ReadOnlyLuaMerchantScanner', _TimeoutScanner):
            res = cast_hearthstone_zero_chat(_FakeRt())

        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'hearth_scanner_strip_timeout')
        # Both opening tap and finally cleanup tap used require_fresh=False!
        self.assertEqual(tap_calls, [(VK_B, False), (VK_B, False)])

    def test_bag_already_open_recovery_second_vk_b_tap_succeeds(self):
        from wowclient.campaign_live import HEARTHSTONE_ITEM_ID, cast_hearthstone_zero_chat
        from wowclient.constants import VK_B

        tap_calls = []

        class _FakeRt:
            latest = {'dead': False, 'combat': False}

            def tap_key(self, vk, duration=0.065, *, require_fresh=True):
                tap_calls.append((vk, require_fresh))

            def sleep(self, _s):
                pass

        class _LagBagScanner:
            def __init__(self, _rt, **_kw):
                self._setup_calls = 0

            def setup(self):
                self._setup_calls += 1
                # Call 1: lag miss; tap #1 closes bag -> Call 2 fails; tap #2 re-opens bag -> Call 3 succeeds!
                return {'ok': self._setup_calls >= 3, 'reason': 'ok' if self._setup_calls >= 3 else 'strip_hidden'}

            def read_merchant_status(self):
                return {'open_bags_mask': 1, 'bag_slots': [16, 0, 0, 0, 0]}

            def read_bag_bar_coords(self):
                return {0: (1400, 810)}

            def scan_bag(self, _bag_idx):
                return {
                    'frame_idx': 1,
                    'items': [
                        {'slot': 1, 'item_id': HEARTHSTONE_ITEM_ID, 'item_idx': 16, 'raw_x': 1210, 'raw_y': 640},
                    ],
                }

        with mock.patch('wowclient.town.ReadOnlyLuaMerchantScanner', _LagBagScanner), \
             mock.patch('wowclient.town.click_named_button', return_value={'ok': True, 'reason': 'clicked'}):
            res = cast_hearthstone_zero_chat(_FakeRt())

        self.assertTrue(res['ok'], res)
        self.assertEqual(res['reason'], 'hearthstone_clicked')
        # Two VK_B taps toggled bag0 off then back on -> toggled_bag0 is False -> no 3rd tap in finally!
        self.assertEqual(tap_calls, [(VK_B, False), (VK_B, False)])


class TestIssue1CampaignLiveFlightFallbackAndPersistence(unittest.TestCase):
    def test_non_dead_hearth_failure_falls_back_to_flight_gadgetzan_to_theramore(self):
        from wowclient.campaign_live import LiveCampaignConfig, _execute_live_with_runtime
        from wowclient.char_progress import CharacterProgressStore
        from wowclient.owner import ClientRuntime
        from wowclient.telemetry import FrameGuard, TelemetryReader

        world = {
            'seq': 100,
            'zone_hash': 40151,  # Tanaris
            'bag_items': 79,     # Triggers town vendor + Lv46 train in Theramore
            'level': 46,
            'pos_x': 0.55,
            'pos_y': 0.52,
        }
        trace: list[str] = []

        def _dec(_img):
            world['seq'] += 1
            return {
                'sequence': world['seq'],
                'game_ms': 1000 + world['seq'] * 50,
                'player_guid': '0x000000000000000F',
                'level': world['level'],
                'zone_hash': world['zone_hash'],
                'bag_items': world['bag_items'],
                'health': 1563,
                'max_health': 1563,
                'power': 3800,
                'money': 10098070,
                'combat': False,
                'dead': False,
                'casting': False,
                'chat_open': False,
                'game_menu': False,
                'cast_started': 5837,
                'speed': 0.0,
                'pos_x': world['pos_x'],
                'pos_y': world['pos_y'],
                'facing': 0.0,
            }

        tel = TelemetryReader(
            capture=lambda: object(),
            display_check=lambda: {'ready': True},
            decode_fn=_dec,
            frame_guard=FrameGuard(),
            expected_player_guid='0x000000000000000F',
        )
        with tempfile.TemporaryDirectory() as td:
            prog_path = Path(td) / 'char_progress_v1.json'
            store = CharacterProgressStore(path=prog_path)
            store.update(
                '0x000000000000000F',
                milestones={
                    'last_trained_level': 44,
                    'last_mail_level': 40,
                    'hearthstone_hub_key': 'theramore',
                    'unlocked_flights': ['theramore', 'gadgetzan'],
                },
                auto_save=True,
            )
            rt = ClientRuntime(
                run_name='sim_hearth_fail_flight_fallback',
                run_dir=td,
                telemetry=tel,
                input_backend=mock.MagicMock(),
                port=None,
                restore_foreground=True,
                restore_foreground_fn=lambda: True,
                sleep=lambda _s: None,
            )

            def _failing_hearth(_r):
                trace.append('hearth_fail')
                return {'ok': False, 'reason': 'hearthstone_not_found_in_bags'}

            def _fake_fly(_r, dest, **kw):
                frm = kw.get('from_node')
                trace.append(f'fly:{frm}->{dest}')
                world['zone_hash'] = 2294 if dest == 'theramore' else 40151
                return {'result': 'arrival_confirmed'}

            def _fake_vendor(_r, **kw):
                trace.append(f"vendor:{kw.get('merchant_key')}")
                world['bag_items'] = 25
                return {'ok': True, 'result': 'sold_junk'}

            def _fake_train(_r, **kw):
                trace.append(f"train:{kw.get('trainer_key')}")
                return {'ok': True, 'result': 'trained'}

            def _fake_field(_r, prof, **_kw):
                trace.append(f"grind:{prof.get('name')}")
                world['level'] = 49
                return {'task_result': 'level_reached', 'patrol': {'kills_with_xp': 5, 'xp_total_gain': 1500}}

            def _fake_overland(_r, wps, **_kw):
                trace.append(f'overland:{len(wps)}')
                return {'result': 'completed'}

            cfg = LiveCampaignConfig(
                target_level=49,
                budget_s=6500,
                allow_zone_transition=True,
                progress_file=prog_path,
                player_guid='0x000000000000000F',
                after='none',
            )
            with mock.patch('wowclient.telemetry.assert_real_frame', side_effect=lambda x: x), \
                 mock.patch('wowclient.town_executors.exec_vendor_sell_repair', side_effect=_fake_vendor), \
                 mock.patch('wowclient.town_executors.exec_train_mage', side_effect=_fake_train), \
                 mock.patch('wowclient.town_executors.exec_sync_consumables', return_value={'ok': True, 'result': 'synced'}), \
                 mock.patch('wowclient.town_executors.exec_sync_mana_gem', return_value={'ok': True, 'result': 'ok'}), \
                 mock.patch('wowclient.town.fly_to_taxi_node', side_effect=_fake_fly), \
                 mock.patch('wowclient.campaign_live.walk_route_guarded', side_effect=_fake_overland):
                rep = _execute_live_with_runtime(
                    rt,
                    cfg,
                    progress_store=store,
                    send_hearth_fn=_failing_hearth,
                    field_session_fn=_fake_field,
                )

            self.assertTrue(rep['ok'], rep)
            # Hearth failed once -> immediately set cooldown_until -> next step planned Flight gadgetzan->theramore!
            non_overland = [ev for ev in trace if not ev.startswith('overland:')]
            self.assertEqual(
                non_overland,
                [
                    'hearth_fail',
                    'fly:gadgetzan->theramore',
                    'vendor:piter',
                    'train:horace',
                    'fly:theramore->gadgetzan',
                    'grind:tanaris-43-46',
                ],
            )
            self.assertIn('campaign_live', rt.report)
            self.assertEqual(rt.report['hearth_attempts'][0]['reason'], 'hearthstone_not_found_in_bags')
            report_file = Path(td) / 'report.json'
            self.assertTrue(report_file.is_file())
            self.assertIn('campaign_live', report_file.read_text(encoding='utf-8'))

    def test_campaign_live_report_persisted_on_stop_handoff_and_loop_exception(self):
        from wowclient.campaign_live import LiveCampaignConfig, _execute_live_with_runtime
        from wowclient.char_progress import CharacterProgressStore

        persist_calls = []
        snap = {
            'player_guid': '0x000000000000000F',
            'level': 46,
            'xp': 31455,
            'xp_max': 101000,
            'zone_hash': 40151,
            'combat': False,
            'dead': False,
            'casting': False,
            'bag_items': 78,
        }

        class _FakeRT:
            running = False
            handed_off = True
            latest = dict(snap)
            report = {}

            def clock(self):
                return 500.0

            def persist(self, force=False):
                persist_calls.append((bool(force), 'campaign_live' in self.report))

        rt = _FakeRT()
        cfg = LiveCampaignConfig(
            target_level=49,
            budget_s=1800,
            allow_zone_transition=True,
            player_guid='0x000000000000000F',
            after='guard',
        )
        store = CharacterProgressStore(path=None)

        with mock.patch('wowclient.campaign_live.run_campaign_loop', side_effect=RuntimeError('stop_interrupted')):
            rep = _execute_live_with_runtime(
                rt,
                cfg,
                progress_store=store,
                snapshot_fn=lambda: dict(snap),
                safe_finish_fn=lambda _rt, **_kw: {'result': 'handoff_confirmed', 'final': dict(snap)},
            )

        self.assertEqual(rep['terminal_state'], 'HANDOFF_CONFIRMED')
        self.assertTrue(rep['handed_off'])
        self.assertIn('RuntimeError', rep.get('loop_error', ''))
        self.assertIs(rt.report.get('campaign_live'), rep)
        self.assertIn((True, True), persist_calls)


class TestIssue2Tanaris4346ApproachRecovery(unittest.TestCase):
    def test_tanaris_43_46_approach_from_v9_start_safe_escape_anchor_and_gadgetzan_south(self):
        from wowclient.field_session import (
            _find_exclusion_box_step_out_point,
            _segment_hits_exclusion_boxes,
            load_field_profile,
            plan_entry_path_transit,
            run_field_session,
            zone_xy_ratio,
        )
        from wowclient.nav3d import (
            DEFAULT_MMAPS_DIR,
            Detour3DNavigator,
            path_exclusion_hits,
            world_to_zone_norm,
            zone_norm_to_world,
        )

        prof = load_field_profile('tanaris-43-46')
        zone = prof['zone_hash']
        ratio = zone_xy_ratio(zone)
        self.assertTrue(prof.get('entry_path_passive_transit'))

        if not DEFAULT_MMAPS_DIR.is_dir():
            self.skipTest('host .mmap directory not present')

        nav = Detour3DNavigator(mmaps_dir=DEFAULT_MMAPS_DIR, exclusions=prof['exclusions'])

        # 1) Exact v9 failure coordinate (0.53545, 0.47471) inside Broken Pillar buffered octagon
        start_v9 = (0.53545, 0.47471)
        so_v9 = _find_exclusion_box_step_out_point(
            start_v9,
            prof['boxes'],
            zone=zone,
            ratio=ratio,
            exclusions=prof['exclusions'],
            map_id=1,
            hazards=[],
            nav=nav,
            max_slope_deg=float(prof.get('max_slope_deg', 28.0)),
            nearest_goal_norm=prof['points'][0],
            max_penetration_yd=60.0,
            max_step_yd=66.0,
        )
        self.assertIsNotNone(so_v9, 'step-out from v9 start (0.53545, 0.47471) must succeed')
        cand_v9 = so_v9['cand_norm']
        self.assertFalse(_segment_hits_exclusion_boxes(cand_v9, cand_v9, prof['boxes']))
        self.assertEqual(path_exclusion_hits([zone_norm_to_world(*cand_v9, zone)] * 2, 1, prof['exclusions']), [])
        rejoin_v9 = nav.plan_path_norm(cand_v9, prof['points'][0], zone, max_slope_deg=28.0, epsilon_yd=2.0)
        self.assertTrue(rejoin_v9['ok'], rejoin_v9)
        self.assertEqual(rejoin_v9['exclusion_hits'], 0)

        # 2) safe_escape_anchor (0.54221, 0.475)
        anchor_norm = (0.54221, 0.475)
        so_anc = _find_exclusion_box_step_out_point(
            anchor_norm,
            prof['boxes'],
            zone=zone,
            ratio=ratio,
            exclusions=prof['exclusions'],
            map_id=1,
            hazards=[],
            nav=nav,
            max_slope_deg=float(prof.get('max_slope_deg', 28.0)),
            nearest_goal_norm=prof['points'][0],
            max_penetration_yd=60.0,
            max_step_yd=66.0,
        )
        self.assertIsNotNone(so_anc, 'step-out from safe_escape_anchor (0.54221, 0.475) must succeed')
        cand_anc = so_anc['cand_norm']
        self.assertFalse(_segment_hits_exclusion_boxes(cand_anc, cand_anc, prof['boxes']))
        self.assertEqual(path_exclusion_hits([zone_norm_to_world(*cand_anc, zone)] * 2, 1, prof['exclusions']), [])
        rejoin_anc = nav.plan_path_norm(cand_anc, prof['points'][2], zone, max_slope_deg=28.0, epsilon_yd=2.0)
        self.assertTrue(rejoin_anc['ok'], rejoin_anc)
        self.assertEqual(rejoin_anc['exclusion_hits'], 0)

        # 3) Gadgetzan South Gate (-7310.0, -3765.0) via entry_paths
        ep_gs = plan_entry_path_transit(
            (-7310.0, -3765.0),
            prof['entry_paths'],
            prof['world'],
            zone=zone,
            nav3d=nav,
        )
        self.assertGreaterEqual(len(ep_gs), 10)
        ep_gs_world = [zone_norm_to_world(*pt, zone) for pt in ep_gs]
        self.assertEqual(path_exclusion_hits(ep_gs_world, 1, prof['exclusions']), [])

        # 4) End-to-end run_field_session from (0.53545, 0.47471) with real Detour3DNavigator
        cur_pos = [start_v9]
        clk = _StepClock(100.0)

        def _make_state(*_a, **_kw):
            return {
                'zone_hash': zone,
                'map_id': 0,
                'pos_x': cur_pos[0][0],
                'pos_y': cur_pos[0][1],
                'dead': False,
                'combat': False,
                'health': 1563,
                'max_health': 1563,
                'power': 3579,
                'max_power': 3579,
                'level': 46,
                'known_spells': [116, 120, 122, 133, 168, 759, 1459, 1953, 2136, 2139, 6117, 6143, 11426, 11958, 12051, 12472],
                'spell_bits': 65535,
                'enemy_nameplates_on': True,
                'nameplate_cvar_telemetry': True,
                'has_unspent_talents': False,
            }

        rt = mock.Mock(clock=clk, running=True, running_for_combat=True, report={}, latest=_make_state())
        rt.sleep.side_effect = clk.sleep
        rt.wait_ready.side_effect = _make_state
        rt.read.side_effect = _make_state

        def _fake_patrol(_rt, cfg, **_kw):
            if cfg.max_laps == 1 and len(cfg.waypoints) == 1:
                cur_pos[0] = cfg.waypoints[0]
            return {'result': 'max_laps_complete', 'final': _make_state()}

        with mock.patch('wowclient.field_session.run_patrol', side_effect=_fake_patrol), \
             mock.patch('wowclient.field_session.check_addon_lua_sync', return_value={'ok': True, 'status': 'ok', 'warnings': []}), \
             mock.patch('wowclient.field_session.ensure_safe_finish', return_value={'result': 'character_selection_confirmed'}):
            rep = run_field_session(rt, prof, budget_s=120, max_laps=1, navigator=nav)

        self.assertEqual(rep['task_result'], 'max_laps_complete', rep)
        self.assertGreaterEqual(len(rep.get('box_step_out_events') or ()), 1, rep)
        self.assertEqual(rep['box_step_out_events'][0]['leg_result'], 'max_laps_complete')


if __name__ == '__main__':
    unittest.main()
