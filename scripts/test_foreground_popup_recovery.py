"""HR-041 offline unit tests: Layer 1 millisecond foreground-steal self-healing
+ hardened `lab_driver5.ensure_foreground()` + Layer 2 never-abandon-combat fail-safe.

100% offline/mocked — NEVER touches Wow.exe, never sends live desktop input.
"""
import argparse
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))

from client_frame_guard import FrameGuard
from wowclient.owner import ClientRuntime
from wowclient.telemetry import TelemetryReader


PLAYER_GUID = '0x000000000000000F'


def _make_state(seq=10, game_ms=10000, *, combat=True, dead=False, casting=False,
                health=1525, max_health=1525, power=3098, **overrides):
    st = {
        'sequence': seq,
        'game_ms': game_ms,
        'player_guid': PLAYER_GUID,
        'health': health,
        'max_health': max_health,
        'power': power,
        'max_power': 3100,
        'combat': combat,
        'dead': dead,
        'casting': casting,
        'speed': 0.0,
        'pos_x': 0.5844,
        'pos_y': 0.5605,
        'facing': 2.39,
        'chat_open': False,
        'game_menu': False,
        'target_exists': combat,
        'target_attackable': combat,
        'target_dead': False,
        'target_guid': '0xF130001532008D4F' if combat else '0x0000000000000000',
        'target_attacking_player': combat,
        'target_health': 1773 if combat else 0,
        'target_max_health': 2139 if combat else 0,
        'attacker_guid': '0x0000000000000000',
        'attacker_at': 0,
        'attacker_serial': 0,
        'level': 45,
        'xp': 51849,
        'xp_max': 96300,
        'events': [],
        'ui_errors': 0,
        'zone_hash': 40151,
        'frost_armor': True,
        'armor_active': True,
        'arcane_intellect': True,
        'has_water': True,
        'has_food': True,
        'consumables_telemetry': True,
        'enemy_nameplates_on': True,
        'nameplate_cvar_telemetry': True,
    }
    st.update(overrides)
    return st


def _disp_ready(hwnd=52167840, pid=61332):
    game = {
        'hwnd': hwnd,
        'pid': pid,
        'cls': 'GxWindowClassD3d',
        'visible': True,
        'iconic': False,
        'rect': (0, 0, 1920, 1080),
    }
    return {
        'ready': True,
        'foreground': dict(game),
        'game': dict(game),
        'hits': [dict(game), dict(game), dict(game)],
    }


def _disp_ghost_terminal(game_hwnd=52167840, game_pid=61332, fg_hwnd=52822194, fg_pid=22028):
    """Exact replica of 2026-12-31 live incident `capture_failure_1.json`."""
    game = {
        'hwnd': game_hwnd,
        'pid': game_pid,
        'cls': 'GxWindowClassD3d',
        'visible': True,
        'iconic': False,
        'rect': (0, 0, 1920, 1080),
    }
    fg = {
        'hwnd': fg_hwnd,
        'pid': fg_pid,
        'cls': 'CASCADIA_HOSTING_WINDOW_CLASS',
        'visible': False,
        'iconic': False,
        'rect': (148, 156, 1277, 791),
    }
    return {
        'ready': False,
        'foreground': fg,
        'game': dict(game),
        'hits': [dict(game), dict(game), dict(game)],
    }


def _disp_visible_popup(game_hwnd=52167840, game_pid=61332, fg_hwnd=999001, fg_pid=33100):
    game = {
        'hwnd': game_hwnd,
        'pid': game_pid,
        'cls': 'GxWindowClassD3d',
        'visible': True,
        'iconic': False,
        'rect': (0, 0, 1920, 1080),
    }
    fg = {
        'hwnd': fg_hwnd,
        'pid': fg_pid,
        'cls': 'ConsoleWindowClass',
        'visible': True,
        'iconic': False,
        'rect': (200, 180, 1100, 720),
    }
    return {
        'ready': False,
        'foreground': fg,
        'game': dict(game),
        'hits': [dict(fg), dict(game), dict(game)],
    }


