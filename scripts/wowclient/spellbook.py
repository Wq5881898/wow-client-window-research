"""Normal external Spellbook inspection and ActionBar drag-and-drop binding.

Strictly uses external keyboard (`P`) and closed-loop relative cursor servo
(`aim_and_click` / `drag_ui_to_ui`), verifying every frame via `mouse_focus_hash`
(never calls protected Lua PickupSpell/PlaceAction).
"""
from client_ambush_response import AmbushResponse
from client_live_state import name_hash

from .combat import NovaTracker, handle_ambush
from .constants import ActionBarConfig
from .cursor import aim_and_click, drag_ui_to_ui, screen_to_raw_ui

VK_P = 0x50

# Calibrated 1920x1080 screen centers (uiScale ~0.91); always verified by mouse_focus_hash.
SPELLBOOK_TAB_POINTS = {
    1: (472, 238),
    2: (472, 300),
    3: (472, 362),
    4: (472, 424),
}

# Live-verified WoW 3.3.5a Spellbook frame numbering: odd (1,3,5,7,9,11) down left column,
# even (2,4,6,8,10,12) down right column (SpellButton1=60690, SpellButton5=60694 at row 3 left).
SPELL_BUTTON_POINTS = {
    1: (66, 266),   2: (268, 266),
    3: (66, 332),   4: (268, 332),
    5: (66, 398),   6: (268, 398),
    7: (66, 464),   8: (268, 464),
    9: (66, 530),   10: (268, 530),
    11: (66, 596),  12: (268, 596),
}

# Main action bar slots 1..12 screen centers at 1920x1080 (uiScale ~0.91).
ACTION_BUTTON_POINTS = {
    1: (338, 1044),
    2: (392, 1044),
    3: (446, 1044),
    4: (500, 1044),
    5: (554, 1044),
    6: (608, 1044),
    7: (662, 1044),
    8: (716, 1044),
    9: (770, 1044),
    10: (824, 1044),
    11: (878, 1044),
    12: (932, 1044),
}

# Bottom-Left auxiliary action bar (`MultiBarBottomLeftButton1..12`, global slots 61..72)
# screen centers at 1920x1080 (uiScale ~0.91); always verified by mouse_focus_hash.
MULTI_BAR_BOTTOM_LEFT_POINTS = {
    1: (338, 976),
    2: (392, 976),
    3: (446, 976),
    4: (500, 976),
    5: (554, 976),
    6: (608, 976),
    7: (662, 976),
    8: (716, 976),
    9: (770, 976),
    10: (824, 976),
    11: (878, 976),
    12: (932, 976),
}

ACTION_BUTTON_HASHES = {
    i: name_hash(f'ActionButton{i}') for i in range(1, 13)
}
MULTI_BAR_BOTTOM_LEFT_HASHES = {
    i: name_hash(f'MultiBarBottomLeftButton{i}') for i in range(1, 13)
}


def action_bar_slot_target(slot, *, bar=None):
    """Resolve an action bar slot to `(frame_name, frame_hash, default_screen_xy)`.

    Supports:
      - Bar 1 (`bar=1` or `1 <= slot <= 12`): `ActionButton1..12`
      - Bar 2 (`bar=2` or `61 <= slot <= 72`): `MultiBarBottomLeftButton1..12`
    """
    slot = int(slot)
    if bar == 2 or (bar is None and 61 <= slot <= 72):
        btn_idx = (slot - 60) if slot >= 61 else slot
        if not (1 <= btn_idx <= 12):
            raise ValueError(f'Bar 2 button index out of range: slot={slot}')
        return (
            f'MultiBarBottomLeftButton{btn_idx}',
            MULTI_BAR_BOTTOM_LEFT_HASHES[btn_idx],
            MULTI_BAR_BOTTOM_LEFT_POINTS[btn_idx],
        )
    if bar in (None, 1) and 1 <= slot <= 12:
        return (
            f'ActionButton{slot}',
            ACTION_BUTTON_HASHES[slot],
            ACTION_BUTTON_POINTS[slot],
        )
    raise ValueError(f'Unsupported action bar slot={slot} bar={bar}')


