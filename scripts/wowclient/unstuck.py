"""Bounded obstacle-unstuck module for WoW 3.3.5a open-field navigation & patrol.

Provides a clean 3-stage escalating recovery ladder when forward movement stalls
against low wooden stumps, fences, rock ledges, or tree trunks:
  Stage 1 (attempt == 1): Forward jump (`VK_W` + `VK_SPACE`) to hop over low stumps/fences.
  Stage 2 (attempt == 2): Left strafe + jump (`VK_A` + `VK_SPACE`) to clear left flank.
  Stage 3 (attempt >= 3): Right strafe + jump (`VK_D` + `VK_SPACE`) to clear right flank.

All key presses are strictly bounded via `TimedKey` leases and immediately gated by
`running`, `not dead`, `not combat`, `not chat_open`, and `not game_menu`.
"""
import time

from client_timed_key import TimedKey

from .constants import ELWYNN_XY_RATIO, VK_A, VK_D, VK_SPACE, VK_W
from .detour import attempt_detour_unstuck, pick_detour_side_order
from .navigation import world_dist, xy

__all__ = ['attempt_unstuck', 'attempt_detour_unstuck', 'pick_detour_side_order']


def attempt_unstuck(
    state,
    attempt,
    *,
    read,
    send,
    running=lambda: True,
    xy_ratio=ELWYNN_XY_RATIO,
    min_progress=0.00020,
    clock=time.monotonic,
    sleep=time.sleep,
    lease_type=TimedKey,
):
    """Execute one bounded unstuck maneuver and verify real map displacement.

    Returns a dict with:
      ok: True if `moved >= min_progress` and still alive/out-of-combat
      method: 'jump_forward' | 'strafe_left_jump' | 'strafe_right_jump' | 'aborted_gate'
      attempt: 1-based attempt number
      moved: world_dist displacement after maneuver
      origin: [x, y] before maneuver
      after_pos: [x, y] after maneuver
      state: latest telemetry frame after maneuver
    """
    origin = xy(state)

    def _safe(st):
        return bool(
            running()
            and not st.get('dead')
            and not st.get('combat')
            and not st.get('chat_open')
            and not st.get('game_menu')
        )

    if not _safe(state):
        return dict(
            ok=False,
            method='aborted_gate',
            attempt=attempt,
            moved=0.0,
            origin=list(origin),
            after_pos=list(origin),
            state=state,
        )

    if attempt <= 1:
        method = 'jump_forward'
        with lease_type(lambda down: send(VK_W, down), 0.55):
            sleep(0.06)
            if running():
                with lease_type(lambda down: send(VK_SPACE, down), 0.08):
                    sleep(0.08)
            sleep(0.41)
    elif attempt == 2:
        method = 'strafe_left_jump'
        with lease_type(lambda down: send(VK_A, down), 0.55):
            sleep(0.06)
            if running():
                with lease_type(lambda down: send(VK_SPACE, down), 0.08):
                    sleep(0.08)
            sleep(0.41)
    else:
        method = 'strafe_right_jump'
        with lease_type(lambda down: send(VK_D, down), 0.70):
            sleep(0.06)
            if running():
                with lease_type(lambda down: send(VK_SPACE, down), 0.08):
                    sleep(0.08)
            sleep(0.56)

    after = read()
    moved = world_dist(origin, xy(after), xy_ratio)
    return dict(
        ok=bool(moved >= min_progress and not after.get('dead') and not after.get('combat')),
        method=method,
        attempt=attempt,
        moved=round(moved, 6),
        origin=list(origin),
        after_pos=list(xy(after)),
        state=after,
    )