class _MockInputBackend:
    def __init__(self, mod_held=False):
        self.mod_held = mod_held
        self.keys = []
        self.mouse_moves = []

    def send_key(self, vk, down):
        self.keys.append((vk, down))

    def move_mouse_rel(self, dx, dy):
        self.mouse_moves.append((dx, dy))

    def mouse_button(self, btn, down):
        pass

    def modifier_held(self):
        return self.mod_held


class TestLayer1ForegroundReadRecovery(unittest.TestCase):
    def _build_runtime(self, tmp, *, disp_holder, restore_fn, decode_fn=None,
                       roi_decode_fn=None, mod_held=False, restore_foreground=True,
                       failures=None):
        now = [100.0]
        seq = [10]
        img = Image.new('RGB', (32, 32), (25, 35, 45))
        roi_img = Image.new('RGB', (32, 8), (25, 35, 45))

        def clock():
            return now[0]

        def sleep(dt):
            now[0] += float(dt)

        def default_decode(_im):
            seq[0] += 1
            return _make_state(seq=seq[0], game_ms=10000 + seq[0] * 50, combat=True)

        dec = decode_fn or default_decode
        rdec = roi_decode_fn or dec
        tel = TelemetryReader(
            capture=lambda: img,
            roi_capture=lambda: roi_img,
            display_check=lambda: disp_holder[0],
            decode_fn=dec,
            roi_decode_fn=rdec,
            frame_guard=FrameGuard(),
            expected_player_guid=PLAYER_GUID,
            clock=clock,
            on_failure=(lambda n, meta, *_a: failures.append((n, meta))) if failures is not None else None,
        )
        backend = _MockInputBackend(mod_held=mod_held)
        rt = ClientRuntime(
            run_name='hr041_test',
            run_dir=Path(tmp) / 'run',
            telemetry=tel,
            input_backend=backend,
            clock=clock,
            sleep=sleep,
            restore_foreground=restore_foreground,
            restore_foreground_fn=restore_fn,
        )
        # Prime FrameGuard cleanly with 2 advancing frames
        disp_holder[0] = _disp_ready()
        with self.assertRaisesRegex(RuntimeError, 'waiting for advancing game frames'):
            tel.read()
        now[0] += 0.05
        st0 = rt.read()
        self.assertTrue(tel.is_fresh())
        self.assertTrue(st0['combat'])
        return rt, tel, backend, now, seq

    def test_mid_combat_visible_popup_recovers_transparently_in_read_and_read_fast(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = [_disp_ready()]
            restore_calls = []
            failures = []

            def fake_restore():
                restore_calls.append(len(restore_calls) + 1)
                disp[0] = _disp_ready()
                return True

            rt, tel, _backend, now, _seq = self._build_runtime(
                tmp, disp_holder=disp, restore_fn=fake_restore, failures=failures,
            )

            # 1) Full-frame rt.read() mid-combat visible ConsoleWindowClass popup steal
            disp[0] = _disp_visible_popup()
            t_before = now[0]
            st1 = rt.read()
            self.assertTrue(st1['combat'])
            self.assertTrue(tel.is_fresh())
            self.assertEqual(len(restore_calls), 1)
            self.assertEqual(tel.failure_count, 0, 'Recovered blip must not pollute failure_count')
            self.assertEqual(failures, [], 'Recovered blip must not spam capture_failure_N dumps')
            self.assertLess(now[0] - t_before, 0.5)

            alerts = [a for a in rt.report['alerts'] if a.get('kind') == 'foreground_auto_restored']
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]['fg_cls'], 'ConsoleWindowClass')
            self.assertIs(alerts[0]['fg_visible'], True)
            self.assertIs(alerts[0]['ghost_fg'], False)
            self.assertEqual(alerts[0]['attempts'], 1)
            self.assertIs(alerts[0]['in_combat'], True)
            self.assertGreaterEqual(alerts[0]['elapsed_ms'], 0.0)

            # 2) Immediate second popup 0.1s later during rt.read_fast() (use_roi=True)
            # Must bypass the 1.5s normal throttle via force=True!
            now[0] += 0.10
            disp[0] = _disp_visible_popup()
            st2 = rt.read_fast()
            self.assertTrue(st2['combat'])
            self.assertTrue(tel.is_fresh())
            self.assertEqual(len(restore_calls), 2)
            self.assertEqual(tel.failure_count, 0)
            self.assertGreaterEqual(tel.roi_reads, 1)

    def test_mid_combat_ghost_invisible_terminal_steal_matches_live_incident(self):
        """Reproduces 2026-12-31 `capture_failure_1.json` (CASCADIA_HOSTING_WINDOW_CLASS, visible=False)."""
        with tempfile.TemporaryDirectory() as tmp:
            disp = [_disp_ready()]
            restore_calls = []
            failures = []

            def fake_restore():
                restore_calls.append(1)
                # Succeed on 2nd attempt to also verify bounded multi-attempt retry
                if len(restore_calls) >= 2:
                    disp[0] = _disp_ready()
                    return True
                return False

            rt, tel, _backend, now, _seq = self._build_runtime(
                tmp, disp_holder=disp, restore_fn=fake_restore, failures=failures,
            )

            disp[0] = _disp_ghost_terminal()
            t0 = now[0]
            st = rt.read_fast()
            elapsed = now[0] - t0

            self.assertTrue(st['combat'])
            self.assertTrue(tel.is_fresh())
            self.assertEqual(len(restore_calls), 2)
            self.assertLessEqual(elapsed, 2.5)
            self.assertEqual(tel.failure_count, 0)
            self.assertEqual(failures, [])

            alerts = [a for a in rt.report['alerts'] if a.get('kind') == 'foreground_auto_restored']
            self.assertEqual(len(alerts), 1)
            a = alerts[0]
            self.assertEqual(a['fg_cls'], 'CASCADIA_HOSTING_WINDOW_CLASS')
            self.assertIs(a['fg_visible'], False)
            self.assertIs(a['ghost_fg'], True)
            self.assertEqual(a['attempts'], 2)
            self.assertIs(a['in_combat'], True)
            self.assertIn('elapsed_ms', a)
            self.assertIn('at', a)

    def test_minimized_or_hidden_wow_refuses_restore_and_raises_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = [_disp_ready()]
            restore_calls = []
            failures = []

            rt, tel, _backend, _now, _seq = self._build_runtime(
                tmp, disp_holder=disp, restore_fn=lambda: restore_calls.append(1), failures=failures,
            )

            # Minimized (iconic=True)
            minimized = _disp_visible_popup()
            minimized['game']['iconic'] = True
            disp[0] = minimized
            with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
                rt.read()
            self.assertEqual(restore_calls, [], 'Must NOT fight to restore minimized Wow.exe')
            self.assertEqual(tel.failure_count, 1)
            self.assertEqual(len(failures), 1)

            # Hidden (visible=False)
            hidden = _disp_visible_popup()
            hidden['game']['visible'] = False
            disp[0] = hidden
            with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
                rt.read()
            self.assertEqual(restore_calls, [], 'Must NOT fight to restore hidden Wow.exe')

    def test_persistent_unrecoverable_focus_steal_bounded_and_cools_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = [_disp_ready()]
            restore_calls = []
            failures = []

            def failing_restore():
                restore_calls.append(1)
                return False

            rt, tel, _backend, now, _seq = self._build_runtime(
                tmp, disp_holder=disp, restore_fn=failing_restore, failures=failures,
            )

            disp[0] = _disp_visible_popup()
            t0 = now[0]
            with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
                rt.read()
            elapsed = now[0] - t0

            self.assertEqual(len(restore_calls), 3, 'Must cap retries at max_attempts=3')
            self.assertLessEqual(elapsed, 2.5, 'Must stay within 2.5s budget')
            self.assertEqual(tel.failure_count, 1, 'Real unrecovered failure must be recorded')
            self.assertEqual(len(failures), 1)

            # Immediate retry during failure cooldown must NOT hammer restore_fn again
            now[0] += 0.05
            with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
                rt.read()
            self.assertEqual(len(restore_calls), 3, 'Failure cooldown must prevent infinite loop')

    def test_ready_display_transient_strip_blip_nudges_once_when_no_modifier_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            disp = [_disp_ready()]
            seq = [10]
            blip = [False]
            failures = []

            def decode_with_one_blip(_im):
                if blip[0]:
                    blip[0] = False
                    raise ValueError('cursor covering telemetry strip')
                seq[0] += 1
                return _make_state(seq=seq[0], game_ms=10000 + seq[0] * 50, combat=True)

            rt, tel, backend, _now, _seq = self._build_runtime(
                tmp, disp_holder=disp, restore_fn=lambda: True,
                decode_fn=decode_with_one_blip, failures=failures,
            )

            # Case A: modifier NOT held -> nudges once and recovers
            blip[0] = True
            st = rt.read()
            self.assertTrue(st['combat'])
            self.assertTrue(tel.is_fresh())
            self.assertEqual(len(backend.mouse_moves), 1)
            self.assertEqual(tel.failure_count, 0)

            # Case B: modifier IS held -> does NOT nudge, raises cleanly and commits failure
            backend.mod_held = True
            blip[0] = True
            with self.assertRaisesRegex(RuntimeError, 'capture interrupted'):
                rt.read()
            self.assertEqual(len(backend.mouse_moves), 1)
            self.assertEqual(tel.failure_count, 1)


