"""Closed-loop relative cursor servo in WoW's native raw UI coordinate frame.

Why this exists (ACT-01, 11-07 / 11-18 / 11-20 / 12-01):
  Under fullscreen (`gxWindow "0"`) + virtual display, Windows `SetCursorPos`
  can leave WoW's internal `GetCursorPosition()` out of bounds (e.g. `8192, -5596`),
  causing every hover/click gate (`corpse_popup_focused`, `mouse_focus_hash`,
  `mouseover_guid`) to fail.

Solution:
  1. Work directly in WoW's native raw UI coordinate space (`1365.33 x 768`,
     origin bottom-left) — the exact same coordinate space reported by both
     `GetCursorPosition()` (`ui_cursor_x/y`) and v19 `corpse_popup_x/y`.
  2. When `ui_cursor_x/y` is outside the viewport, issue bounded negative
     relative moves (`mouse_event(MOVE, -dx, -dy)`) to pull the internal
     cursor back to the top-left corner `(0, 768)` before servoing.
  3. Adaptively update per-axis gain from actual frame-to-frame UI cursor
     displacement, enforcing a non-zero minimum step so rounding never stalls.
  4. Never click unless the target hover/focus predicate holds on an advancing
     telemetry frame.
"""
from dataclasses import dataclass, field
import time

from client_frame_guard import FrameGuard

from .constants import UI_BASE_HEIGHT, UI_BASE_WIDTH_16_9


@dataclass
class CursorResult:
    ok: bool
    reason: str
    state: dict
    steps: int = 0
    clicked: bool = False
    target_raw: tuple = None
    trace: list = field(default_factory=list)


def screen_to_raw_ui(screen_x, screen_y, width=1920, height=1080):
    """Convert top-left screen pixels (e.g. 1920x1080) to WoW bottom-left raw UI units (height=768)."""
    scale = UI_BASE_HEIGHT / float(height)
    return (round(screen_x * scale, 2), round((height - screen_y) * scale, 2))


def uiparent_to_raw_ui(ui_x, ui_y, state=None):
    """Convert canonical top-left UIParent units into WoW bottom-left raw UI coordinates.

    Scales dynamically by live `state['ui_height']` (`GetScreenHeight()`) so UI button
    coordinates stay exact across any `uiScale` (e.g. 0.70 vs 0.91) and display resolution.
    """
    ui_h = float((state or {}).get('ui_height') or UI_BASE_HEIGHT)
    scale = UI_BASE_HEIGHT / ui_h
    return (round(ui_x * scale, 2), round(UI_BASE_HEIGHT - ui_y * scale, 2))


def is_cursor_in_bounds(state, width=UI_BASE_WIDTH_16_9, height=UI_BASE_HEIGHT):
    """True when WoW's internal cursor lies within the visible raw UI viewport."""
    x = state.get('ui_cursor_x')
    y = state.get('ui_cursor_y')
    if x is None or y is None:
        return False
    return -2 <= x <= (width + 4) and -2 <= y <= (height + 4)


def _wait_next_frame(read, token, active, deadline, clock, sleep, *,
                     strip_nudge=None, strip_nudge_dy=-40):
    """Wait until an advancing telemetry frame arrives or deadline/active fails.

    If the rendered hardware/software cursor briefly sits on top of the 7-pixel
    telemetry strip during transit (`capture interrupted`), issues a bounded
    vertical nudge to move the cursor off the strip and lets FrameGuard recover.
    """
    state = None
    nudges = 0
    while clock() < deadline:
        if nudges == 0 and not active():
            break
        try:
            state = read()
        except RuntimeError as exc:
            msg = str(exc)
            if msg == 'waiting for advancing game frames':
                sleep(0.04)
                continue
            if msg == 'capture interrupted' and strip_nudge is not None and nudges < 3:
                nudges += 1
                strip_nudge(0, strip_nudge_dy)
                sleep(0.06)
                continue
            raise
        cur = (state['sequence'], state['game_ms'])
        if FrameGuard.advances(token, cur):
            return state, cur
        sleep(0.03)
    return state, token


