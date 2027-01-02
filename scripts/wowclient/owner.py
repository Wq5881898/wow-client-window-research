"""Unique input owner runtime: kernel mutex, isolated IO, TimedKey input, and HTTP control.

Replaces the legacy `exec()`-patched `fourway_continuous.py` / `eastvale_forward_owner_1120.py`
prefix with a single composable context manager (`ClientRuntime`) whose hardware hooks can be
injected cleanly for deterministic offline tests.
"""
import collections
import ctypes
from ctypes import wintypes
from dataclasses import asdict, is_dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
import uuid

from client_frame_guard import FrameGuard
from client_timed_key import TimedKey

from .constants import (
    DEFAULT_MUTEX_NAME,
    DEFAULT_OWNER_PORT,
    KeyChord,
    MODIFIER_KEYS,
    MOVEMENT_KEYS,
    PLAYER_GUID_PROBEHUMAN,
    VK_CONTROL,
    VK_ESCAPE,
    VK_MENU,
    VK_RETURN,
    VK_SHIFT,
    ZERO_GUID,
    is_forbidden_chord,
)
from .receipts import TerminalState
from .telemetry import (
    DEFAULT_TELEMETRY_ROI,
    TelemetryReader,
    check_display_ready,
    decode_live_frame,
    decode_live_roi_frame,
    wait_advancing_frames,
)


def _report_json_default(value):
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')


class OwnerIO:
    """Atomic JSON/image evidence writer. IO errors are logged and never kill control."""

    def __init__(self, directory, replace=os.replace):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.replace = replace
        self.errors = collections.deque(maxlen=128)
        self.events = collections.deque(maxlen=512)
        self.lock = threading.RLock()
        self.sequence = 0

    def note(self, source, error):
        with self.lock:
            self.errors.append(dict(time=time.time(), source=source, error=repr(error)))

    def write(self, name, value):
        tmp = self.directory / f'{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp'
        try:
            tmp.write_text(json.dumps(value, ensure_ascii=False, default=_report_json_default), encoding='utf-8')
            self.replace(tmp, self.directory / name)
            return True
        except Exception as exc:
            self.note('write:' + name, exc)
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception as exc:
                self.note('temporary_cleanup', exc)

    def capture(self, image_provider, name):
        try:
            img = image_provider()
            if img is None:
                return False
            img.save(self.directory / name)
            return True
        except Exception as exc:
            self.note('evidence_capture', exc)
            return False

    def event(self, phase, reason):
        with self.lock:
            self.sequence += 1
            self.events.append(dict(sequence=self.sequence, time=time.time(), phase=phase, reason=reason))


class UniqueOwnerMutex:
    """Windows named kernel mutex guaranteeing at most one active input owner per character."""

    def __init__(self, name=DEFAULT_MUTEX_NAME):
        self.name = name
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel.CreateMutexW.restype = wintypes.HANDLE
        self.kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.CreateMutexW(None, True, name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            self.kernel.CloseHandle(self.handle)
            self.handle = None
            raise RuntimeError(f'unique owner already exists ({name}); input prohibited')

    def close(self):
        if self.handle:
            self.kernel.ReleaseMutex(self.handle)
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class NullMutex:
    """No-op lock for offline tests and read-only tools."""

    def close(self):
        pass


class WindowsInputBackend:
    """Thin external-input backend using SendInput (keys) and user32 mouse_event."""

    def __init__(self):
        import lab_driver5 as d
        self._d = d

    def _send_single_vk(self, vk, down):
        vk_int = int(vk)
        scan = 0
        try:
            map_fn = getattr(self._d.u, 'MapVirtualKeyW', None)
            if map_fn is not None:
                scan = int(map_fn(vk_int, 0)) & 0xFF
        except Exception:
            scan = 0
        inp = self._d.INPUT()
        inp.type = 1
        inp.union.ki = self._d.KEYBDINPUT(vk_int, scan, 0 if down else 2, 0, None)
        if self._d.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp)) != 1:
            raise RuntimeError(f'SendInput failed for vk={vk_int:#x} down={down}')

    def send_key(self, vk, down):
        if is_forbidden_chord(vk):
            raise ValueError(f'forbidden key chord: {vk!r}')
        if isinstance(vk, KeyChord):
            if down:
                pressed = []
                try:
                    for mod in vk.modifiers:
                        self._send_single_vk(mod, True)
                        pressed.append(mod)
                    self._send_single_vk(vk.vk, True)
                except Exception:
                    for mod in reversed(pressed):
                        try:
                            self._send_single_vk(mod, False)
                        except Exception:
                            pass
                    raise
            else:
                try:
                    self._send_single_vk(vk.vk, False)
                finally:
                    for mod in reversed(vk.modifiers):
                        try:
                            self._send_single_vk(mod, False)
                        except Exception:
                            pass
            return
        self._send_single_vk(vk, down)

    def move_mouse_rel(self, dx, dy):
        self._d.u.mouse_event(1, int(dx), int(dy), 0, 0)

    def mouse_button(self, button, down):
        flags = {
            ('left', True): 0x0002,
            ('left', False): 0x0004,
            ('right', True): 0x0008,
            ('right', False): 0x0010,
        }
        self._d.u.mouse_event(flags[(button, bool(down))], 0, 0, 0, 0)

    def modifier_held(self):
        return any(
            ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000
            for vk in MODIFIER_KEYS
        )

    def type_text(self, text, *, delay=0.002, hwnd=None):
        self._d.type_text2(text, delay=delay, hwnd=hwnd)