def _defend_if_ambushed(runtime, state, ambush, nova, action_bar):
    if not state.get('combat') or state.get('dead'):
        return state, False
    out = handle_ambush(
        state,
        'spellbook_operation',
        ambush_state=ambush,
        read=lambda: runtime.read(allow_ui_open=True),
        send=runtime.send_key,
        running=lambda: runtime.running,
        multiple=runtime.multiple_attackers,
        nova_tracker=nova,
        action_bar=action_bar,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    return out['state'], True


def inspect_spellbook(runtime, *, tabs=(1, 2, 3, 4), action_bar=None):
    """Open Spellbook (`P`), capture each skill-line tab screenshot, and close cleanly."""
    bar = action_bar or ActionBarConfig()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)
    state = runtime.wait_ready(allow_ui_open=True)
    rec = dict(result='init', tabs_captured=[], shots=[], ambushed=False)

    if state['dead']:
        rec.update(result='player_dead', final=state)
        return rec
    if state['combat']:
        state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
        rec['ambushed'] = True
        if state['dead'] or state['combat']:
            rec.update(result='combat_interrupted', final=state)
            return rec

    runtime.phase('spellbook_inspect')
    runtime.tap_key(VK_P)
    runtime.sleep(0.25)

    def strip_nudge(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    def active():
        return runtime.running and runtime.can_send_input()

    try:
        state = runtime.read(allow_ui_open=True)
        runtime.io.capture(runtime.telemetry.capture, 'spellbook_initial.png')
        rec['shots'].append(str(runtime.io.directory / 'spellbook_initial.png'))

        for idx in tabs:
            state = runtime.read(allow_ui_open=True)
            if state['combat'] or state['dead']:
                break
            pt = SPELLBOOK_TAB_POINTS.get(idx)
            if pt is None:
                continue
            tab_hash = name_hash(f'SpellBookSkillLineTab{idx}')
            res = aim_and_click(
                screen_to_raw_ui(*pt),
                read=lambda: runtime.read(allow_ui_open=True),
                move_rel=runtime.move_mouse_rel,
                click=lambda: runtime.click_mouse('left'),
                active=active,
                focus_check=lambda s, h=tab_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and not s.get('dead'),
                tolerance=16.0,
                budget=3.5,
                strip_nudge=strip_nudge,
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            entry = dict(tab=idx, ok=res.ok, reason=res.reason, cursor=(res.state.get('ui_cursor_x'), res.state.get('ui_cursor_y')), focus=res.state.get('mouse_focus_hash'))
            if res.ok:
                runtime.sleep(0.18)
                fname = f'spellbook_tab_{idx}.png'
                runtime.io.capture(runtime.telemetry.capture, fname)
                entry['shot'] = str(runtime.io.directory / fname)
                rec['shots'].append(entry['shot'])
            rec['tabs_captured'].append(entry)
    finally:
        # Always close Spellbook before leaving.
        try:
            if runtime.can_send_input(require_fresh=False):
                runtime.tap_key(VK_P, require_fresh=False)
                runtime.sleep(0.15)
        except Exception:
            pass

    state = runtime.wait_ready(allow_ui_open=True)
    if state['combat'] and not state['dead']:
        state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
        rec['ambushed'] = True
    rec.update(result='completed' if not state['dead'] else 'player_dead', final=state)
    return rec


def bind_spells_to_bar(runtime, bindings, *, action_bar=None):
    """Drag one or more spells from Spellbook onto ActionBar slots via verified UI focus.

    Each item in `bindings` is a dict:
      `tab` (1..4), `spell_button` (1..12), `slot` (1..12),
      plus optional `tab_xy`, `spell_xy`, `slot_xy` screen pixel overrides.
    """
    bar = action_bar or ActionBarConfig()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)
    # Nudge off telemetry strip if a prior cursor left the gauntlet on y~260..295.
    try:
        runtime.read(allow_ui_open=True)
    except RuntimeError as exc:
        if str(exc) == 'capture interrupted' and runtime.telemetry.display_check()['ready']:
            runtime.input_backend.move_mouse_rel(0, -28)
            runtime.sleep(0.08)

    state = runtime.wait_ready(allow_ui_open=True)
    rec = dict(result='init', bindings=[], ambushed=False)

    if state['dead'] or state['combat']:
        if state['combat'] and not state['dead']:
            state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
            rec['ambushed'] = True
        if state['dead'] or state['combat']:
            rec.update(result='invalid_start_state', final=state)
            return rec

    runtime.phase('spellbook_bind')
    runtime.tap_key(VK_P)
    runtime.sleep(0.25)

    def strip_nudge(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    def active():
        return runtime.running and runtime.can_send_input(require_fresh=False)

    def safe_move_rel(dx, dy):
        runtime.move_mouse_rel(dx, dy, require_fresh=False)

    all_ok = True
    try:
        for item in bindings:
            state = runtime.wait_ready(allow_ui_open=True)
            if state['combat'] or state['dead']:
                all_ok = False
                break
            tab = int(item['tab'])
            spell_btn = int(item['spell_button'])
            slot = int(item['slot'])
            bar_num = item.get('bar')
            dst_name, dst_hash, default_slot_xy = action_bar_slot_target(slot, bar=bar_num)
            tab_xy = tuple(item.get('tab_xy') or SPELLBOOK_TAB_POINTS[tab])
            spell_xy = tuple(item.get('spell_xy') or SPELL_BUTTON_POINTS[spell_btn])
            slot_xy = tuple(item.get('slot_xy') or default_slot_xy)

            tab_hash = name_hash(f'SpellBookSkillLineTab{tab}')
            tab_res = aim_and_click(
                screen_to_raw_ui(*tab_xy),
                read=lambda: runtime.read(allow_ui_open=True),
                move_rel=safe_move_rel,
                click=lambda: runtime.click_mouse('left'),
                active=active,
                focus_check=lambda s, h=tab_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and not s.get('dead'),
                tolerance=16.0,
                budget=5.0,
                strip_nudge=strip_nudge,
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            if not tab_res.ok:
                all_ok = False
                rec['bindings'].append(dict(item=item, ok=False, stage='tab', reason=tab_res.reason,
                                            cursor=(tab_res.state.get('ui_cursor_x'), tab_res.state.get('ui_cursor_y')),
                                            focus=tab_res.state.get('mouse_focus_hash')))
                continue
            runtime.sleep(0.18)

            src_hash = name_hash(f'SpellButton{spell_btn}')
            drag_res = drag_ui_to_ui(
                screen_to_raw_ui(*spell_xy),
                screen_to_raw_ui(*slot_xy),
                read=lambda: runtime.read(allow_ui_open=True),
                move_rel=safe_move_rel,
                mouse_button=runtime.input_backend.mouse_button,
                active=active,
                start_focus_check=lambda s, h=src_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and not s.get('dead'),
                end_focus_check=lambda s, h=dst_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and not s.get('dead'),
                tolerance=14.0,
                budget=8.0,
                strip_nudge=strip_nudge,
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            rec['bindings'].append(dict(
                item=item,
                dst_frame=dst_name,
                ok=drag_res.ok,
                stage='drag',
                reason=drag_res.reason,
                steps=drag_res.steps,
                cursor=(drag_res.state.get('ui_cursor_x'), drag_res.state.get('ui_cursor_y')),
                focus=drag_res.state.get('mouse_focus_hash'),
            ))
            if not drag_res.ok:
                all_ok = False
    finally:
        try:
            if runtime.can_send_input(require_fresh=False):
                runtime.tap_key(VK_P, require_fresh=False)
                runtime.sleep(0.20)
        except Exception:
            pass

    runtime.io.capture(runtime.telemetry.capture, 'after_bind.png')
    rec['shot'] = str(runtime.io.directory / 'after_bind.png')
    state = runtime.wait_ready(allow_ui_open=True)
    if state['combat'] and not state['dead']:
        state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
        rec['ambushed'] = True
    rec.update(result='bound' if (all_ok and not state['dead']) else 'partial_or_failed', final=state)
    return rec