def reset_cursor_to_viewport(*, read, move_rel, active, max_pulses=10,
                             deadline=None, clock=time.monotonic, sleep=time.sleep):
    """Pull an out-of-bounds internal cursor (e.g. 8192, -17060) back into the WoW viewport.

    In WoW raw UI space:
      - Negative relative OS dx moves cursor LEFT  -> ui_cursor_x clamps cleanly at 0.
      - Negative relative OS dy moves cursor UP    -> ui_cursor_y clamps cleanly at 768.
      - Positive relative OS dx/dy can overshoot on high-gain displays, so only small
        positive nudges are ever issued if x < 0 or y > 768.
    """
    state = read()
    if is_cursor_in_bounds(state):
        return True, state, []

    end = (clock() + 3.0) if deadline is None else deadline
    trace = []
    for _ in range(max_pulses):
        if not active() or clock() >= end:
            break
        x, y = state['ui_cursor_x'], state['ui_cursor_y']
        mx = -4000 if x > UI_BASE_WIDTH_16_9 else (16 if x < 0 else 0)
        my = -4000 if y < 0 else (8 if y > UI_BASE_HEIGHT else 0)
        if mx == 0 and my == 0:
            mx, my = -4000, -4000
        token = (state['sequence'], state['game_ms'])
        move_rel(mx, my)
        nxt, _ = _wait_next_frame(read, token, active, min(end, clock() + 0.35), clock, sleep)
        if nxt is None:
            break
        state = nxt
        trace.append(dict(phase='reset', rel=(mx, my), cursor=(state['ui_cursor_x'], state['ui_cursor_y'])))
        if is_cursor_in_bounds(state):
            return True, state, trace
    return is_cursor_in_bounds(state), state, trace


# Raw UI Y band where the rendered cursor gauntlet occludes the 7px telemetry strip
# (strip sits at screen y=664..672 -> raw_y=290..296; cursor extends ~30px downward -> raw_y 286..318).
TELEMETRY_STRIP_AVOID_Y = (286.0, 318.0)


def _cursor_on_avoid_strip(state, ty, avoid_y_band):
    """True when target `ty` is safely outside `avoid_y_band` yet cursor `ui_cursor_y` sits inside it."""
    if avoid_y_band is None:
        return False
    lo, hi = avoid_y_band
    if lo <= ty <= hi:
        return False
    cy = state.get('ui_cursor_y')
    return cy is not None and lo <= cy <= hi


def _cursor_near_target(state, tx, ty, tol):
    cx = state.get('ui_cursor_x')
    cy = state.get('ui_cursor_y')
    if cx is None or cy is None:
        return False
    return abs(float(cx) - tx) <= tol and abs(float(cy) - ty) <= tol