class TestLabDriver5EnsureForegroundHardening(unittest.TestCase):
    def test_ensure_foreground_attach_thread_and_zorder_fallbacks_never_move_or_resize_d3d(self):
        import lab_driver5 as d

        wow_hwnd = 52167840
        term_hwnd = 52822194
        calls = []

        # Scenario 1: Direct SetForegroundWindow fails, AttachThreadInput succeeds -> must detach in finally!
        fg_state = {'hwnd': term_hwnd}
        set_fg_attempts = {'n': 0}

        class _FakeUser32:
            def GetForegroundWindow(self):
                return fg_state['hwnd']

            def AttachThreadInput(self, id_attach, id_attach_to, f_attach):
                calls.append(('AttachThreadInput', id_attach, id_attach_to, bool(f_attach)))
                return 1

            def BringWindowToTop(self, hwnd):
                calls.append(('u.BringWindowToTop', hwnd))
                return 1

            def keybd_event(self, vk, sc, flags, extra):
                calls.append(('keybd_event', vk, flags))

        class _FakeWin32Gui:
            def GetWindowRect(self, hwnd):
                return (0, 0, 1920, 1080)

            def IsIconic(self, hwnd):
                return False

            def IsWindowVisible(self, hwnd):
                return True

            def GetClassName(self, hwnd):
                return 'GxWindowClassD3d'

            def LockSetForegroundWindow(self, code):
                pass

            def UnlockSetForegroundWindow(self, code):
                pass

            def BringWindowToTop(self, hwnd):
                calls.append(('BringWindowToTop', hwnd))

            def SetWindowPos(self, hwnd, insert_after, x, y, w, h, flags):
                calls.append(('SetWindowPos', hwnd, insert_after, x, y, w, h, flags))

            def SetForegroundWindow(self, hwnd):
                set_fg_attempts['n'] += 1
                calls.append(('SetForegroundWindow', hwnd, set_fg_attempts['n']))
                if set_fg_attempts['n'] >= 2:
                    fg_state['hwnd'] = wow_hwnd

        class _FakeWin32Process:
            def GetWindowThreadProcessId(self, hwnd):
                return (4001, 22028) if hwnd == term_hwnd else (5001, 61332)

        with mock.patch.object(d, 'u', _FakeUser32()), \
             mock.patch.object(d, 'win32gui', _FakeWin32Gui()), \
             mock.patch.object(d, 'win32process', _FakeWin32Process()), \
             mock.patch.object(d, '_get_current_thread_id', return_value=9001), \
             mock.patch.object(d.time, 'sleep', lambda _s: None):
            ok = d.restore_foreground(wow_hwnd)

        self.assertTrue(ok)
        self.assertIn(('AttachThreadInput', 4001, 9001, True), calls)
        self.assertIn(('AttachThreadInput', 4001, 9001, False), calls)
        self.assertIn(('BringWindowToTop', wow_hwnd), calls)
        # Must NOT have invoked Alt keybd_event since AttachThreadInput succeeded
        self.assertFalse(any(c[0] == 'keybd_event' for c in calls))

        # Scenario 2: Both direct & AttachThreadInput fail -> Z-order TOPMOST/NOTOPMOST with SWP_NOMOVE|SWP_NOSIZE
        calls.clear()
        fg_state['hwnd'] = term_hwnd
        set_fg_attempts['n'] = 0

        class _FakeWin32GuiZOrder(_FakeWin32Gui):
            def SetForegroundWindow(self, hwnd):
                set_fg_attempts['n'] += 1
                calls.append(('SetForegroundWindow', hwnd, set_fg_attempts['n']))
                if set_fg_attempts['n'] >= 3:
                    fg_state['hwnd'] = wow_hwnd

        with mock.patch.object(d, 'u', _FakeUser32()), \
             mock.patch.object(d, 'win32gui', _FakeWin32GuiZOrder()), \
             mock.patch.object(d, 'win32process', _FakeWin32Process()), \
             mock.patch.object(d, '_get_current_thread_id', return_value=9001), \
             mock.patch.object(d.time, 'sleep', lambda _s: None):
            rect = d.ensure_foreground(wow_hwnd, settle_s=0.0)

        self.assertEqual(rect, (0, 0, 1920, 1080))
        swp_calls = [c for c in calls if c[0] == 'SetWindowPos']
        self.assertEqual(len(swp_calls), 2, f'Expected TOPMOST + NOTOPMOST pair, got {swp_calls}')
        expected_flags = d.win32con.SWP_NOMOVE | d.win32con.SWP_NOSIZE | d.win32con.SWP_SHOWWINDOW
        self.assertEqual(swp_calls[0], ('SetWindowPos', wow_hwnd, d.win32con.HWND_TOPMOST, 0, 0, 0, 0, expected_flags))
        self.assertEqual(swp_calls[1], ('SetWindowPos', wow_hwnd, d.win32con.HWND_NOTOPMOST, 0, 0, 0, 0, expected_flags))
        # Verify AttachThreadInput still detached cleanly in finally!
        self.assertIn(('AttachThreadInput', 4001, 9001, True), calls)
        self.assertIn(('AttachThreadInput', 4001, 9001, False), calls)


