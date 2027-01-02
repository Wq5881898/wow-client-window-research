"""Pluggable system-level turning module (`keyboard` / `mouse_rmb` / `hybrid`).

Provides a drop-in replacement for `client_facing_cast.turn_and_confirm` and an
optional in-run steering hook so both 180-degree combat/escape turns and forward
heading adjustments can switch seamlessly between:

- ``keyboard``: Standard `VK_LEFT` / `VK_RIGHT` timed pulses (3.24 rad/s cap).
- ``mouse_rmb``: Right-mouse-button horizontal drag with online `px_per_rad`
  auto-calibration, chunked anti-EPP motion, 2-step `facing` closed-loop
  verification, guaranteed `RMB up` in ``finally``, and automatic fallback to
  ``keyboard`` if focus is lost or `facing` does not respond.
- ``hybrid``: Uses ``mouse_rmb`` for large turns (`abs(err) >= fast_turn_min_rad`)
  and ``keyboard`` for small micro-adjustments or fallback.

Default mode is ``mouse_rmb`` unless overridden via ``WOWCLIENT_TURN_MODE`` or
explicit runtime configuration, with seamless automatic fallback to ``keyboard``
whenever mouse operations are unavailable or unresponsive.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
import threading
import time
from typing import Any, Callable

from client_facing_cast import turn_and_confirm as _kb_turn_and_confirm
from client_forward_escape import angle_error
from client_timed_key import TimedKey

from .constants import VK_LEFT, VK_RIGHT

VALID_TURN_MODES = ('keyboard', 'mouse_rmb', 'hybrid')


@dataclass
class MouseTurnOps:
    """Minimal external-input mouse operations required by ``MouseRmbTurnBackend``."""
    move_rel: Callable[[int, int], Any]
    set_right_button: Callable[[bool], Any]
    center_cursor: Callable[[], bool] | None = None
    can_send: Callable[[], bool] | None = None


@dataclass
class TurnCalibration:
    """Online self-calibration state for RMB horizontal drag turning.

    WoW ``facing`` increases counter-clockwise (left turn = positive ``Δfacing``).
    Dragging the mouse left (``dx < 0``) normally turns left (``Δfacing > 0``),
    so ``sign`` defaults to ``-1.0`` (``dx = sign * err_rad * px_per_rad``).
    The first probe drag verifies both magnitude and sign automatically.
    """
    px_per_rad: float = 180.0
    sign: float = -1.0
    calibrated: bool = False
    samples: int = 0
    min_px_per_rad: float = 25.0
    max_px_per_rad: float = 2500.0
    ema_alpha: float = 0.35

    def update(self, dx_px: float, delta_facing_rad: float) -> bool:
        if abs(dx_px) < 8.0 or abs(delta_facing_rad) < 0.03:
            return False
        measured_ratio = abs(dx_px) / abs(delta_facing_rad)
        if not (self.min_px_per_rad <= measured_ratio <= self.max_px_per_rad):
            return False
        measured_sign = 1.0 if (dx_px * delta_facing_rad) > 0 else -1.0
        if not self.calibrated:
            self.px_per_rad = measured_ratio
            self.sign = measured_sign
            self.calibrated = True
            self.samples = 1
        else:
            if measured_sign == self.sign:
                a = self.ema_alpha
                self.px_per_rad = (1.0 - a) * self.px_per_rad + a * measured_ratio
                self.samples += 1
        return True

    def estimate_dx(self, err_rad: float, *, damping: float = 1.0) -> int:
        return int(round(self.sign * float(err_rad) * self.px_per_rad * float(damping)))


@dataclass
class TurnStats:
    keyboard_turns: int = 0
    mouse_turns: int = 0
    mouse_fallbacks: int = 0
    mouse_turn_total_ms: float = 0.0
    keyboard_turn_total_ms: float = 0.0
    last_mode_used: str = 'keyboard'

    def snapshot(self) -> dict[str, Any]:
        avg_m = (self.mouse_turn_total_ms / self.mouse_turns) if self.mouse_turns else 0.0
        avg_k = (self.keyboard_turn_total_ms / self.keyboard_turns) if self.keyboard_turns else 0.0
        return dict(
            keyboard_turns=self.keyboard_turns,
            mouse_turns=self.mouse_turns,
            mouse_fallbacks=self.mouse_fallbacks,
            avg_mouse_ms=round(avg_m, 1),
            avg_keyboard_ms=round(avg_k, 1),
            last_mode_used=self.last_mode_used,
        )


class TurnBackend:
    """Abstract pluggable turning backend."""
    name: str = 'base'

    def turn_to(
        self,
        goal_facing: float,
        state: dict,
        *,
        read,
        send,
        allowed,
        deadline: float,
        clock=time.monotonic,
        sleep=time.sleep,
        lease_type=TimedKey,
        tolerance: float = 0.12,
        **kwargs,
    ):
        raise NotImplementedError


class KeyboardTurnBackend(TurnBackend):
    """Standard keyboard `VK_LEFT`/`VK_RIGHT` backend wrapping `turn_and_confirm`."""
    name = 'keyboard'

    def turn_to(
        self,
        goal_facing: float,
        state: dict,
        *,
        read,
        send,
        allowed,
        deadline: float,
        clock=time.monotonic,
        sleep=time.sleep,
        lease_type=TimedKey,
        tolerance: float = 0.12,
        **kwargs,
    ):
        return _kb_turn_and_confirm(
            goal_facing % math.tau,
            state,
            read=read,
            send=send,
            allowed=allowed,
            deadline=deadline,
            clock=clock,
            lease_type=lease_type,
            tolerance=tolerance,
            **kwargs,
        )


class MouseRmbTurnBackend(TurnBackend):
    """Fast RMB horizontal drag backend with online self-calibration and closed-loop verification."""
    name = 'mouse_rmb'

    def __init__(
        self,
        mouse_ops: MouseTurnOps | None = None,
        *,
        calibration: TurnCalibration | None = None,
        probe_dx_px: int = 80,
        chunk_px: int = 30,
        chunk_sleep_s: float = 0.015,
        frame_wait_s: float = 0.04,
        max_drag_steps: int = 3,
        coarse_damping: float = 0.90,
    ):
        self.mouse_ops = mouse_ops
        self.calibration = calibration if calibration is not None else TurnCalibration()
        self.probe_dx_px = max(20, int(probe_dx_px))
        self.chunk_px = max(10, int(chunk_px))
        self.chunk_sleep_s = max(0.0, float(chunk_sleep_s))
        self.frame_wait_s = max(0.0, float(frame_wait_s))
        self.max_drag_steps = max(1, int(max_drag_steps))
        self.coarse_damping = min(1.0, max(0.5, float(coarse_damping)))

    def _send_chunked_dx(self, total_dx: int, *, sleep) -> None:
        rem = int(total_dx)
        step_mag = self.chunk_px
        while rem != 0:
            step = step_mag if rem > 0 else -step_mag
            if abs(rem) < step_mag:
                step = rem
            self.mouse_ops.move_rel(step, 0)
            rem -= step
            if rem != 0 and self.chunk_sleep_s > 0.0:
                sleep(self.chunk_sleep_s)

    def _read_advancing(self, prev_seq: int, read, *, clock, sleep, wait_cap_s: float = 0.12):
        end_t = clock() + wait_cap_s
        latest = read()
        while latest.get('sequence', -1) == prev_seq and clock() < end_t:
            if self.frame_wait_s > 0.0:
                sleep(min(self.frame_wait_s, max(0.005, end_t - clock())))
            latest = read()
        return latest

    def turn_to(
        self,
        goal_facing: float,
        state: dict,
        *,
        read,
        send,
        allowed,
        deadline: float,
        clock=time.monotonic,
        sleep=time.sleep,
        lease_type=TimedKey,
        tolerance: float = 0.12,
        **kwargs,
    ):
        goal = goal_facing % math.tau
        cur = state
        pulses: list[dict[str, Any]] = []
        if not allowed(cur):
            return None, pulses
        err0 = angle_error(goal, cur['facing'])
        if abs(err0) <= tolerance:
            return cur, pulses
        if self.mouse_ops is None:
            return None, pulses
        if self.mouse_ops.can_send is not None and not self.mouse_ops.can_send():
            return None, pulses
        if self.mouse_ops.center_cursor is not None:
            try:
                if not self.mouse_ops.center_cursor():
                    return None, pulses
            except Exception:
                return None, pulses
        # Guard against accidentally right-clicking an enemy/NPC under the anchor
        # (which switches targets & pulls out the staff for melee auto-attack).
        cur_chk = read()
        if cur_chk.get('mouseover_exists'):
            return None, pulses

        rmb_held = False
        try:
            self.mouse_ops.set_right_button(True)
            rmb_held = True
            if self.chunk_sleep_s > 0.0:
                sleep(self.chunk_sleep_s)

            # Online self-calibration on first turn (single small probe drag).
            if not self.calibration.calibrated and clock() < deadline and allowed(cur):
                probe_dir = 1 if err0 > 0 else -1
                probe_dx = int(round(self.calibration.sign * probe_dir * self.probe_dx_px))
                before_f = cur['facing']
                before_seq = cur.get('sequence', -1)
                self._send_chunked_dx(probe_dx, sleep=sleep)
                if self.frame_wait_s > 0.0:
                    sleep(self.frame_wait_s)
                cur = self._read_advancing(before_seq, read, clock=clock, sleep=sleep)
                df = angle_error(cur['facing'], before_f)
                cal_ok = self.calibration.update(probe_dx, df)
                pulses.append(dict(
                    backend='mouse_rmb',
                    kind='calibrate_probe',
                    dx=probe_dx,
                    delta_facing=round(df, 4),
                    px_per_rad=round(self.calibration.px_per_rad, 2),
                    calibrated=cal_ok,
                ))
                if not cal_ok:
                    return None, pulses

            # Closed-loop coarse + fine drag iterations.
            for step_idx in range(self.max_drag_steps):
                if clock() >= deadline or not allowed(cur):
                    return None, pulses
                err = angle_error(goal, cur['facing'])
                if abs(err) <= tolerance:
                    return cur, pulses
                # Clamp any single drag step strictly to <= 180 deg (`math.pi`) so a
                # transient calibration spike can NEVER whip the camera 360 deg around.
                clamped_err = max(-math.pi, min(math.pi, err))
                damping = self.coarse_damping if step_idx == 0 and abs(clamped_err) > 0.45 else 1.0
                dx = self.calibration.estimate_dx(clamped_err, damping=damping)
                if dx == 0:
                    dx = int(math.copysign(1, self.calibration.sign * clamped_err))
                before_f = cur['facing']
                before_seq = cur.get('sequence', -1)
                self._send_chunked_dx(dx, sleep=sleep)
                if self.frame_wait_s > 0.0:
                    sleep(self.frame_wait_s)
                cur = self._read_advancing(before_seq, read, clock=clock, sleep=sleep)
                df = angle_error(cur['facing'], before_f)
                # Guard against +/-pi wraparound poisoning `px_per_rad` on large 180-deg turns.
                if abs(clamped_err) <= 2.4 and abs(df) <= 2.8:
                    self.calibration.update(dx, df)
                pulses.append(dict(
                    backend='mouse_rmb',
                    kind='drag',
                    step=step_idx + 1,
                    dx=dx,
                    err_before=round(err, 4),
                    delta_facing=round(df, 4),
                    err_after=round(angle_error(goal, cur['facing']), 4),
                ))
                # If facing barely moved despite a substantial drag, abort to keyboard fallback.
                if abs(dx) >= 15 and abs(df) < 0.02:
                    return None, pulses
                if abs(angle_error(goal, cur['facing'])) <= tolerance:
                    return cur, pulses
            return (cur if abs(angle_error(goal, cur['facing'])) <= tolerance else None), pulses
        finally:
            if rmb_held:
                try:
                    self.mouse_ops.set_right_button(False)
                except Exception:
                    pass


class TurnController:
    """System-level pluggable turning coordinator with automatic keyboard fallback."""

    def __init__(
        self,
        mode: str = 'mouse_rmb',
        *,
        mouse_ops: MouseTurnOps | None = None,
        fast_turn_min_rad: float = 0.45,
        calibration: TurnCalibration | None = None,
    ):
        if mode not in VALID_TURN_MODES:
            raise ValueError(f'unsupported turn mode: {mode!r} (expected one of {VALID_TURN_MODES})')
        self.mode = mode
        self.fast_turn_min_rad = float(fast_turn_min_rad)
        self.keyboard = KeyboardTurnBackend()
        self.mouse = MouseRmbTurnBackend(mouse_ops=mouse_ops, calibration=calibration)
        self.stats = TurnStats()

    def set_mode(self, mode: str) -> None:
        if mode not in VALID_TURN_MODES:
            raise ValueError(f'unsupported turn mode: {mode!r}')
        self.mode = mode

    def attach_mouse_ops(self, mouse_ops: MouseTurnOps | None) -> None:
        self.mouse.mouse_ops = mouse_ops

    def _should_use_mouse(self, err_rad: float) -> bool:
        if self.mouse.mouse_ops is None:
            return False
        if self.mode == 'mouse_rmb':
            return True
        if self.mode == 'hybrid':
            return abs(err_rad) >= self.fast_turn_min_rad
        return False

    def steer_while_running(
        self,
        err_rad: float,
        *,
        sleep=time.sleep,
        damping: float = 0.85,
        max_dx_px: int = 180,
        state: dict | None = None,
    ) -> str | None:
        """Apply a single non-blocking RMB horizontal drag nudge while W is held.

        Returns ``'mouse_rmb'`` if a mouse drag was sent, or ``None`` to let the
        caller fall back to timed ``VK_LEFT`` / ``VK_RIGHT`` pulses.
        """
        if self.mode not in ('mouse_rmb', 'hybrid'):
            return None
        if state is not None and state.get('mouseover_exists'):
            return None
        ops = self.mouse.mouse_ops
        if ops is None:
            return None
        if ops.can_send is not None and not ops.can_send():
            return None
        if ops.center_cursor is not None:
            try:
                if not ops.center_cursor():
                    return None
            except Exception:
                return None
        dx = self.mouse.calibration.estimate_dx(err_rad, damping=damping)
        cap = max(20, int(max_dx_px))
        dx = max(-cap, min(cap, dx))
        if abs(dx) < 2:
            return None
        rmb_held = False
        try:
            ops.set_right_button(True)
            rmb_held = True
            if self.mouse.chunk_sleep_s > 0.0:
                sleep(self.mouse.chunk_sleep_s)
            self.mouse._send_chunked_dx(dx, sleep=sleep)
            if self.mouse.frame_wait_s > 0.0:
                sleep(self.mouse.frame_wait_s)
            self.stats.last_mode_used = 'mouse_rmb_steer'
            return 'mouse_rmb'
        except Exception:
            self.stats.mouse_fallbacks += 1
            return None
        finally:
            if rmb_held:
                try:
                    ops.set_right_button(False)
                except Exception:
                    pass

    def turn_to(
        self,
        goal_facing: float,
        state: dict,
        *,
        read,
        send,
        allowed,
        deadline: float,
        clock=time.monotonic,
        sleep=time.sleep,
        lease_type=TimedKey,
        tolerance: float = 0.12,
        **kwargs,
    ):
        goal = goal_facing % math.tau
        err = angle_error(goal, state['facing'])
        if abs(err) <= tolerance:
            return state, []

        t0 = clock()
        if self._should_use_mouse(err):
            confirmed, pulses = self.mouse.turn_to(
                goal,
                state,
                read=read,
                send=send,
                allowed=allowed,
                deadline=deadline,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
                tolerance=tolerance,
                **kwargs,
            )
            if confirmed is not None:
                dt_ms = max(0.0, (clock() - t0) * 1000.0)
                self.stats.mouse_turns += 1
                self.stats.mouse_turn_total_ms += dt_ms
                self.stats.last_mode_used = 'mouse_rmb'
                return confirmed, pulses
            # Seamless fallback to keyboard backend with fresh state if budget remains.
            self.stats.mouse_fallbacks += 1
            cur_after = read()
            if not allowed(cur_after) or clock() >= deadline:
                return None, pulses
            kb_t0 = clock()
            kb_conf, kb_pulses = self.keyboard.turn_to(
                goal,
                cur_after,
                read=read,
                send=send,
                allowed=allowed,
                deadline=deadline,
                clock=clock,
                sleep=sleep,
                lease_type=lease_type,
                tolerance=tolerance,
                **kwargs,
            )
            self.stats.keyboard_turns += 1
            self.stats.keyboard_turn_total_ms += max(0.0, (clock() - kb_t0) * 1000.0)
            self.stats.last_mode_used = 'keyboard_fallback'
            return kb_conf, list(pulses) + list(kb_pulses)

        kb_conf, kb_pulses = self.keyboard.turn_to(
            goal,
            state,
            read=read,
            send=send,
            allowed=allowed,
            deadline=deadline,
            clock=clock,
            sleep=sleep,
            lease_type=lease_type,
            tolerance=tolerance,
            **kwargs,
        )
        self.stats.keyboard_turns += 1
        self.stats.keyboard_turn_total_ms += max(0.0, (clock() - t0) * 1000.0)
        self.stats.last_mode_used = 'keyboard'
        return kb_conf, kb_pulses


def build_runtime_mouse_ops(runtime) -> MouseTurnOps | None:
    """Create a ``MouseTurnOps`` adapter bound to an ``OwnerRuntime`` instance."""
    if runtime is None or not getattr(runtime, 'allow_live_window_ops', False):
        return None
    backend = getattr(runtime, 'input_backend', None)
    if backend is None or not hasattr(backend, 'move_mouse_rel') or not hasattr(backend, 'mouse_button'):
        return None

    def _center_cursor() -> bool:
        hwnd = int(getattr(runtime, 'hwnd', 0) or 0)
        if hwnd <= 0:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return False
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w < 200 or h < 200:
                return False
            # Upper-sky safe area (well below telemetry strip, above mobs on ground,
            # clear of action bars, portraits, minimap, and feet/corpse).
            cx = int(rect.left + w * 0.50)
            cy = int(rect.top + h * 0.22)
            return bool(ctypes.windll.user32.SetCursorPos(cx, cy))
        except Exception:
            return False

    def _set_right_button(down: bool):
        runtime._rmb_held_by_turn = bool(down)
        return backend.mouse_button('right', bool(down))

    return MouseTurnOps(
        move_rel=lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False),
        set_right_button=_set_right_button,
        center_cursor=_center_cursor,
        can_send=lambda: runtime.can_send_input(require_fresh=False),
    )


_CONTROLLER_LOCK = threading.RLock()
_ACTIVE_CONTROLLER: TurnController | None = None


def _env_default_mode() -> str:
    raw = (os.environ.get('WOWCLIENT_TURN_MODE') or 'mouse_rmb').strip().lower()
    return raw if raw in VALID_TURN_MODES else 'mouse_rmb'


def get_active_turn_controller() -> TurnController:
    global _ACTIVE_CONTROLLER
    with _CONTROLLER_LOCK:
        if _ACTIVE_CONTROLLER is None:
            _ACTIVE_CONTROLLER = TurnController(mode=_env_default_mode())
        return _ACTIVE_CONTROLLER


def set_active_turn_controller(controller: TurnController | None) -> TurnController | None:
    global _ACTIVE_CONTROLLER
    with _CONTROLLER_LOCK:
        prev = _ACTIVE_CONTROLLER
        _ACTIVE_CONTROLLER = controller
        return prev


def turn_and_confirm_pluggable(
    goal_facing: float,
    state: dict,
    *,
    read,
    send,
    allowed,
    deadline: float,
    clock=time.monotonic,
    lease_type=TimedKey,
    tolerance: float = 0.12,
    controller: TurnController | None = None,
    **kwargs,
):
    """Drop-in replacement for `client_facing_cast.turn_and_confirm` routed via the active ``TurnController``."""
    ctrl = controller if controller is not None else get_active_turn_controller()
    return ctrl.turn_to(
        goal_facing,
        state,
        read=read,
        send=send,
        allowed=allowed,
        deadline=deadline,
        clock=clock,
        lease_type=lease_type,
        tolerance=tolerance,
        **kwargs,
    )