def aim_ui_point(target_raw_xy, *, read, move_rel, active,
                 focus_check=None, tolerance=8.0, max_steps=28,
                 budget=4.5, initial_gain=None, strip_nudge=None,
                 avoid_y_band=TELEMETRY_STRIP_AVOID_Y,
                 require_cursor_near_target=False,
                 cursor_near_tolerance=None,
                 clock=time.monotonic, sleep=time.sleep):
    """Closed-loop relative servo driving WoW's internal cursor to `target_raw_xy`.

    Uses a tiny safe probe step on each axis before gain is measured so both
    1:1 desktop gain (~0.7) and accelerated fullscreen virtual-display gain
    (e.g. x~12, y~-53 observed in 11-18) converge without overshooting off-screen.
    """
    deadline = clock() + budget
    if not active():
        return CursorResult(False, 'inactive', read(), target_raw=target_raw_xy)

    state = read()
    if state.get('protocol', 0) < 15 or 'ui_cursor_x' not in state:
        return CursorResult(False, 'cursor_telemetry_unavailable', state, target_raw=target_raw_xy)

    tx, ty = float(target_raw_xy[0]), float(target_raw_xy[1])
    near_tol = max(1.0, float(tolerance if cursor_near_tolerance is None else cursor_near_tolerance))
    trace = []
    if (focus_check is not None
            and focus_check(state)
            and _cursor_near_target(state, tx, ty, near_tol)
            and not _cursor_on_avoid_strip(state, ty, avoid_y_band)):
        return CursorResult(True, 'already_focused', state, steps=0, target_raw=target_raw_xy, trace=trace)

    # Step 1: recover out-of-bounds internal cursor (e.g. 8192, -5596 or -17060).
    if not is_cursor_in_bounds(state):
        ok, state, reset_trace = reset_cursor_to_viewport(
            read=read, move_rel=move_rel, active=active,
            deadline=deadline, clock=clock, sleep=sleep,
        )
        trace.extend(reset_trace)
        if not ok:
            return CursorResult(False, 'cursor_out_of_bounds_unrecovered', state,
                                steps=len(trace), target_raw=target_raw_xy, trace=trace)
        if (focus_check is not None
                and focus_check(state)
                and (not require_cursor_near_target or _cursor_near_target(state, tx, ty, near_tol))
                and not _cursor_on_avoid_strip(state, ty, avoid_y_band)):
            return CursorResult(True, 'focused_after_reset', state,
                                steps=len(trace), target_raw=target_raw_xy, trace=trace)

    # Step 2: adaptive-gain relative servo with safe initial probe caps.
    if initial_gain is not None:
        gain_x, gain_y = float(initial_gain[0]), float(initial_gain[1])
        cal_x, cal_y = True, True
    else:
        gain_x, gain_y = 1.0, -1.0
        cal_x, cal_y = False, False

    steps = 0
    zero_motion_streak = 0

    for _ in range(max_steps):
        if not active() or clock() >= deadline:
            reason = 'budget_exhausted' if active() else 'inactive'
            return CursorResult(False, reason, state, steps=steps, target_raw=target_raw_xy, trace=trace)

        cx, cy = state['ui_cursor_x'], state['ui_cursor_y']
        ex, ey = tx - cx, ty - cy

        if (focus_check is not None
                and focus_check(state)
                and (not require_cursor_near_target or _cursor_near_target(state, tx, ty, near_tol))
                and (steps > 0 or _cursor_near_target(state, tx, ty, near_tol))
                and not _cursor_on_avoid_strip(state, ty, avoid_y_band)):
            return CursorResult(True, 'focused', state, steps=steps, target_raw=target_raw_xy, trace=trace)

        min_step = 1 if zero_motion_streak == 0 else min(16, 1 << zero_motion_streak)
        if abs(ex) <= tolerance and abs(ey) <= tolerance:
            if focus_check is None:
                return CursorResult(True, 'aligned', state, steps=steps, target_raw=target_raw_xy, trace=trace)
            if abs(ex) >= 1.5:
                est_x = round(ex / gain_x) if cal_x else (min_step if ex > 0 else -min_step)
                mx = est_x if abs(est_x) >= min_step else (min_step if ex > 0 else -min_step)
                mx = max(-16, min(16, mx))
            else:
                mx = 0
            if abs(ey) >= 1.5:
                est_y = round(ey / gain_y) if cal_y else (-min_step if ey > 0 else min_step)
                my = est_y if abs(est_y) >= min_step else (-min_step if ey > 0 else min_step)
                my = max(-16, min(16, my))
            else:
                my = 0
            if mx == 0 and my == 0:
                token = (state['sequence'], state['game_ms'])
                nxt, _ = _wait_next_frame(read, token, active, min(deadline, clock() + 0.30), clock, sleep)
                if nxt is not None:
                    state = nxt
                    if (focus_check(state)
                            and (not require_cursor_near_target or _cursor_near_target(state, tx, ty, near_tol))):
                        return CursorResult(True, 'focused', state, steps=steps,
                                            target_raw=target_raw_xy, trace=trace)
                return CursorResult(False, 'focus_mismatch_at_target', state,
                                    steps=steps, target_raw=target_raw_xy, trace=trace)
        else:
            damp = 0.75 if max(abs(ex), abs(ey)) > 40 else 0.55
            cap_x = 64 if cal_x else 4
            cap_y = 64 if cal_y else 2
            raw_mx = round((ex / gain_x) * damp) if abs(ex) > tolerance else 0
            raw_my = round((ey / gain_y) * damp) if abs(ey) > tolerance else 0
            mx = max(-cap_x, min(cap_x, raw_mx))
            my = max(-cap_y, min(cap_y, raw_my))
            if abs(ex) > tolerance and abs(mx) < min_step:
                mx = min_step if ex > 0 else -min_step
            if abs(ey) > tolerance and abs(my) < min_step:
                my = -min_step if ey > 0 else min_step

            # Hop cleanly over the 7px telemetry strip band rather than parking the cursor on it.
            if (avoid_y_band is not None and cal_y and my != 0
                    and not (avoid_y_band[0] <= ty <= avoid_y_band[1])):
                lo, hi = avoid_y_band
                pred_y = cy + my * gain_y
                if lo <= pred_y <= hi:
                    hop_y = (lo - 25.0) if ty < lo else (hi + 25.0)
                    hop_my = round((hop_y - cy) / gain_y)
                    my = max(-96, min(96, hop_my)) or my

        token = (state['sequence'], state['game_ms'])
        prev_x, prev_y = cx, cy
        move_rel(mx, my)
        sleep(0.05)
        steps += 1
        nudge_dy = -40 if ty >= prev_y else 40
        nxt, _ = _wait_next_frame(
            read, token, active, min(deadline, clock() + 0.90), clock, sleep,
            strip_nudge=strip_nudge, strip_nudge_dy=nudge_dy,
        )
        if nxt is None:
            return CursorResult(False, 'frame_timeout_during_aim', state,
                                steps=steps, target_raw=target_raw_xy, trace=trace)
        state = nxt
        dx_ui = state['ui_cursor_x'] - prev_x
        dy_ui = state['ui_cursor_y'] - prev_y

        # Always update gain from measured displacement BEFORE any OOB reset so a
        # high-gain jump immediately calibrates the servo and never repeats.
        if dx_ui != 0 or dy_ui != 0:
            zero_motion_streak = 0
            if mx and dx_ui:
                measured_x = dx_ui / float(mx)
                if 0.08 < measured_x < 250.0:
                    gain_x = measured_x if not cal_x else (0.4 * gain_x + 0.6 * measured_x)
                    cal_x = True
            if my and dy_ui:
                measured_y = dy_ui / float(my)
                if -250.0 < measured_y < -0.08:
                    gain_y = measured_y if not cal_y else (0.4 * gain_y + 0.6 * measured_y)
                    cal_y = True
        else:
            zero_motion_streak += 1

        trace.append(dict(
            step=steps,
            rel=(mx, my),
            cursor=(state['ui_cursor_x'], state['ui_cursor_y']),
            err=(round(tx - state['ui_cursor_x'], 1), round(ty - state['ui_cursor_y'], 1)),
            gain=(round(gain_x, 3), round(gain_y, 3)),
        ))

        if not is_cursor_in_bounds(state):
            ok, state, reset_trace = reset_cursor_to_viewport(
                read=read, move_rel=move_rel, active=active,
                deadline=deadline, clock=clock, sleep=sleep,
            )
            trace.extend(reset_trace)
            if not ok:
                return CursorResult(False, 'cursor_left_viewport', state,
                                    steps=steps, target_raw=target_raw_xy, trace=trace)
            continue

        if zero_motion_streak >= 5:
            return CursorResult(False, 'cursor_unresponsive', state,
                                steps=steps, target_raw=target_raw_xy, trace=trace)

    if (focus_check is not None
            and focus_check(state)
            and (not require_cursor_near_target or _cursor_near_target(state, tx, ty, near_tol))
            and not _cursor_on_avoid_strip(state, ty, avoid_y_band)):
        return CursorResult(True, 'focused', state, steps=steps, target_raw=target_raw_xy, trace=trace)
    return CursorResult(False, 'step_budget_exhausted', state,
                        steps=steps, target_raw=target_raw_xy, trace=trace)


