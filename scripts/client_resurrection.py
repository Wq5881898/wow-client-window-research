"""Accept a positively identified corpse popup using the current input owner."""
import time

from client_frame_guard import FrameGuard


def _default_cursor_check(state, point, tol=12.0):
    cx = state.get('ui_cursor_x')
    cy = state.get('ui_cursor_y')
    if cx is None or cy is None:
        return True
    return abs(float(cx) - float(point[0])) <= tol and abs(float(cy) - float(point[1])) <= tol


def accept_once(*, read, locate, aim, click, active, inspect=False,
                cursor_check=None, reaim_needed=None, max_reaims=2,
                clock=time.monotonic, sleep=time.sleep):
    """Use fresh UI telemetry, independent of the scene's death effect."""
    rec = {'result': 'ghost_precondition', 'submitted': False}
    if not active():
        return rec
    before = read()
    player = before['player_guid']
    corpse = before['corpse_x'], before['corpse_y']

    def ghost(s):
        return (s['player_guid']==player and s['dead'] and s['health']==1 and s['corpse_exists']
                and (s['corpse_x'], s['corpse_y'])==corpse
                and not (s['combat'] or s['speed'] or s['chat_open'] or s['game_menu']))

    if not ghost(before):
        return rec
    popup_state = before.get('corpse_popup_state')
    if popup_state is None:
        return dict(rec, result='corpse_popup_telemetry_unavailable')
    if popup_state != 2:
        return dict(rec, result='corpse_popup_not_ready' if popup_state==1 else 'popup_not_confirmed')
    point = locate(before)
    if point is None:
        return dict(rec, result='popup_not_confirmed')
    if not active() or not aim(point):
        return dict(rec, result='cursor_not_positioned')

    check_cursor = cursor_check if cursor_check is not None else _default_cursor_check
    rec.update(result='accept_focus_not_confirmed', point=point)
    token = before['sequence'], before['game_ms']
    reaims = 0
    end = clock()+1.2
    while active() and clock()<end:
        s = read()
        now = s['sequence'], s['game_ms']
        if not ghost(s):
            return dict(rec, result='ghost_state_changed')
        rec['focus'] = s.get('mouse_focus_hash')
        if FrameGuard.advances(token, now):
            if s.get('corpse_popup_state') != 2 or locate(s) != point or not active():
                return dict(rec, result='popup_changed_before_click')
            nudged = bool(reaim_needed()) if reaim_needed is not None else False
            cursor_ok = bool(check_cursor(s, point))
            if nudged or not cursor_ok:
                if reaims < max_reaims:
                    reaims += 1
                    rec['reaims'] = reaims
                    if not active() or not aim(point):
                        return dict(rec, result='cursor_not_positioned')
                    token = now
                    end = max(end, clock()+1.2)
                    continue
                return dict(rec, result='cursor_not_positioned')
            if not s.get('corpse_popup_focused'):
                sleep(.05)
                continue
            if inspect:
                return dict(rec, result='accept_ready')
            click()  # At the verified cursor position; never reposition here.
            rec.update(result='alive_not_confirmed', submitted=True)
            token = now
            break
        sleep(.05)

    if rec['submitted']:
        end = clock()+4
        while active() and clock()<end:
            s = read()
            if s['player_guid']!=player:
                return dict(rec, result='identity_changed')
            if (FrameGuard.advances(token, (s['sequence'],s['game_ms']))
                    and not s['dead'] and s['health']>1 and not s['corpse_exists']):
                return dict(rec, result='resurrected', alive=s)
            sleep(.05)
    return rec