def has_active_or_pending_combat(state):
    """True when player is alive and either in combat, under attack, or mid-cast on a live hostile target.

    Prevents graceful `/stop` from aborting an opening Frostbolt cast right before the projectile
    lands and aggros the mob (HR-005).
    """
    if not state or state.get('dead'):
        return False
    if state.get('combat') or state.get('target_attacking_player'):
        return True
    if (state.get('casting')
            and state.get('target_exists')
            and state.get('target_attackable')
            and not state.get('target_dead')):
        return True
    return False


def compute_xp_gain(before, after):
    """Compute net positive XP delta between two telemetry states, handling level-up xp_max wrap."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return 0
    try:
        before_lvl = int(before.get('level') or 0)
        after_lvl = int(after.get('level') or 0)
        before_xp = int(before.get('xp') or 0)
        after_xp = int(after.get('xp') or 0)
        before_max = int(before.get('xp_max') or 0)
    except (TypeError, ValueError):
        return 0
    if before_lvl > 0 and after_lvl > before_lvl:
        carry = max(0, before_max - before_xp) if before_max > 0 else 0
        return max(0, carry + max(0, after_xp))
    if after_lvl == before_lvl:
        return max(0, after_xp - before_xp)
    return 0


class ControlServer:
    """Local HTTP control surface (/status, /run, /pause, /stop, /force_stop, /logout, /handoff)."""

    def __init__(self, status_fn, command_fn, host='127.0.0.1', port=DEFAULT_OWNER_PORT, handoff_fn=None):
        self._status_fn = status_fn
        self._command_fn = command_fn
        self._handoff_fn = handoff_fn

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                body = json.dumps(status_fn(), ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                cmd = self.path.strip('/')
                if cmd == 'handoff':
                    if handoff_fn is not None:
                        status_code, payload = handoff_fn()
                    else:
                        st = status_fn() if callable(status_fn) else {}
                        sample = st.get('sample') if isinstance(st, dict) else None
                        if not isinstance(sample, dict):
                            status_code = 409
                            payload = dict(
                                ok=False,
                                reason='unsafe_to_handoff',
                                combat=None,
                                casting=None,
                                dead=None,
                            )
                        elif sample.get('combat') or sample.get('casting') or sample.get('dead'):
                            status_code = 409
                            payload = dict(
                                ok=False,
                                reason='unsafe_to_handoff',
                                combat=bool(sample.get('combat')),
                                casting=bool(sample.get('casting')),
                                dead=bool(sample.get('dead')),
                            )
                        else:
                            command_fn('stop')
                            status_code = 200
                            payload = dict(
                                ok=True,
                                terminal_state=TerminalState.HANDOFF_CONFIRMED.value,
                                safe_to_handoff=True,
                                handed_off=True,
                            )
                    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                    self.send_response(int(status_code))
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if cmd not in ('run', 'pause', 'stop', 'force_stop', 'logout'):
                    self.send_error(400)
                    return
                accepted = command_fn(cmd)
                body = json.dumps(
                    dict(accepted=accepted, safe_boundary=True, logout=(cmd == 'logout')),
                    ensure_ascii=False,
                ).encode('utf-8')
                self.send_response(202)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ClientRuntime:
    """Single owner runtime unifying telemetry, guarded input, attacker tracking, and persistence."""

    def __init__(self, *, run_name, run_dir, telemetry, input_backend,
                 mutex=None, status_dir=None, port=None,
                 clock=time.monotonic, sleep=time.sleep,
                 allow_live_window_ops=False, hwnd=0,
                 auto_dismiss_ui=False,
                 restore_foreground=False,
                 restore_foreground_fn=None):
        self.run_name = run_name
        self.io = OwnerIO(run_dir)
        self.status_io = OwnerIO(status_dir) if status_dir else None
        self.telemetry = telemetry
        self.input_backend = input_backend
        self.mutex = mutex if mutex is not None else NullMutex()
        self.clock = clock
        self.sleep = sleep
        self.allow_live_window_ops = allow_live_window_ops
        self.hwnd = hwnd
        self.restore_foreground = bool(restore_foreground)
        self._restore_foreground_fn = restore_foreground_fn
        self._last_fg_restore_mono = -1e9
        self._fg_restore_fail_streak = 0
        self._fg_restore_fail_cooldown_until = -1e9
        self._in_capture_recovery = False

        self.started = clock()
        self.started_wall = time.time()
        self._state_lock = threading.RLock()
        self.command = 'run'
        self.handed_off = False
        self.phase_name = 'initial'
        self.phase_at = self.started
        self.phase_seconds = {}
        self.last_persist = 0.0

        self.attackers = {}
        self._recently_killed = {}
        self._ignored_attacker_serial = None
        self.observed_max_power = 0
        self.deaths = 0
        self.was_dead = None
        self.auto_dismiss_ui = bool(auto_dismiss_ui)
        self._last_ui_dismiss_mono = -1e9
        self._in_ui_dismiss = False
        self.last_gain = None
        self._live_metrics_lock = threading.RLock()
        self._live_metrics = dict(
            kills_with_xp=0,
            fights=0,
            xp_total_gain=0,
            retreats=0,
            laps=0,
            wand_finisher_attempts=0,
            wand_finisher_kills=0,
        )
        self._xp_last_obs = None
        self._xp_last_gain_obs = None
        self._observed_xp_total_gain = 0
        self.alerts = []
        self.errors = []
        self.report = dict(
            run=run_name,
            pid=os.getpid(),
            phase=self.phase_name,
            started_wall=self.started_wall,
            alerts=self.alerts,
            errors=self.errors,
            deaths=0,
        )
        self.server = None
        if port is not None:
            self.server = ControlServer(
                self.status,
                self._set_command,
                port=port,
                handoff_fn=self.request_handoff,
            )
        if allow_live_window_ops:
            try:
                from .turning import build_runtime_mouse_ops, get_active_turn_controller
                ops = build_runtime_mouse_ops(self)
                if ops is not None:
                    get_active_turn_controller().attach_mouse_ops(ops)
            except Exception:
                pass

    @classmethod
    def live(cls, *, run_prefix='wowclient', base_dir=None,
             expected_player_guid=PLAYER_GUID_PROBEHUMAN,
             port=DEFAULT_OWNER_PORT, mutex_name=DEFAULT_MUTEX_NAME,
             restore_foreground=False):
        """Construct a live Session-1 owner attached to the active WoW 3.3.5a client."""
        import win32process
        import lab_driver5 as d
        from client_capture import grab_desktop, grab_desktop_roi

        root = Path(__file__).resolve().parents[2]
        cache_dir = Path(base_dir) if base_dir else (root / '.cache' / 'desktop-check')
        run_name = f'{run_prefix}_{time.time_ns()}'
        run_dir = cache_dir / run_name
        mutex = UniqueOwnerMutex(mutex_name)
        try:
            hwnd = d.game_window()
            if not hwnd:
                raise RuntimeError('game window not found')
            if restore_foreground:
                d.restore_foreground(hwnd)
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            io_holder = []

            def save_failure(count, meta, before_img, failed_img):
                if count <= 3 and io_holder:
                    owner_io = io_holder[0]
                    tag = f'capture_failure_{count}'
                    owner_io.write(tag + '.json', meta)
                    if before_img is not None:
                        owner_io.capture(lambda: before_img, tag + '_before.png')
                    if failed_img is not None:
                        owner_io.capture(lambda: failed_img, tag + '_failed.png')

            input_backend = WindowsInputBackend()

            def dodge_cursor_occlusion(_attempt):
                if check_display_ready(hwnd, pid)['ready'] and not input_backend.modifier_held():
                    input_backend.move_mouse_rel(0, -180)
                    time.sleep(0.05)

            telemetry = TelemetryReader(
                capture=grab_desktop,
                roi_capture=lambda: grab_desktop_roi(*DEFAULT_TELEMETRY_ROI),
                display_check=lambda: check_display_ready(hwnd, pid),
                decode_fn=decode_live_frame,
                roi_decode_fn=decode_live_roi_frame,
                frame_guard=FrameGuard(),
                expected_player_guid=expected_player_guid,
                on_failure=save_failure,
                decode_retries=2,
                on_decode_retry=dodge_cursor_occlusion,
            )
            runtime = cls(
                run_name=run_name,
                run_dir=run_dir,
                telemetry=telemetry,
                input_backend=input_backend,
                mutex=mutex,
                status_dir=cache_dir,
                port=port,
                allow_live_window_ops=True,
                hwnd=hwnd,
                auto_dismiss_ui=True,
                restore_foreground=bool(restore_foreground),
                restore_foreground_fn=(lambda: d.restore_foreground(hwnd)) if restore_foreground else None,
            )
            io_holder.append(runtime.io)
            return runtime
        except Exception:
            mutex.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def _set_command(self, cmd):
        with self._state_lock:
            if self.command == 'force_stop':
                return self.command
            if self.command == 'stop' and cmd != 'force_stop':
                return self.command
            self.command = cmd
            return self.command

    def request_handoff(self):
        """HR-036 guarded handoff: refuse while combat/casting/dead; otherwise confirm handoff and stop."""
        with self._state_lock:
            sample = self.latest
            if not isinstance(sample, dict):
                return 409, dict(
                    ok=False,
                    reason='unsafe_to_handoff',
                    combat=None,
                    casting=None,
                    dead=None,
                )
            combat = bool(sample.get('combat'))
            casting = bool(sample.get('casting'))
            dead = bool(sample.get('dead'))
            if combat or casting or dead:
                return 409, dict(
                    ok=False,
                    reason='unsafe_to_handoff',
                    combat=combat,
                    casting=casting,
                    dead=dead,
                )
            self.handed_off = True
            self._set_command('stop')
            self.report['handed_off'] = True
            self.report['terminal_state'] = TerminalState.HANDOFF_CONFIRMED.value
        try:
            self.release_all_keys()
        except Exception:
            pass
        return 200, dict(
            ok=True,
            terminal_state=TerminalState.HANDOFF_CONFIRMED.value,
            safe_to_handoff=True,
            handed_off=True,
        )

    @property
    def running(self):
        return self.command == 'run'

    @property
    def running_for_combat(self):
        """Stay True during graceful `/stop` while in combat OR mid-opener cast so current mob is finished cleanly.

        Only `/force_stop`, `/pause`, or death aborts an active fight mid-cast.
        """
        if self.command == 'run':
            return True
        if self.command == 'stop':
            return has_active_or_pending_combat(self.latest)
        return False

    def has_active_or_pending_combat(self, state=None):
        """True when player is alive and in combat, under attack, or mid-cast on a live hostile target."""
        sample = self.latest if state is None else state
        return has_active_or_pending_combat(sample)

    @property
    def latest(self):
        return self.telemetry.latest

    @property
    def last_image(self):
        return self.telemetry.last_image

    def phase(self, name):
        now = self.clock()
        self.phase_seconds[self.phase_name] = self.phase_seconds.get(self.phase_name, 0.0) + (now - self.phase_at)
        self.phase_name = name
        self.phase_at = now
        self.report['phase'] = name
        self.io.event(name, 'transition')

    def maybe_restore_foreground(self, disp=None, *, force=False, max_attempts=1):
        """Restore Wow.exe to foreground when an external popup steals focus.

        When `force=True` (e.g. first focus-steal during active `read()`), bypasses the 1.5s
        normal throttle for immediate 0ms recovery while enforcing a bounded failure cooldown
        and <= 2.5s retry budget so we never infinite-loop if the user holds focus away.
        """
        if not (self.restore_foreground and callable(self._restore_foreground_fn)):
            return False
        if self.handed_off or self.command == 'force_stop':
            return False
        now = self.clock()
        if force:
            if now < self._fg_restore_fail_cooldown_until:
                return False
        else:
            if (now - self._last_fg_restore_mono) < 1.5:
                return False
        info = disp if isinstance(disp, dict) else self.telemetry.display_check()
        if info.get('ready'):
            self._fg_restore_fail_streak = 0
            self._fg_restore_fail_cooldown_until = -1e9
            return True
        game = info.get('game') if isinstance(info.get('game'), dict) else {}
        if game and (not game.get('visible', True) or game.get('iconic', False)):
            return False

        fg = info.get('foreground') if isinstance(info.get('foreground'), dict) else {}
        hits = info.get('hits') if isinstance(info.get('hits'), list) else []
        game_hwnd = game.get('hwnd')
        game_pid = game.get('pid')
        fg_hwnd = fg.get('hwnd')
        fg_cls = fg.get('cls')
        fg_visible = fg.get('visible')
        all_hits_game = bool(
            hits
            and game_pid is not None
            and all(isinstance(h, dict) and h.get('pid') == game_pid for h in hits)
        )
        ghost_fg = bool(
            fg
            and game_hwnd is not None
            and fg_hwnd != game_hwnd
            and fg_visible is False
            and all_hits_game
        )

        attempts_limit = max(1, min(int(max_attempts), 3))
        t0 = now
        deadline = t0 + 2.5
        sleep_schedule = (0.06, 0.09, 0.12)

        for attempt in range(1, attempts_limit + 1):
            if self.handed_off or self.command == 'force_stop':
                break
            cur_now = self.clock()
            if attempt > 1 and cur_now >= deadline:
                break
            self._last_fg_restore_mono = cur_now
            try:
                self._restore_foreground_fn()
            except Exception:
                pass
            wait_s = sleep_schedule[min(attempt - 1, len(sleep_schedule) - 1)]
            remaining = deadline - self.clock()
            if remaining > 0.0:
                self.sleep(min(wait_s, remaining))
            try:
                rechk = self.telemetry.display_check()
            except Exception:
                rechk = {}
            if isinstance(rechk, dict) and rechk.get('ready'):
                self._fg_restore_fail_streak = 0
                self._fg_restore_fail_cooldown_until = -1e9
                elapsed_ms = round(max(0.0, (self.clock() - t0) * 1000.0), 1)
                self.report.setdefault('alerts', []).append(
                    dict(
                        kind='foreground_auto_restored',
                        fg_cls=fg_cls,
                        fg_visible=fg_visible,
                        ghost_fg=ghost_fg,
                        attempts=attempt,
                        elapsed_ms=elapsed_ms,
                        in_combat=bool(has_active_or_pending_combat(self.latest)),
                        at=round(self.clock() - self.started, 2),
                    )
                )
                return True
            rechk_game = (
                rechk.get('game')
                if isinstance(rechk, dict) and isinstance(rechk.get('game'), dict)
                else {}
            )
            if rechk_game and (not rechk_game.get('visible', True) or rechk_game.get('iconic', False)):
                break

        self._fg_restore_fail_streak += 1
        self._fg_restore_fail_cooldown_until = self.clock() + min(2.0, 0.75 * self._fg_restore_fail_streak)
        return False

    def can_send_input(self, *, require_fresh=True):
        if self.handed_off or self.command == 'force_stop':
            return False
        if self.command == 'stop':
            latest = self.latest
            if not (latest and not latest.get('dead') and latest.get('combat')):
                return False
        disp = self.telemetry.display_check()
        if not disp['ready']:
            if not self.maybe_restore_foreground(disp):
                return False
        if require_fresh and not self.telemetry.is_fresh():
            return False
        return True

    def _telemetry_read_once(self, *, use_roi=False, defer_failure=False):
        want_roi = bool(use_roi and getattr(self.telemetry, 'roi_capture', None) is not None)
        can_defer = bool(defer_failure and hasattr(self.telemetry, 'commit_deferred_failure'))
        if want_roi and can_defer:
            return self.telemetry.read(use_roi=True, defer_failure=True)
        if want_roi:
            return self.telemetry.read(use_roi=True)
        if can_defer:
            return self.telemetry.read(defer_failure=True)
        return self.telemetry.read()

    def _commit_deferred_telemetry_failure(self):
        commit_fn = getattr(self.telemetry, 'commit_deferred_failure', None)
        if callable(commit_fn):
            try:
                commit_fn()
            except Exception:
                pass

    def _clear_deferred_telemetry_failure(self):
        clear_fn = getattr(self.telemetry, 'clear_deferred_failure', None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass

    def _reprime_telemetry_frame(self, *, use_roi=False, deadline, max_advancing_polls=12):
        """Re-prime FrameGuard with advancing frames after foreground restore or transient blip."""
        polls = 0
        while (not self.handed_off
               and self.command != 'force_stop'
               and polls < max_advancing_polls
               and self.clock() < deadline):
            polls += 1
            try:
                return self._telemetry_read_once(use_roi=use_roi, defer_failure=True)
            except RuntimeError as sub_exc:
                if str(sub_exc) == 'waiting for advancing game frames':
                    rem = deadline - self.clock()
                    if rem <= 0.0:
                        return None
                    self.sleep(min(0.04, rem))
                    continue
                return None
            except ValueError:
                return None
        return None

    def read(self, *, allow_ui_open=False, retry_decode_s=0.0, use_roi=False):
        """Read one validated advancing frame and update attacker/death trackers.

        HR-041 Layer 1: transparently recovers transient external-popup foreground steals
        (including invisible/ghost windows like WindowsTerminal/OpenConsole) and single-frame
        strip-occlusion blips without raising `RuntimeError('capture interrupted')` mid-combat.
        """
        deadline = self.clock() + retry_decode_s
        while True:
            can_recover = (
                self.restore_foreground
                and not self.handed_off
                and self.command != 'force_stop'
                and not self._in_capture_recovery
            )
            try:
                state = self._telemetry_read_once(use_roi=use_roi, defer_failure=can_recover)
                break
            except ValueError:
                if self.clock() >= deadline:
                    raise
                self.sleep(0.04)
            except RuntimeError as exc:
                msg = str(exc)
                if not (can_recover and msg in ('capture interrupted', 'waiting for advancing game frames')):
                    self._commit_deferred_telemetry_failure()
                    raise
                self._in_capture_recovery = True
                recovered_state = None
                try:
                    rec_deadline = self.clock() + 2.5
                    disp = self.telemetry.display_check()
                    disp_ready = bool(isinstance(disp, dict) and disp.get('ready'))
                    if not disp_ready:
                        if self.restore_foreground and self.maybe_restore_foreground(
                            disp, force=True, max_attempts=3
                        ):
                            recovered_state = self._reprime_telemetry_frame(
                                use_roi=use_roi,
                                deadline=rec_deadline,
                                max_advancing_polls=12,
                            )
                    elif msg == 'capture interrupted':
                        cause = exc.__cause__
                        is_identity_error = bool(
                            cause is not None and 'unexpected player identity' in str(cause)
                        )
                        if not is_identity_error:
                            mod_held_fn = getattr(self.input_backend, 'modifier_held', None)
                            mod_held = bool(mod_held_fn()) if callable(mod_held_fn) else False
                            if not mod_held:
                                move_rel_fn = getattr(self.input_backend, 'move_mouse_rel', None)
                                if callable(move_rel_fn):
                                    try:
                                        move_rel_fn(0, 180)
                                    except Exception:
                                        pass
                                rem = rec_deadline - self.clock()
                                if rem > 0.0:
                                    self.sleep(min(0.05, rem))
                                recovered_state = self._reprime_telemetry_frame(
                                    use_roi=use_roi,
                                    deadline=min(rec_deadline, self.clock() + 0.8),
                                    max_advancing_polls=6,
                                )
                    elif msg == 'waiting for advancing game frames' and self.latest is not None:
                        rem = rec_deadline - self.clock()
                        if rem > 0.0:
                            self.sleep(min(0.04, rem))
                        recovered_state = self._reprime_telemetry_frame(
                            use_roi=use_roi,
                            deadline=min(rec_deadline, self.clock() + 0.4),
                            max_advancing_polls=4,
                        )
                finally:
                    self._in_capture_recovery = False
                if recovered_state is not None:
                    self._clear_deferred_telemetry_failure()
                    state = recovered_state
                    break
                self._commit_deferred_telemetry_failure()
                raise

        if state.get('power', 0) > self.observed_max_power:
            self.observed_max_power = int(state['power'])
        self._observe_xp_state(state)
        t_guid = state.get('target_guid', ZERO_GUID)
        if t_guid and t_guid != ZERO_GUID and state.get('target_dead'):
            if t_guid in self.attackers or t_guid not in self._recently_killed:
                self.remove_attacker(t_guid)
        att_serial = state.get('attacker_serial')
        if att_serial and state.get('combat') and att_serial != self._ignored_attacker_serial:
            age_ms = (state['game_ms'] - state.get('attacker_at', 0)) % (1 << 32)
            att_guid = state.get('attacker_guid', ZERO_GUID)
            if age_ms < 2200 and att_guid != ZERO_GUID and att_guid not in self.recently_killed_guids():
                self.attackers[att_guid] = self.clock()
        if self.was_dead is not None and state.get('dead') and not self.was_dead:
            self.deaths += 1
            self.report['deaths'] = self.deaths
        self.was_dead = bool(state.get('dead'))

        if not (allow_ui_open or self.handed_off) and (state.get('chat_open') or state.get('game_menu')):
            # HR-011: auto-dismiss accidental chat_open / game_menu (ESC -> Enter fallback)
            # instead of immediately killing the leveling session; emit explicit alert if stuck.
            if self.auto_dismiss_ui and not self._in_ui_dismiss and (self.clock() - self._last_ui_dismiss_mono) >= 1.0:
                self._in_ui_dismiss = True
                self._last_ui_dismiss_mono = self.clock()
                try:
                    dismiss_keys = (VK_ESCAPE, VK_RETURN) if state.get('chat_open') else (VK_ESCAPE,)
                    recovered = False
                    for vk in dismiss_keys:
                        self.send_key(vk, True)
                        self.sleep(0.05)
                        self.send_key(vk, False)
                        self.sleep(0.15)
                        state = self.read(allow_ui_open=True, retry_decode_s=retry_decode_s, use_roi=use_roi)
                        if not state.get('chat_open') and not state.get('game_menu'):
                            recovered = True
                            break
                    if recovered:
                        self.report.setdefault('alerts', []).append(
                            dict(kind='ui_auto_dismissed', at=round(self.clock() - self.started, 2))
                        )
                        return state
                    self.report.setdefault('alerts', []).append(
                        dict(
                            kind='ui_open_stuck',
                            chat_open=bool(state.get('chat_open')),
                            game_menu=bool(state.get('game_menu')),
                            at=round(self.clock() - self.started, 2),
                        )
                    )
                finally:
                    self._in_ui_dismiss = False
            raise RuntimeError('focus')
        return state

    def read_fast(self, *, allow_ui_open=False, retry_decode_s=0.0):
        """Read one validated frame via fast 1920x48 ROI strip capture (falls back to full screen)."""
        return self.read(allow_ui_open=allow_ui_open, retry_decode_s=retry_decode_s, use_roi=True)

    def wait_ready(self, *, count=2, timeout=3.5, allow_ui_open=False, running=None):
        """Prime FrameGuard on a fresh runtime (or return immediately if already fresh).

        If a prior UI interaction left the WoW cursor parked on the TOP telemetry strips
        (`capture interrupted`), nudges the cursor downward off the strips once so reading
        recovers. NEVER blindly taps VK_ESCAPE here — that opens the Options menu mid-combat
        when no dialog is open!
        """
        if self.telemetry.is_fresh():
            return self.read(allow_ui_open=allow_ui_open)
        nudged = [False]

        def read_with_strip_recovery():
            try:
                return self.read(allow_ui_open=allow_ui_open)
            except RuntimeError as exc:
                if str(exc) == 'capture interrupted':
                    disp = self.telemetry.display_check()
                    if not disp['ready']:
                        if self.maybe_restore_foreground(disp, force=True, max_attempts=3):
                            return self.read(allow_ui_open=allow_ui_open)
                    elif not nudged[0]:
                        nudged[0] = True
                        self.input_backend.move_mouse_rel(0, 220)
                        self.sleep(0.08)
                        return self.read(allow_ui_open=allow_ui_open)
                raise

        frames, err = wait_advancing_frames(
            read_with_strip_recovery,
            count=count,
            timeout=timeout,
            running=running or (lambda: self.running),
            clock=self.clock,
            sleep=self.sleep,
        )
        if err is not None or not frames:
            raise RuntimeError('world_frame_unavailable_' + (err or 'empty'))
        return frames[-1]

    def active_attackers(self, state=None, primary_guid=None, window_s=6.0):
        """Return set of active engaged hostile GUIDs within `window_s`."""
        now = self.clock()
        active = {
            g for g, seen_at in self.attackers.items()
            if g and g != ZERO_GUID and (now - seen_at) < window_s
        }
        if state is not None and state.get('combat'):
            att_g = state.get('attacker_guid', ZERO_GUID)
            if att_g and att_g != ZERO_GUID and state.get('attacker_serial'):
                age_ms = (state['game_ms'] - state.get('attacker_at', 0)) % (1 << 32)
                if age_ms < 2200 and state.get('attacker_serial') != self._ignored_attacker_serial:
                    active.add(att_g)
            t_guid = state.get('target_guid', ZERO_GUID)
            if t_guid and t_guid != ZERO_GUID and state.get('target_dead'):
                active.discard(t_guid)
            if (primary_guid and primary_guid != ZERO_GUID
                    and not (t_guid == primary_guid and state.get('target_dead'))):
                if t_guid == primary_guid and state.get('target_attackable'):
                    active.add(primary_guid)
        elif primary_guid and primary_guid != ZERO_GUID and active:
            active.add(primary_guid)
        killed = self.recently_killed_guids()
        if killed:
            active -= killed
        return active

    def attacker_count(self, state=None, primary_guid=None, window_s=6.0):
        """Return total count of active engaged mobs (primary + recent ADDs)."""
        return len(self.active_attackers(state=state, primary_guid=primary_guid, window_s=window_s))

    def remove_attacker(self, guid):
        """Remove a killed/cleared GUID from the active attacker tracker and record it as recently killed."""
        if guid and guid != ZERO_GUID:
            self.attackers.pop(guid, None)
            now = self.clock()
            self._recently_killed[guid] = now
            # Prune stale killed records older than 50s (covers long disease/bleed DoTs).
            stale = [g for g, ts in self._recently_killed.items() if (now - ts) > 50.0]
            for g in stale:
                self._recently_killed.pop(g, None)

    def recently_killed_guids(self, window_s=45.0):
        """Return frozenset of GUIDs explicitly removed/killed within `window_s`."""
        now = self.clock()
        return frozenset(
            g for g, ts in self._recently_killed.items()
            if g and g != ZERO_GUID and (now - ts) <= window_s
        )

    def multiple_attackers(self, state, guid, window_s=6.0):
        now = self.clock()
        killed = self.recently_killed_guids()
        dead_target = (
            state.get('target_guid', ZERO_GUID)
            if isinstance(state, dict) and state.get('target_dead')
            else ZERO_GUID
        )
        return any(
            other != guid
            and other != dead_target
            and other not in killed
            and (now - seen_at) < window_s
            for other, seen_at in self.attackers.items()
        )

    def clear_attackers(self):
        self.attackers.clear()
        latest = self.latest
        if latest and latest.get('attacker_serial'):
            self._ignored_attacker_serial = latest.get('attacker_serial')

    def send_key(self, vk, down, *, require_fresh=True):
        if is_forbidden_chord(vk):
            raise ValueError(f'forbidden key chord: {vk!r}')
        if down and not self.can_send_input(require_fresh=require_fresh):
            raise RuntimeError('input prohibited without fresh foreground observation')
        if isinstance(vk, KeyChord):
            if down:
                pressed = []
                try:
                    for mod in vk.modifiers:
                        self.input_backend.send_key(mod, True)
                        pressed.append(mod)
                    self.input_backend.send_key(vk.vk, True)
                except Exception:
                    for mod in reversed(pressed):
                        try:
                            self.input_backend.send_key(mod, False)
                        except Exception:
                            pass
                    raise
            else:
                try:
                    self.input_backend.send_key(vk.vk, False)
                finally:
                    for mod in reversed(vk.modifiers):
                        try:
                            self.input_backend.send_key(mod, False)
                        except Exception:
                            pass
            return
        self.input_backend.send_key(vk, down)

    def tap_key(self, vk, duration=0.065, *, require_fresh=True):
        with TimedKey(lambda d: self.send_key(vk, d, require_fresh=require_fresh), duration):
            self.sleep(duration)

    def type_text(self, text, *, delay=0.002, require_fresh=True):
        if not self.can_send_input(require_fresh=require_fresh):
            raise RuntimeError('text input prohibited without fresh foreground observation')
        self.input_backend.type_text(text, delay=delay, hwnd=self.hwnd)

    def hold_key(self, vk, duration, *, poll_s=0.045, allow_ui_open=False):
        with TimedKey(lambda d: self.send_key(vk, d), duration) as lease:
            while not lease.expired.wait(poll_s):
                self.read(allow_ui_open=allow_ui_open)

    def move_mouse_rel(self, dx, dy, *, require_fresh=True):
        if not self.can_send_input(require_fresh=require_fresh):
            raise RuntimeError('mouse input prohibited without fresh foreground observation')
        self.input_backend.move_mouse_rel(dx, dy)

    def click_mouse(self, button='left', *, shift=False, hold_s=0.05):
        if not self.can_send_input():
            raise RuntimeError('mouse click prohibited without fresh foreground observation')
        if shift:
            self.send_key(0x10, True)
        try:
            self.input_backend.mouse_button(button, True)
            try:
                self.sleep(hold_s)
            finally:
                self.input_backend.mouse_button(button, False)
        finally:
            if shift:
                self.send_key(0x10, False)

    def release_all_keys(self):
        for vk in MOVEMENT_KEYS + (VK_SHIFT, VK_CONTROL, VK_MENU):
            try:
                self.input_backend.send_key(vk, False)
            except Exception:
                pass
        if getattr(self, '_rmb_held_by_turn', False) and hasattr(self.input_backend, 'mouse_button'):
            try:
                self.input_backend.mouse_button('right', False)
            except Exception:
                pass
            self._rmb_held_by_turn = False

    def _observe_xp_state(self, state):
        if not isinstance(state, dict):
            return
        try:
            lvl = int(state.get('level') or 0)
            xp = int(state.get('xp') or 0)
            xp_max = int(state.get('xp_max') or 0)
        except (TypeError, ValueError):
            return
        if lvl <= 0 or xp_max <= 0 or xp < 0:
            return
        with self._live_metrics_lock:
            prev = self._xp_last_obs
            if prev is None:
                self._xp_last_obs = (lvl, xp, xp_max)
                if self._xp_last_gain_obs is None:
                    self._xp_last_gain_obs = (lvl, xp, xp_max)
                return
            prev_lvl, prev_xp, prev_max = prev
            if lvl == prev_lvl:
                if xp > prev_xp:
                    self._observed_xp_total_gain += (xp - prev_xp)
                    self._xp_last_obs = (lvl, xp, xp_max)
            elif lvl > prev_lvl:
                carry = max(0, prev_max - prev_xp) if prev_max > 0 else 0
                self._observed_xp_total_gain += max(0, carry + xp)
                self._xp_last_obs = (lvl, xp, xp_max)

    def record_gain(self, xp=None, *, guid=None, at=None, before=None, after=None, count_kill=True):
        """Record an XP gain event and update real-time kill/XP counters for /status."""
        if before is not None:
            with self._live_metrics_lock:
                if self._xp_last_obs is None:
                    self._observe_xp_state(before)
        if xp is None:
            if before is not None and after is not None:
                xp_delta = compute_xp_gain(before, after)
            elif after is not None:
                with self._live_metrics_lock:
                    prev = self._xp_last_gain_obs or self._xp_last_obs
                if prev is not None:
                    prev_state = dict(level=prev[0], xp=prev[1], xp_max=prev[2])
                    xp_delta = compute_xp_gain(prev_state, after)
                else:
                    xp_delta = 0
            else:
                xp_delta = 0
        else:
            try:
                xp_delta = max(0, int(xp))
            except (TypeError, ValueError):
                xp_delta = 0

        if after is not None:
            self._observe_xp_state(after)

        if xp_delta <= 0:
            return None

        entry = dict(
            at=time.time() if at is None else at,
            xp=xp_delta,
            guid=guid,
        )
        with self._live_metrics_lock:
            self.last_gain = entry
            self._live_metrics['xp_total_gain'] += xp_delta
            if count_kill:
                self._live_metrics['kills_with_xp'] += 1
            if isinstance(after, dict):
                try:
                    a_lvl = int(after.get('level') or 0)
                    a_xp = int(after.get('xp') or 0)
                    a_max = int(after.get('xp_max') or 0)
                except (TypeError, ValueError):
                    a_lvl, a_xp, a_max = 0, 0, 0
                if a_lvl > 0 and a_max > 0 and a_xp >= 0:
                    self._xp_last_gain_obs = (a_lvl, a_xp, a_max)
            elif self._xp_last_obs is not None:
                self._xp_last_gain_obs = self._xp_last_obs
        return entry

    def record_live_metrics(self, *, fights=0, retreats=0, laps=0,
                            wand_finisher_attempts=0, wand_finisher_kills=0,
                            kills_with_xp=0, xp_total_gain=0):
        """Increment real-time patrol/combat counters exposed by /status (zero IO overhead)."""
        deltas = (
            ('fights', fights),
            ('retreats', retreats),
            ('laps', laps),
            ('wand_finisher_attempts', wand_finisher_attempts),
            ('wand_finisher_kills', wand_finisher_kills),
            ('kills_with_xp', kills_with_xp),
            ('xp_total_gain', xp_total_gain),
        )
        with self._live_metrics_lock:
            for key, delta in deltas:
                if delta:
                    val = int(delta)
                    if val > 0:
                        self._live_metrics[key] += val

    def live_metrics(self, *, now=None):
        """Return lightweight real-time leveling metrics snapshot for /status (zero IO)."""
        ts = self.clock() if now is None else now
        elapsed = max(0.0, float(ts - self.started))
        with self._live_metrics_lock:
            kills_with_xp = int(self._live_metrics['kills_with_xp'])
            fights = int(self._live_metrics['fights'])
            xp_total_gain = int(max(self._live_metrics['xp_total_gain'], self._observed_xp_total_gain))
            retreats = int(self._live_metrics['retreats'])
            laps = int(self._live_metrics['laps'])
            wand_finisher_attempts = int(self._live_metrics['wand_finisher_attempts'])
            wand_finisher_kills = int(self._live_metrics['wand_finisher_kills'])
        kpm = round(kills_with_xp / (elapsed / 60.0), 3) if elapsed > 0.0 else 0.0
        xp_per_hour = round(xp_total_gain / (elapsed / 3600.0), 1) if elapsed > 0.0 else 0.0
        return dict(
            kills_with_xp=kills_with_xp,
            fights=fights,
            elapsed_s=round(elapsed, 2),
            kpm=kpm,
            xp_total_gain=xp_total_gain,
            xp_per_hour=xp_per_hour,
            retreats=retreats,
            laps=laps,
            wand_finisher_attempts=wand_finisher_attempts,
            wand_finisher_kills=wand_finisher_kills,
        )

    def alert(self, message):
        """Record an operator-visible alert exposed immediately via `/status.alerts` and `report.json`."""
        text = str(message)
        with self._state_lock:
            self.alerts.append(text)
            if len(self.alerts) > 100:
                del self.alerts[:-100]
        return text

    def status(self):
        now = self.clock()
        durations = dict(self.phase_seconds)
        durations[self.phase_name] = durations.get(self.phase_name, 0.0) + (now - self.phase_at)
        with self._state_lock:
            handed_off = bool(self.handed_off)
            command = self.command
        sample = self.latest
        changed = self.telemetry.frame_guard.changed
        sample_safe = bool(
            sample
            and not sample.get('combat')
            and not sample.get('casting')
            and not sample.get('dead')
        )
        telemetry_fresh_for_handoff = (
            handed_off
            or changed is None
            or (now - changed) < 1.5
        )
        return dict(
            run=self.run_name,
            pid=os.getpid(),
            process='stopped' if self.phase_name == 'released' else 'running',
            heartbeat=time.time(),
            phase=self.phase_name,
            command=command,
            sample=sample,
            observation_age=(now - self.telemetry.observed_at) if self.telemetry.observed_at else None,
            telemetry_progress_age=(now - changed) if changed is not None else None,
            elapsed=now - self.started,
            phase_seconds=durations,
            last_gain=self.last_gain,
            deaths=self.deaths,
            capture_failures=self.telemetry.failure_count,
            alerts=self.alerts[-10:],
            io_errors=list(self.io.errors),
            handed_off=handed_off,
            safe_to_handoff=bool(sample_safe and telemetry_fresh_for_handoff),
            report=str(self.io.directory / 'report.json'),
            live_metrics=self.live_metrics(now=now),
        )

    def persist(self, force=False):
        now = self.clock()
        if not force and (now - self.last_persist) < 2.0:
            return
        self.report['phase_seconds'] = dict(self.phase_seconds)
        self.report['final'] = self.latest
        self.io.write('report.json', self.report)
        if self.status_io is not None:
            self.status_io.write('wowclient_current.json', self.status())
        self.last_persist = now

    def close(self):
        self.release_all_keys()
        self.phase('released')
        self.persist(force=True)
        if self.server is not None:
            try:
                self.server.close()
            except Exception:
                pass
            self.server = None
        self.mutex.close()