def raw_cursor_near_point(target_raw_xy, tolerance=12.0):
    """Coordinate-gated `focus_check` for world GameObjects (e.g. Mailboxes).

    Unlike NPCs/units, GameObjects do not populate `UnitName("mouseover")` or
    `cursor_name_hash`. Using `lambda _s: True` would short-circuit `aim_ui_point`
    at `steps=0` without moving the mouse at all. This predicate holds ONLY once
    WoW's live raw UI cursor (`ui_cursor_x`, `ui_cursor_y`) genuinely converges
    within `tolerance` of `target_raw_xy`.
    """
    tx, ty = float(target_raw_xy[0]), float(target_raw_xy[1])
    tol = max(1.0, float(tolerance))

    def _check(state):
        if not isinstance(state, dict):
            return False
        cx = state.get('ui_cursor_x')
        cy = state.get('ui_cursor_y')
        if cx is None or cy is None:
            return False
        return abs(float(cx) - tx) <= tol and abs(float(cy) - ty) <= tol

    return _check


def aim_and_click(target_raw_xy, *, read, move_rel, click, active,
                  focus_check=None, inspect=False, tolerance=8.0, max_steps=28,
                  budget=4.5, strip_nudge=None, clock=time.monotonic, sleep=time.sleep):
    """Aim with closed-loop relative servo, confirm focus on an advancing frame, and click once.

    When `focus_check` is `None` (e.g. clicking a world GameObject such as a Mailbox
    that exposes no `mouse_focus_hash` / `cursor_name_hash`), `aim_ui_point` moves
    the cursor until it aligns within `tolerance` of `target_raw_xy`, and the
    pre-click advancing-frame confirmation verifies coordinate alignment via
    `raw_cursor_near_point(target_raw_xy, tolerance)` rather than raising `TypeError`.
    """
    confirm_check = focus_check if focus_check is not None else raw_cursor_near_point(target_raw_xy, tolerance)
    aim_res = aim_ui_point(
        target_raw_xy,
        read=read,
        move_rel=move_rel,
        active=active,
        focus_check=focus_check,
        tolerance=tolerance,
        max_steps=max_steps,
        budget=budget,
        strip_nudge=strip_nudge,
        clock=clock,
        sleep=sleep,
    )
    if not aim_res.ok:
        return aim_res

    # Confirm focus (or raw coordinate alignment) still holds on a fresh advancing frame before submitting click.
    state = aim_res.state
    token = (state['sequence'], state['game_ms'])
    confirm_nudge_dy = 40 if float(target_raw_xy[1]) < TELEMETRY_STRIP_AVOID_Y[0] else -40
    confirmed, _ = _wait_next_frame(
        read, token, active, clock() + 0.75, clock, sleep,
        strip_nudge=strip_nudge, strip_nudge_dy=confirm_nudge_dy,
    )
    if confirmed is None or not active() or not confirm_check(confirmed):
        return CursorResult(
            False,
            'focus_lost_before_click',
            confirmed or state,
            steps=aim_res.steps,
            clicked=False,
            target_raw=target_raw_xy,
            trace=aim_res.trace,
        )

    if inspect:
        return CursorResult(
            True,
            'ready_inspect_only',
            confirmed,
            steps=aim_res.steps,
            clicked=False,
            target_raw=target_raw_xy,
            trace=aim_res.trace,
        )

    click()
    return CursorResult(
        True,
        'clicked',
        confirmed,
        steps=aim_res.steps,
        clicked=True,
        target_raw=target_raw_xy,
        trace=aim_res.trace,
    )


