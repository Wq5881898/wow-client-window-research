"""Read-only telemetry capture, display/session gating, and world state classification.

Wraps the verified pixel decoder (`client_live_state`), advancing-frame gate
(`client_frame_guard.FrameGuard`), desktop BitBlt capture (`client_capture`),
and Windows interactive desktop/occlusion checks without sending any game input.
"""
import ctypes
from ctypes import wintypes
import time

from client_frame_guard import FrameGuard
from client_live_state import assert_real_frame, decode

from .constants import (
    DEFAULT_TELEMETRY_ROWS,
    PLAYER_GUID_PROBEHUMAN,
)


def session_desktop_state():
    """Query whether the current process is attached to the local default interactive desktop."""
    import win32ts

    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]

    fields = {}
    for key, query in (
        ('connect_state', win32ts.WTSConnectState),
        ('protocol', win32ts.WTSClientProtocolType),
    ):
        try:
            fields[key] = win32ts.WTSQuerySessionInformation(0, win32ts.WTS_CURRENT_SESSION, query)
        except Exception:
            fields[key] = None

    desktop = user32.OpenInputDesktop(0, False, 1)
    fields['input_desktop'] = 'unavailable'
    if desktop:
        try:
            name = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            if user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)):
                fields['input_desktop'] = 'default' if name.value.casefold() == 'default' else 'non_default'
        finally:
            user32.CloseDesktop(desktop)
    return fields


def is_interactive_desktop_ready(desktop=None):
    """True only on the local, active, non-RDP Default desktop."""
    info = session_desktop_state() if desktop is None else desktop
    return (info.get('input_desktop'), info.get('connect_state'), info.get('protocol')) == ('default', 0, 0)


def check_display_ready(hwnd, pid=None, expected_rect=(0, 0, 1920, 1080),
                        probe_points=((960, 540), (27, 667), (1720, 667))):
    """Verify foreground ownership, full geometry, and zero occlusion at screen + telemetry points."""
    import win32gui
    import win32process

    def describe(handle):
        try:
            return dict(
                hwnd=handle,
                pid=win32process.GetWindowThreadProcessId(handle)[1],
                cls=win32gui.GetClassName(handle),
                visible=bool(win32gui.IsWindowVisible(handle)),
                iconic=bool(win32gui.IsIconic(handle)),
                rect=win32gui.GetWindowRect(handle),
            )
        except Exception:
            return dict(hwnd=handle)

    fg = win32gui.GetForegroundWindow()
    game = describe(hwnd)
    game_pid = game.get('pid') if pid is None else pid
    hits = [
        describe(win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2))
        for point in probe_points
    ]
    ready = bool(
        hwnd
        and fg == hwnd
        and game.get('visible')
        and not game.get('iconic')
        and (expected_rect is None or game.get('rect') == expected_rect)
        and game_pid is not None
        and all(hit.get('pid') == game_pid for hit in hits)
    )
    return dict(ready=ready, foreground=describe(fg), game=game, hits=hits)


DEFAULT_TELEMETRY_ROI = (0, 18, 1920, 48)
LEGACY_TELEMETRY_ROI = (0, 646, 1920, 48)


def decode_live_frame(image, rows=DEFAULT_TELEMETRY_ROWS):
    """Decode telemetry strip using fast known rows first, falling back to full-frame search."""
    if image.size == (1920, 1080) and rows is not None:
        try:
            return decode(image, rows=rows)
        except ValueError:
            pass
    return decode(image)


def decode_live_roi_frame(image):
    """Decode telemetry strip from a cropped ROI image (e.g. 1920x48 around y=646..694).

    The 7-unit telemetry strip renders ~9px tall at 1080p, so a stride-4 coarse sweep
    checks at most 12 rows (<0.5ms) before falling back to a full ROI row scan.
    """
    h = image.height
    if h <= 0:
        raise ValueError('empty ROI image')
    try:
        return decode(image, rows=range(2, h, 4))
    except ValueError:
        return decode(image, rows=range(0, h))


def classify_world_state(state):
    """Classify a validated world telemetry frame into an unambiguous phase label.

    Explicitly separates a released ghost (dead + corpse_exists) from an
    unreleased dead body so callers never repeat 'Release Spirit' after release.
    """
    if state is None:
        return 'no_telemetry'
    if state.get('dead'):
        if state.get('corpse_exists'):
            return 'ghost_with_corpse'
        return 'dead_unreleased'
    if state.get('combat'):
        return 'alive_in_combat'
    if state.get('speed'):
        return 'alive_moving'
    return 'alive_idle'


def frames_advance(previous, current):
    """True when (sequence, game_ms) strictly advances without replay or wrap-around error."""
    if previous is None or current is None:
        return False
    return FrameGuard.advances(
        (previous['sequence'], previous['game_ms']),
        (current['sequence'], current['game_ms']),
    )


def wait_advancing_frames(read, *, count=3, predicate=None, timeout=3.0,
                          running=lambda: True, clock=time.monotonic, sleep=time.sleep,
                          retry_transient=True):
    """Collect `count` strictly advancing world frames (optionally matching `predicate`).

    Returns `(frames, error_reason)` where `error_reason` is None on success.
    """
    frames = []
    deadline = clock() + timeout
    while running() and clock() < deadline:
        try:
            state = read()
        except RuntimeError as exc:
            if retry_transient and str(exc) in ('capture interrupted', 'waiting for advancing game frames'):
                sleep(0.05)
                continue
            return frames, str(exc)
        if not frames or frames_advance(frames[-1], state):
            if predicate is not None and not predicate(state):
                return frames, 'predicate_failed'
            frames.append(state)
            if len(frames) >= count:
                return frames, None
        sleep(0.04)
    if not running():
        return frames, 'interrupted'
    return frames, 'timeout'