class TestLayer2NeverAbandonCombatFailSafe(unittest.TestCase):
    def test_run_field_session_mid_combat_capture_error_reclaims_fg_and_runs_safe_finish(self):
        from wowclient.constants import zone_map_id
        from wowclient.field_session import load_field_profile, run_field_session

        prof = load_field_profile('tanaris-43-46')
        pt0 = prof['points'][0]
        mid = zone_map_id(prof['zone_hash'])
        st_ooc = _make_state(
            seq=10, game_ms=10000, combat=False, dead=False,
            health=1525, max_health=1525, power=3098,
            pos_x=pt0[0], pos_y=pt0[1],
            zone_hash=prof['zone_hash'], map_id=mid, level=45,
        )
        st_combat = _make_state(
            seq=20, game_ms=20000, combat=True, dead=False,
            health=1400, max_health=1525, power=2800,
            pos_x=pt0[0], pos_y=pt0[1],
            zone_hash=prof['zone_hash'], map_id=mid, level=45,
        )
        st_safe = _make_state(
            seq=30, game_ms=30000, combat=False, dead=False,
            health=1450, max_health=1525, power=2900, speed=0.0,
            pos_x=pt0[0], pos_y=pt0[1],
            zone_hash=prof['zone_hash'], map_id=mid, level=45,
        )

        now = [500.0]
        reclaim_calls = []
        finish_calls = []

        class _FakeFieldRuntime:
            def __init__(self):
                self.latest = dict(st_ooc)
                self.command = 'run'
                self.handed_off = False
                self.started = 400.0
                self.restore_foreground = True
                self._fg_restore_fail_cooldown_until = 9999.0
                self.report = {'alerts': []}
                self.telemetry = SimpleNamespace(
                    display_check=lambda: _disp_ready(),
                    is_fresh=lambda: True,
                )
                self.io = SimpleNamespace(capture=lambda *a, **kw: None)

            @property
            def running(self):
                return self.command == 'run'

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += float(dt)

            def phase(self, *_a, **_kw):
                pass

            def persist(self, **_kw):
                pass

            def has_active_or_pending_combat(self, state=None):
                s = self.latest if state is None else state
                return bool(s and not s.get('dead') and (s.get('combat') or s.get('casting')))

            def maybe_restore_foreground(self, disp=None, *, force=False, max_attempts=1):
                reclaim_calls.append((force, max_attempts))
                return True

            def read(self, **_kw):
                return dict(self.latest)

            def wait_ready(self, **_kw):
                return dict(self.latest)

            def recently_killed_guids(self):
                return set()

        rt = _FakeFieldRuntime()

        class _StubNav:
            def available(self):
                return True

            def plan_path_norm(self, start, goal, _zone, **_kw):
                return {'ok': True, 'waypoints_norm': [start, goal], 'reason': 'ok'}

            def probe_lateral_safety_norm(self, *_a, **_kw):
                return {'safe': True}

        def fake_patrol(*_a, **_kw):
            # Patrol enters combat, then an unrecovered capture interrupted fires mid-combat!
            rt.latest = dict(st_combat)
            raise RuntimeError('capture interrupted')

        def fake_safe_finish(runtime, **kw):
            finish_calls.append(dict(after=kw.get('after'), has_combat_cfg=kw.get('combat_config') is not None,
                                     has_retreat_cfg=kw.get('retreat_config') is not None))
            runtime.latest = dict(st_safe)
            return dict(
                after=kw.get('after'),
                result='guard_completed',
                guard={'result': 'guard_completed'},
                final=dict(st_safe),
            )

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch('wowclient.field_session.run_patrol', side_effect=fake_patrol), \
             mock.patch('wowclient.field_session.ensure_safe_finish', side_effect=fake_safe_finish), \
             mock.patch('wowclient.field_session.validate_field_session_parity', return_value={'ok': True, 'issues': []}), \
             mock.patch('wowclient.field_session.validate_live_character_parity', return_value={'ok': True, 'issues': []}):
            rep = run_field_session(
                rt, prof, budget_s=120.0, after='guard', guard_duration_s=5.0,
                navigator=_StubNav(), start_at_origin=True,
                enforce_parity_gate=False,
                baseline_store_path=Path(tmp) / 'baselines.json',
            )

        self.assertEqual(rep['task_result'], 'task_error')
        self.assertEqual(rep['error'], 'capture interrupted')
        self.assertEqual(reclaim_calls, [(True, 3)])
        self.assertEqual(len(finish_calls), 1)
        self.assertEqual(finish_calls[0]['after'], 'guard')
        self.assertTrue(finish_calls[0]['has_combat_cfg'])
        self.assertTrue(finish_calls[0]['has_retreat_cfg'])
        cer = rep.get('combat_error_recovery')
        self.assertIsInstance(cer, dict)
        self.assertTrue(cer['triggered'])
        self.assertEqual(cer['reason'], 'capture interrupted')
        self.assertTrue(cer['foreground_restored'])
        self.assertEqual(cer['safe_finish_result'], 'guard_completed')
        self.assertTrue(rep['safe_terminal'])
        self.assertTrue(
            any(a.get('kind') == 'combat_error_recovery_triggered' for a in rt.report['alerts'])
        )

    def test_cmd_field_session_enters_guard_standby_after_transient_task_error(self):
        from wowclient.cli import cmd_field_session

        st_safe = _make_state(seq=40, game_ms=40000, combat=False, dead=False, speed=0.0)
        reclaim_calls = []
        safe_finish_calls = []
        emitted = []

        class _FakeRT:
            def __init__(self):
                self.handed_off = False
                self.command = 'run'
                self.latest = _make_state(seq=35, combat=True, dead=False)
                self.report = {}
                self.telemetry = SimpleNamespace(display_check=lambda: _disp_ready())

            def maybe_restore_foreground(self, disp=None, *, force=False, max_attempts=1):
                reclaim_calls.append((force, max_attempts))
                return True

        fake_rt = _FakeRT()
        fake_ctx = mock.MagicMock()
        fake_ctx.__enter__.return_value = fake_rt
        fake_ctx.__exit__.return_value = False

        args = argparse.Namespace(
            profile='tanaris-43-46', validate_only=False, budget=120.0, max_laps=0,
            stop_at_level=None, after='guard', guard_seconds=30.0, guard_no_logout=True,
            logout_reference='', reference='', recovery_only=False, start_at_origin=False,
            enter_first=False, three_add_kill_one=False, no_three_add_kill_one=False,
            player_guid=PLAYER_GUID, port=0, restore_foreground=True, no_restore_foreground=False,
            out='', turn_mode=None, armor=None, expected_max_health=None,
        )

        # Case A: run_field_session returns task_error with safety=telemetry_unavailable (guard skipped)
        def fake_run_safe_finish(rt, a, **_kw):
            safe_finish_calls.append(a.after)
            rt.latest = dict(st_safe)
            return dict(
                after=a.after,
                result='guard_completed',
                guard={'result': 'guard_completed'},
                final=dict(st_safe),
            )

        incomplete_report = dict(
            profile='tanaris-43-46',
            task_result='task_error',
            error='capture interrupted',
            safety=dict(result='telemetry_unavailable', guard=None),
            safe_terminal=False,
        )

        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx), \
             mock.patch('wowclient.cli.run_field_session', return_value=incomplete_report), \
             mock.patch('wowclient.cli._run_safe_finish', side_effect=fake_run_safe_finish), \
             mock.patch('wowclient.cli._emit', side_effect=lambda p, _o='': emitted.append(p)):
            rc = cmd_field_session(args)

        self.assertEqual(rc, 1)  # safe_terminal=True with task_error -> exit code 1 (not 2 unsafe!)
        self.assertEqual(reclaim_calls, [(True, 3)])
        self.assertEqual(safe_finish_calls, ['guard'])
        self.assertEqual(emitted[0]['safety']['result'], 'guard_completed')
        self.assertTrue(emitted[0]['safe_terminal'])
        self.assertTrue(emitted[0]['combat_error_recovery']['triggered'])
        self.assertEqual(emitted[0]['combat_error_recovery']['safe_finish_result'], 'guard_completed')

        # Case B: run_field_session raises uncaught RuntimeError('capture interrupted') directly
        reclaim_calls.clear()
        safe_finish_calls.clear()
        emitted.clear()
        fake_rt.latest = _make_state(seq=45, combat=True, dead=False)

        with mock.patch('wowclient.cli.ClientRuntime.live', return_value=fake_ctx), \
             mock.patch('wowclient.cli.run_field_session', side_effect=RuntimeError('capture interrupted')), \
             mock.patch('wowclient.cli._run_safe_finish', side_effect=fake_run_safe_finish), \
             mock.patch('wowclient.cli._emit', side_effect=lambda p, _o='': emitted.append(p)):
            rc_b = cmd_field_session(args)

        self.assertEqual(rc_b, 1)
        self.assertEqual(reclaim_calls, [(True, 3)])
        self.assertEqual(safe_finish_calls, ['guard'])
        self.assertEqual(emitted[0]['task_result'], 'task_error')
        self.assertEqual(emitted[0]['safety']['result'], 'guard_completed')
        self.assertTrue(emitted[0]['safe_terminal'])
        self.assertTrue(emitted[0]['combat_error_recovery']['triggered'])


if __name__ == '__main__':
    unittest.main()