def drag_ui_to_ui(start_raw_xy, end_raw_xy, *, read, move_rel, mouse_button,
                  active, start_focus_check, end_focus_check,
                  tolerance=12.0, max_steps=42, budget=8.0,
                  strip_nudge=None, clock=time.monotonic, sleep=time.sleep):
    """Closed-loop drag from one verified UI frame to another (e.g. SpellButton -> ActionButton).

    Always releases the left mouse button in a finally block so input can never stick.
    """
    start_res = aim_ui_point(
        start_raw_xy,
        read=read,
        move_rel=move_rel,
        active=active,
        focus_check=start_focus_check,
        tolerance=tolerance,
        max_steps=max_steps,
        budget=budget,
        strip_nudge=strip_nudge,
        clock=clock,
        sleep=sleep,
    )
    if not start_res.ok:
        return CursorResult(False, 'drag_start_' + start_res.reason, start_res.state,
                            steps=start_res.steps, clicked=False,
                            target_raw=start_raw_xy, trace=start_res.trace)

    # Confirm start focus on advancing frame before pressing LMB.
    state = start_res.state
    token = (state['sequence'], state['game_ms'])
    confirmed, _ = _wait_next_frame(read, token, active, clock() + 0.5, clock, sleep)
    if confirmed is None or not active() or not start_focus_check(confirmed):
        return CursorResult(False, 'drag_start_focus_lost', confirmed or state,
                            steps=start_res.steps, clicked=False,
                            target_raw=start_raw_xy, trace=start_res.trace)

    trace = list(start_res.trace)
    mouse_button('left', True)
    try:
        sleep(0.22)
        # Small initial motion initiates WoW's icon pickup drag.
        move_rel(4, 4)
        sleep(0.10)
        end_res = aim_ui_point(
            end_raw_xy,
            read=read,
            move_rel=move_rel,
            active=active,
            focus_check=end_focus_check,
            tolerance=tolerance,
            max_steps=max_steps,
            budget=budget,
            strip_nudge=strip_nudge,
            clock=clock,
            sleep=sleep,
        )
        trace.extend(end_res.trace)
        if not end_res.ok:
            return CursorResult(False, 'drag_end_' + end_res.reason, end_res.state,
                                steps=start_res.steps + end_res.steps, clicked=False,
                                target_raw=end_raw_xy, trace=trace)
        sleep(0.18)
    finally:
        mouse_button('left', False)

    sleep(0.20)
    final_state = read()
    return CursorResult(
        True,
        'dragged',
        final_state,
        steps=start_res.steps + end_res.steps,
        clicked=True,
        target_raw=end_raw_xy,
        trace=trace,
    )
