"""Unit tests for Phase 1B: canonical receipts, six-state terminal protocol,
real POST /handoff (HR-036), CLI restore_foreground & --guard-no-logout, and field_session terminal_state.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.cli import _run_safe_finish, build_parser, cmd_field_session
from wowclient.constants import PLAYER_GUID_PROBEHUMAN, ZERO_GUID
from wowclient.field_session import load_field_profile, run_field_session
from wowclient.owner import ClientRuntime, ControlServer
from wowclient.receipts import (
    ActionReceipt,
    SubcheckReceipt,
    TERMINAL_STATES,
    TerminalState,
    classify_field_terminal_state,
    compute_receipt_status,
)
from wowclient.telemetry import TelemetryReader


class _FakeInputBackend:
    def __init__(self):
        self.events = []

    def send_key(self, vk, down):
        self.events.append(('key', vk, down))

    def move_mouse_rel(self, dx, dy):
        self.events.append(('move', dx, dy))

    def mouse_button(self, button, down):
        self.events.append(('mouse', button, down))

    def modifier_held(self):
        return False

    def type_text(self, text, *, delay=0.002, hwnd=None):
        self.events.append(('text', text))


def _make_state(**overrides):
    base = dict(
        sequence=1,
        game_ms=10_000,
        player_guid=PLAYER_GUID_PROBEHUMAN,
        level=25,
        xp=1000,
        xp_max=10_000,
        health=1000,
        max_health=1000,
        power=1500,
        max_power=1500,
        pos_x=0.50,
        pos_y=0.50,
        facing=0.0,
        speed=0.0,
        combat=False,
        casting=False,
        dead=False,
        chat_open=False,
        game_menu=False,
        loot_shown=False,
        target_exists=False,
        target_guid=ZERO_GUID,
        target_attackable=False,
        target_dead=False,
        target_health=0,
        target_max_health=0,
        target_level=25,
        target_class=0,
        target_classification=0,
        target_name_hash=0,
        target_attacking_player=False,
        attacker_guid=ZERO_GUID,
        attacker_serial=0,
        attacker_at=0,
        event_serial=0,
        events=[],
        last_error_reason=0,
        spell_range=1,
        known_spells=[116, 120, 122, 133, 168],
        bag_items=10,
        bag_free=30,
        map_id=0,
        zone_hash=12345,
        subzone_hash=0,
        enemy_nameplates_on=True,
        frost_armor=True,
        arcane_intellect=True,
    )
    base.update(overrides)
    return base


def _http_post_json(url):
    req = Request(url, method='POST')
    try:
        with urlopen(req, timeout=3.0) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode('utf-8'))


def _http_get_json(url):
    with urlopen(url, timeout=3.0) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8'))


class TestCanonicalReceiptsAndTerminalStates(unittest.TestCase):
    def test_terminal_state_enum_has_exact_six_states(self):
        expected = {
            'TASK_COMPLETED',
            'SAFE_OWNED',
            'HANDOFF_CONFIRMED',
            'LOGOUT_CONFIRMED',
            'RECOVERY_REQUIRED',
            'BLOCKED',
        }
        self.assertEqual(TERMINAL_STATES, expected)
        self.assertEqual({s.value for s in TerminalState}, expected)
        for state in TerminalState:
            self.assertEqual(str(state), state.value)
            self.assertEqual(json.loads(json.dumps({'state': state}))['state'], state.value)

    def test_action_receipt_three_state_status_logic(self):
        # 1) All subchecks ok -> 'ok'
        r_ok = ActionReceipt.build(
            'sell_junk',
            [
                SubcheckReceipt('merchant_open', True, required=True),
                SubcheckReceipt('repair', True, required=False),
            ],
            terminal_state=TerminalState.TASK_COMPLETED,
        )
        self.assertEqual(r_ok.status, 'ok')
        self.assertTrue(r_ok.ok)
        d_ok = r_ok.to_dict()
        self.assertEqual(d_ok['status'], 'ok')
        self.assertTrue(d_ok['ok'])
        self.assertEqual(d_ok['terminal_state'], 'TASK_COMPLETED')
        self.assertEqual(len(d_ok['subchecks']), 2)
        json.dumps(d_ok)

        # 2) All required=True ok, one required=False ok=False -> 'degraded'
        r_deg = ActionReceipt.build(
            'sell_junk',
            [
                dict(name='merchant_open', ok=True, required=True),
                dict(name='repair_all', ok=False, required=False, reason='insufficient_money'),
            ],
            terminal_state='SAFE_OWNED',
            reason='repair_skipped',
        )
        self.assertEqual(r_deg.status, 'degraded')
        self.assertTrue(r_deg.ok)
        d_deg = r_deg.to_dict()
        self.assertEqual(d_deg['status'], 'degraded')
        self.assertEqual(d_deg['terminal_state'], 'SAFE_OWNED')
        self.assertEqual(d_deg['subchecks'][1]['reason'], 'insufficient_money')

        # 3) Any required=True ok=False -> 'failed' (even if optional also failed)
        r_fail = ActionReceipt(
            action='town_train',
            subchecks=(
                SubcheckReceipt('trainer_open', False, required=True, reason='npc_not_found'),
                SubcheckReceipt('close_frame', False, required=False),
            ),
            terminal_state=TerminalState.BLOCKED,
        )
        self.assertEqual(r_fail.status, 'failed')
        self.assertFalse(r_fail.ok)
        self.assertEqual(compute_receipt_status(r_fail.subchecks), 'failed')
        self.assertEqual(r_fail.to_dict()['status'], 'failed')

    def test_classify_field_terminal_state_covers_all_six_states(self):
        # LOGOUT_CONFIRMED
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safety=dict(result='character_selection_confirmed', final=dict(dead=False, combat=False)),
                ),
                after='logout',
            ),
            TerminalState.LOGOUT_CONFIRMED,
        )
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safe_finish=dict(result='already_on_character_selection'),
                ),
            ),
            TerminalState.LOGOUT_CONFIRMED,
        )

        # HANDOFF_CONFIRMED
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='stopped_by_command',
                    safety=dict(result='skipped_stopped_or_handed_off', final=dict(dead=False, combat=False, casting=False)),
                ),
                handed_off=True,
            ),
            TerminalState.HANDOFF_CONFIRMED,
        )
        # HR-036: handed_off=True MUST NOT return HANDOFF_CONFIRMED if dead/combat/casting!
        for unsafe_flag in (dict(dead=True), dict(combat=True), dict(casting=True)):
            st = dict(dead=False, combat=False, casting=False)
            st.update(unsafe_flag)
            self.assertEqual(
                classify_field_terminal_state(
                    dict(task_result='stopped_by_command', safety=dict(result='skipped_stopped_or_handed_off', final=st)),
                    handed_off=True,
                ),
                TerminalState.RECOVERY_REQUIRED,
            )

        # SAFE_OWNED (guard_completed AND safe OOC when logout click failed!)
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safety=dict(result='guard_completed', final=dict(dead=False, combat=False, speed=0.0)),
                ),
                after='guard',
            ),
            TerminalState.SAFE_OWNED,
        )
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safety=dict(result='menu_button_inactive', after='logout', final=dict(dead=False, combat=False, speed=0.0)),
                ),
                after='logout',
            ),
            TerminalState.SAFE_OWNED,
        )

        # TASK_COMPLETED (after='none' with drained_no_logout and completed task)
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safety=dict(result='drained_no_logout', after='none', final=dict(dead=False, combat=False, speed=0.0)),
                ),
                after='none',
            ),
            TerminalState.TASK_COMPLETED,
        )

        # RECOVERY_REQUIRED (dead / combat timeout / durability tripped / death without safe state)
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safety=dict(result='player_dead', final=dict(dead=True, combat=False)),
                ),
                after='logout',
            ),
            TerminalState.RECOVERY_REQUIRED,
        )
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='time_budget_complete',
                    safety=dict(result='combat_unresolved_timeout', final=dict(dead=False, combat=True)),
                ),
            ),
            TerminalState.RECOVERY_REQUIRED,
        )
        self.assertEqual(
            classify_field_terminal_state(
                dict(
                    task_result='death_loop_repair_required',
                    deaths=2,
                    safety=dict(result='guard_completed', final=dict(dead=False, combat=False)),
                ),
            ),
            TerminalState.RECOVERY_REQUIRED,
        )

        # BLOCKED (preflight/parity/telemetry/error)
        self.assertEqual(
            classify_field_terminal_state(
                dict(task_result='invalid_profile', error='unknown profile', safety=None),
            ),
            TerminalState.BLOCKED,
        )
        self.assertEqual(
            classify_field_terminal_state(
                dict(task_result='parity_gate_failed', safety=dict(result='telemetry_unavailable')),
            ),
            TerminalState.BLOCKED,
        )
        self.assertEqual(
            classify_field_terminal_state(
                dict(task_result='time_budget_complete', safety=dict(result='safe_finish_error', error='boom')),
            ),
            TerminalState.BLOCKED,
        )
        # Nested owner report shape works too
        self.assertEqual(
            classify_field_terminal_state(
                dict(field_session=dict(task_result='target_level_reached', safety=dict(result='character_selection_confirmed'))),
            ),
            TerminalState.LOGOUT_CONFIRMED,
        )


class TestControlServerHandoffHR036(unittest.TestCase):
    def _make_runtime(self, tmpdir, *, port=0):
        now = [1000.0]
        fake_img = Image.new('RGB', (16, 16), (0, 0, 0))
        tel = TelemetryReader(
            capture=lambda: fake_img,
            display_check=lambda: dict(ready=True),
            decode_fn=lambda _img: _make_state(),
            clock=lambda: now[0],
        )
        inp = _FakeInputBackend()
        rt = ClientRuntime(
            run_name='test_handoff',
            run_dir=Path(tmpdir) / 'run',
            telemetry=tel,
            input_backend=inp,
            port=port,
            clock=lambda: now[0],
            sleep=lambda _s: None,
        )
        return rt, inp, now

    def test_handoff_rejected_409_during_combat_casting_dead_or_missing_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, _inp, _now = self._make_runtime(tmp, port=0)
            try:
                port = rt.server.server.server_address[1]
                base = f'http://127.0.0.1:{port}'

                # 0) No telemetry sample yet -> 409
                code, body = _http_post_json(f'{base}/handoff')
                self.assertEqual(code, 409)
                self.assertFalse(body['ok'])
                self.assertEqual(body['reason'], 'unsafe_to_handoff')
                self.assertFalse(rt.handed_off)
                self.assertEqual(rt.command, 'run')

                # 1) combat=True, 2) casting=True, 3) dead=True -> all 409 HR-036!
                cases = [
                    dict(combat=True, casting=False, dead=False),
                    dict(combat=False, casting=True, dead=False),
                    dict(combat=False, casting=False, dead=True),
                ]
                for flags in cases:
                    rt.telemetry.latest = _make_state(**flags)
                    code, body = _http_post_json(f'{base}/handoff')
                    self.assertEqual(code, 409, f'Expected 409 for {flags}')
                    self.assertFalse(body['ok'])
                    self.assertEqual(body['reason'], 'unsafe_to_handoff')
                    self.assertEqual(body['combat'], flags['combat'])
                    self.assertEqual(body['casting'], flags['casting'])
                    self.assertEqual(body['dead'], flags['dead'])
                    self.assertFalse(rt.handed_off)
                    self.assertEqual(rt.command, 'run')

                    st_code, st = _http_get_json(f'{base}/status')
                    self.assertEqual(st_code, 200)
                    self.assertFalse(st['handed_off'])
                    self.assertFalse(st['safe_to_handoff'])
            finally:
                rt.close()

    def test_handoff_200_confirmed_when_ooc_alive_and_status_reflects_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt, inp, now = self._make_runtime(tmp, port=0)
            try:
                port = rt.server.server.server_address[1]
                base = f'http://127.0.0.1:{port}'
                rt.telemetry.latest = _make_state(combat=False, casting=False, dead=False)

                # Before handoff: safe_to_handoff=True, handed_off=False
                st_code, st_before = _http_get_json(f'{base}/status')
                self.assertEqual(st_code, 200)
                self.assertFalse(st_before['handed_off'])
                self.assertTrue(st_before['safe_to_handoff'])

                # POST /handoff -> 200 HANDOFF_CONFIRMED
                code, body = _http_post_json(f'{base}/handoff')
                self.assertEqual(code, 200)
                self.assertTrue(body['ok'])
                self.assertEqual(body['terminal_state'], TerminalState.HANDOFF_CONFIRMED.value)
                self.assertTrue(body['safe_to_handoff'])
                self.assertTrue(rt.handed_off)
                self.assertEqual(rt.command, 'stop')
                self.assertFalse(rt.can_send_input())
                # Movement/modifier keys released on handoff
                self.assertTrue(any(ev[0] == 'key' and ev[2] is False for ev in inp.events))

                # Even after clock advances (owner stopped polling), /status stays handed_off=True & safe_to_handoff=True
                now[0] += 5.0
                st_code, st_after = _http_get_json(f'{base}/status')
                self.assertEqual(st_code, 200)
                self.assertTrue(st_after['handed_off'])
                self.assertTrue(st_after['safe_to_handoff'])
                self.assertEqual(st_after['command'], 'stop')
            finally:
                rt.close()

    def test_standalone_control_server_handoff_fallback(self):
        state = {'cmd': 'run', 'sample': dict(combat=True, casting=False, dead=False)}
        srv = ControlServer(
            lambda: {'phase': 'ok', 'command': state['cmd'], 'sample': state['sample']},
            lambda c: state.__setitem__('cmd', c) or c,
            port=0,
        )
        try:
            port = srv.server.server_address[1]
            code, body = _http_post_json(f'http://127.0.0.1:{port}/handoff')
            self.assertEqual(code, 409)
            self.assertEqual(body['reason'], 'unsafe_to_handoff')
            self.assertEqual(state['cmd'], 'run')

            state['sample'] = dict(combat=False, casting=False, dead=False)
            code, body = _http_post_json(f'http://127.0.0.1:{port}/handoff')
            self.assertEqual(code, 200)
            self.assertEqual(body['terminal_state'], 'HANDOFF_CONFIRMED')
            self.assertEqual(state['cmd'], 'stop')
        finally:
            srv.close()


class TestCliRestoreForegroundAndGuardNoLogout(unittest.TestCase):
    def test_restore_foreground_defaults_true_and_opt_out_works_everywhere(self):
        parser = build_parser()

        # Default is True on field-session and other subcommands
        for argv in (
            ['field-session', '--profile', 'wetlands-greenbelt'],
            ['walk', '--route', 'eastvale-goldshire'],
            ['patrol', '--profile', 'eastvale-grind'],
            ['auto', '--profile', 'westfall-south'],
        ):
            args = parser.parse_args(argv)
            self.assertTrue(args.restore_foreground, argv)
            self.assertFalse(args.no_restore_foreground, argv)

        # Explicit --restore-foreground accepted both before and after subcommand
        for argv in (
            ['--restore-foreground', 'field-session', '--profile', 'wetlands-greenbelt'],
            ['field-session', '--profile', 'wetlands-greenbelt', '--restore-foreground'],
            ['--restore-foreground', 'walk', '--route', 'eastvale-goldshire'],
        ):
            args = parser.parse_args(argv)
            self.assertTrue(args.restore_foreground, argv)
            self.assertFalse(args.no_restore_foreground, argv)

        # Explicit --no-restore-foreground opts out both before and after subcommand
        for argv in (
            ['--no-restore-foreground', 'field-session', '--profile', 'wetlands-greenbelt'],
            ['field-session', '--profile', 'wetlands-greenbelt', '--no-restore-foreground'],
            ['--no-restore-foreground', 'walk', '--route', 'eastvale-goldshire'],
        ):
            args = parser.parse_args(argv)
            self.assertFalse(args.restore_foreground, argv)
            self.assertTrue(args.no_restore_foreground, argv)

    def test_guard_no_logout_parsing_and_forwarding(self):
        parser = build_parser()

        a_def = parser.parse_args(['field-session', '--profile', 'wetlands-greenbelt'])
        self.assertFalse(a_def.guard_no_logout)

        a_top = parser.parse_args(['--after', 'guard', '--guard-no-logout', 'field-session', '--profile', 'wetlands-greenbelt'])
        self.assertTrue(a_top.guard_no_logout)
        self.assertEqual(a_top.after, 'guard')

        a_sub = parser.parse_args(['--after', 'guard', 'field-session', '--profile', 'wetlands-greenbelt', '--guard-no-logout'])
        self.assertTrue(a_sub.guard_no_logout)

        # cmd_field_session forwards restore_foreground=True and guard_no_logout=True
        fake_rt = mock.MagicMock(report={})
        fake_ctx = mock.MagicMock()
        fake_ctx.__enter__.return_value = fake_rt
        fake_ctx.__exit__.return_value = False
        emitted = []
        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx) as m_live, \
             mock.patch('wowclient.cli.run_field_session', return_value=dict(
                 task_result='time_budget_complete',
                 safe_terminal=True,
                 terminal_state=TerminalState.SAFE_OWNED.value,
             )) as m_rfs, \
             mock.patch('wowclient.cli._emit', side_effect=lambda p, _o='': emitted.append(p)):
            rc = cmd_field_session(a_sub)
        self.assertEqual(rc, 0)
        self.assertTrue(m_live.call_args.kwargs['restore_foreground'])
        self.assertTrue(m_rfs.call_args.kwargs['guard_no_logout'])

        # _run_safe_finish omits selection_reference when after='guard' & guard_no_logout=True
        fake_img = Image.new('RGB', (4, 4), (1, 2, 3))
        rt_guard = SimpleNamespace(command='run', report={})
        with mock.patch('wowclient.cli._load_reference_image', return_value=fake_img), \
             mock.patch('wowclient.cli.ensure_safe_finish', return_value=dict(result='guard_completed')) as m_fin:
            _run_safe_finish(rt_guard, argparse.Namespace(after='guard', guard_no_logout=True, guard_seconds=10.0, logout_reference=''))
        self.assertIsNone(m_fin.call_args.kwargs['selection_reference'])

        # _run_safe_finish keeps selection_reference when guard_no_logout=False (backward compat)
        with mock.patch('wowclient.cli._load_reference_image', return_value=fake_img), \
             mock.patch('wowclient.cli.ensure_safe_finish', return_value=dict(result='character_selection_confirmed')) as m_fin2:
            _run_safe_finish(rt_guard, argparse.Namespace(after='guard', guard_no_logout=False, guard_seconds=10.0, logout_reference=''))
        self.assertIs(m_fin2.call_args.kwargs['selection_reference'], fake_img)


class TestFieldSessionTerminalStateEmission(unittest.TestCase):
    def _run_with_safety(self, safety_return, *, after='logout', guard_no_logout=False,
                         handed_off=False, latest=None, parity_ok=True, task_exc=None):
        profile = load_field_profile('wetlands-greenbelt')
        clk = [100.0]
        snap = latest if latest is not None else _make_state(combat=False, casting=False, dead=False, speed=0.0)
        rt = SimpleNamespace(
            run_name='fs_test',
            command='stop' if handed_off else 'run',
            handed_off=handed_off,
            running=not handed_off,
            latest=snap,
            report={},
            deaths=0,
            allow_live_window_ops=False,
            clock=lambda: clk[0],
            sleep=lambda s: clk.__setitem__(0, clk[0] + float(s)),
            read=lambda **_kw: snap,
            wait_ready=lambda **_kw: snap,
            phase=lambda *_a, **_kw: None,
            persist=lambda **_kw: None,
            recently_killed_guids=lambda: set(),
        )
        captured_sel_refs = []

        def fake_safe_finish(_rt, **kw):
            captured_sel_refs.append(kw.get('selection_reference'))
            if callable(safety_return):
                return safety_return(kw)
            return dict(safety_return)

        sel_ref_obj = object()
        parity_res = dict(ok=parity_ok, blockers=[] if parity_ok else ['missing_bind'])
        with mock.patch('wowclient.field_session.Detour3DNavigator', return_value=mock.MagicMock()), \
             mock.patch('wowclient.field_session.validate_field_session_parity', return_value=parity_res), \
             mock.patch('wowclient.field_session.check_addon_lua_sync', return_value=dict(ok=True, status='ok', warnings=[])), \
             mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=fake_safe_finish):
            if task_exc is not None:
                rt.wait_ready = mock.Mock(side_effect=task_exc)
            elif parity_ok:
                # Immediately complete budget on startup by setting budget_s=0.0 after wait_ready
                orig_wait = rt.wait_ready

                def wait_and_expire(**_kw):
                    clk[0] += 1000.0
                    return orig_wait()

                rt.wait_ready = wait_and_expire
            rep = run_field_session(
                rt,
                profile,
                budget_s=10.0,
                after=after,
                guard_duration_s=5.0,
                guard_no_logout=guard_no_logout,
                selection_reference=sel_ref_obj,
                enforce_parity_gate=True,
                baseline_store_path=None,
            )
        return rep, captured_sel_refs, sel_ref_obj

    def test_field_session_emits_logout_confirmed(self):
        rep, refs, sel_ref = self._run_with_safety(
            dict(result='character_selection_confirmed', final=dict(dead=False, combat=False, speed=0.0)),
            after='logout',
        )
        self.assertTrue(rep['safe_terminal'])
        self.assertEqual(rep['terminal_state'], TerminalState.LOGOUT_CONFIRMED.value)
        self.assertIs(refs[-1], sel_ref)

    def test_field_session_emits_safe_owned_on_guard_no_logout(self):
        rep, refs, _sel_ref = self._run_with_safety(
            dict(result='guard_completed', final=dict(dead=False, combat=False, speed=0.0)),
            after='guard',
            guard_no_logout=True,
        )
        self.assertTrue(rep['safe_terminal'])
        self.assertEqual(rep['terminal_state'], TerminalState.SAFE_OWNED.value)
        self.assertIsNone(refs[-1], 'guard_no_logout=True must pass selection_reference=None to ensure_safe_finish')

    def test_field_session_emits_safe_owned_on_ooc_menu_button_inactive(self):
        rep, _refs, _sel_ref = self._run_with_safety(
            dict(result='menu_button_inactive', after='logout', final=dict(dead=False, combat=False, speed=0.0)),
            after='logout',
        )
        self.assertFalse(rep['safe_terminal'])
        self.assertEqual(rep['terminal_state'], TerminalState.SAFE_OWNED.value)

    def test_field_session_emits_handoff_confirmed(self):
        rep, _refs, _sel_ref = self._run_with_safety(
            dict(result='skipped_stopped_or_handed_off'),
            after='logout',
            handed_off=True,
            latest=_make_state(combat=False, casting=False, dead=False, speed=0.0),
        )
        self.assertTrue(rep.get('handed_off'))
        self.assertEqual(rep['terminal_state'], TerminalState.HANDOFF_CONFIRMED.value)

    def test_field_session_emits_recovery_required_on_death(self):
        rep, _refs, _sel_ref = self._run_with_safety(
            dict(result='player_dead', final=dict(dead=True, combat=False, speed=0.0)),
            after='logout',
        )
        self.assertFalse(rep['safe_terminal'])
        self.assertEqual(rep['terminal_state'], TerminalState.RECOVERY_REQUIRED.value)

    def test_field_session_emits_blocked_on_parity_gate_and_telemetry_error(self):
        rep, _refs, _sel_ref = self._run_with_safety(
            dict(result='telemetry_unavailable'),
            after='logout',
            parity_ok=False,
            latest=None,
        )
        self.assertEqual(rep['task_result'], 'parity_gate_failed')
        self.assertFalse(rep['safe_terminal'])
        self.assertEqual(rep['terminal_state'], TerminalState.BLOCKED.value)


if __name__ == '__main__':
    unittest.main()