class TelemetryReader:
    """Validated live telemetry reader with occlusion check, freshness gate, and failure evidence."""

    def __init__(self, *, capture, display_check, decode_fn=decode_live_frame,
                 roi_capture=None, roi_decode_fn=decode_live_roi_frame,
                 frame_guard=None, expected_player_guid=PLAYER_GUID_PROBEHUMAN,
                 clock=time.monotonic, on_failure=None, on_interrupt=None,
                 on_frame=None, decode_retries=0, on_decode_retry=None):
        self.capture = capture
        self.display_check = display_check
        self.decode_fn = decode_fn
        self.roi_capture = roi_capture
        self.roi_decode_fn = roi_decode_fn
        self.frame_guard = frame_guard or FrameGuard()
        self.expected_player_guid = expected_player_guid
        self.clock = clock
        self.on_failure = on_failure
        self.on_interrupt = on_interrupt
        self.on_frame = on_frame
        self.decode_retries = max(0, int(decode_retries))
        self.on_decode_retry = on_decode_retry

        self.latest = None
        self.last_image = None
        self.last_image_at = 0.0
        self.last_roi_image = None
        self.roi_reads = 0
        self.roi_fallbacks = 0
        self.failure_open = False
        self.failure_count = 0
        self._deferred_failure = None
        self.observed_at = 0.0

    def commit_deferred_failure(self):
        """Record a previously deferred capture failure if recovery did not succeed."""
        pending = self._deferred_failure
        if pending is None:
            return False
        self._deferred_failure = None
        if not self.failure_open:
            self.failure_open = True
            self.failure_count += 1
            if self.on_failure:
                meta, before_img, failed_img = pending
                self.on_failure(self.failure_count, meta, before_img, failed_img)
            return True
        return False

    def clear_deferred_failure(self):
        """Discard a deferred capture failure after transparent recovery succeeded."""
        self._deferred_failure = None

    def is_fresh(self, max_age=0.7):
        return (
            not self.frame_guard.blocked
            and self.frame_guard.changed is not None
            and (self.clock() - self.frame_guard.changed) <= max_age
        )

    def last_image_fresh(self, max_age=0.7):
        return (
            self.last_image is not None
            and self.last_image_at > 0.0
            and (self.clock() - self.last_image_at) <= max_age
        )

    def read(self, *, use_roi=False, defer_failure=False):
        """Capture one frame, validate display/checksum/identity/freshness, and return state dict.

        When `use_roi=True` and `self.roi_capture` is configured, captures only the 1920x48
        telemetry strip ROI for <5ms combat polling and transparently falls back to full-frame
        capture if ROI decoding fails.

        When `defer_failure=True`, capture failures are buffered in `_deferred_failure` instead of
        immediately incrementing `failure_count` / firing `on_failure`, allowing `ClientRuntime.read()`
        to recover transient focus blips without exhausting the capture-failure evidence quota.
        Callers MUST invoke `commit_deferred_failure()` if recovery fails.
        """
        image = None
        used_roi_frame = False
        before = self.display_check()
        after = None
        started = self.clock()
        try:
            attempt = 0
            while True:
                if use_roi and self.roi_capture is not None and attempt == 0:
                    try:
                        roi_img = assert_real_frame(self.roi_capture())
                        after = self.display_check()
                        if not (before['ready'] and after['ready']):
                            raise RuntimeError('game foreground, geometry or coverage invalid during capture')
                        state = self.roi_decode_fn(roi_img)
                        if self.expected_player_guid and state.get('player_guid') != self.expected_player_guid:
                            raise ValueError('unexpected player identity in ROI')
                        image = roi_img
                        used_roi_frame = True
                        self.roi_reads += 1
                        break
                    except ValueError:
                        # Strip moved or partially occluded in ROI -> seamless full-frame fallback
                        self.roi_fallbacks += 1
                image = assert_real_frame(self.capture())
                after = self.display_check()
                if not (before['ready'] and after['ready']):
                    raise RuntimeError('game foreground, geometry or coverage invalid during capture')
                try:
                    state = self.decode_fn(image)
                    if self.expected_player_guid and state.get('player_guid') != self.expected_player_guid:
                        if attempt < self.decode_retries:
                            raise ValueError('unexpected player identity')
                        raise RuntimeError('unexpected player identity')
                    used_roi_frame = False
                    break
                except ValueError:
                    if attempt >= self.decode_retries:
                        raise
                    attempt += 1
                    if self.on_decode_retry:
                        self.on_decode_retry(attempt)
                    before = self.display_check()
        except (ValueError, RuntimeError) as exc:
            self.frame_guard.interrupt()
            if self.on_interrupt:
                self.on_interrupt()
            if not self.failure_open:
                meta = dict(
                    error=repr(exc),
                    wall=time.time(),
                    display_before=before,
                    display_after=after or self.display_check(),
                    duration=self.clock() - started,
                    last_state=self.latest,
                )
                if defer_failure:
                    self._deferred_failure = (meta, self.last_image, image)
                else:
                    self.failure_open = True
                    self.failure_count += 1
                    if self.on_failure:
                        self.on_failure(
                            self.failure_count,
                            meta,
                            self.last_image,
                            image,
                        )
            raise RuntimeError('capture interrupted') from exc

        now = self.clock()
        if not self.frame_guard.observe(state, now):
            if self.on_interrupt:
                self.on_interrupt()
            raise RuntimeError('waiting for advancing game frames')

        self.failure_open = False
        self._deferred_failure = None
        self.latest = state
        if used_roi_frame:
            self.last_roi_image = image
        else:
            self.last_image = image
            self.last_image_at = now
        self.observed_at = now
        if self.on_frame:
            self.on_frame(image, state, now)
        return state
