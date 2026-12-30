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
    1: (338, 987),
    2: (392, 987),
    3: (446, 987),
    4: (500, 987),
    5: (554, 987),
    6: (608, 987),
    7: (662, 987),
    8: (716, 987),
    9: (770, 987),
    10: (824, 987),
    11: (878, 987),
    12: (932, 987),
}

# Bottom-Right auxiliary action bar (`MultiBarBottomRightButton1..12`, global slots 49..60;
# slot 49 = Shift+1 Wand Shoot) screen centers at 1920x1080 (uiScale ~0.91).
MULTI_BAR_BOTTOM_RIGHT_POINTS = {
    i: (1010 + (i - 1) * 54, 987) for i in range(1, 13)
}

ACTION_BUTTON_HASHES = {
    i: name_hash(f'ActionButton{i}') for i in range(1, 13)
}
MULTI_BAR_BOTTOM_LEFT_HASHES = {
    i: name_hash(f'MultiBarBottomLeftButton{i}') for i in range(1, 13)
}
MULTI_BAR_BOTTOM_RIGHT_HASHES = {
    i: name_hash(f'MultiBarBottomRightButton{i}') for i in range(1, 13)
}

# Mage conjured water & food item IDs across Lv1-Lv80 in descending rank order
# (verified against WotLK 3.3.5a / AzerothCore item_template).
# Dual-restore Mana refreshments (Strudel / Pie / Biscuit) sit at the top of both tables.
CONJURED_WATER_ITEM_IDS = (
    43523,  # Conjured Mana Strudel (Lv80)
    43518,  # Conjured Mana Pie (Lv74)
    34062,  # Conjured Mana Biscuit (Lv65)
    22018,  # Conjured Glacier Water (Lv65)
    30703,  # Conjured Mountain Spring Water (Lv60)
    8079,   # Conjured Crystal Water (Lv55)
    8078,   # Conjured Sparkling Water (Lv45)
    8077,   # Conjured Mineral Water (Lv35)
    3772,   # Conjured Spring Water (Lv25)
    2136,   # Conjured Purified Water (Lv15)
    2288,   # Conjured Fresh Water (Lv5)
    5350,   # Conjured Water (Lv1)
)
CONJURED_FOOD_ITEM_IDS = (
    43523,  # Conjured Mana Strudel (Lv80)
    43518,  # Conjured Mana Pie (Lv74)
    34062,  # Conjured Mana Biscuit (Lv65)
    22019,  # Conjured Croissant (Lv65)
    22895,  # Conjured Cinnamon Roll (Lv55)
    8076,   # Conjured Sweet Roll (Lv45)
    8075,   # Conjured Sourdough (Lv35)
    1487,   # Conjured Pumpernickel (Lv25)
    1114,   # Conjured Rye (Lv15 / Conjure Food R3)
    1113,   # Conjured Bread (Lv5 / Conjure Food R2)
    5349,   # Conjured Muffin (Lv1 / Conjure Food R1)
)
# Action bar slots matching WowProbeLive.lua GetActionCount(9) / GetActionCount(10):
#   Slot 9  -> ActionButton9  (key '9', DB button=8) -> Conjured Water
#   Slot 10 -> ActionButton10 (key '0', DB button=9) -> Conjured Food
CONJURED_WATER_ACTION_SLOT = 9
CONJURED_FOOD_ACTION_SLOT = 10


def build_sync_consumable_slot_command(kind, *, slot=None, item_ids=None):
    """Build a bounded (<=240 char) out-of-combat `/run` command that binds the highest-rank
    conjured water or food currently in bags onto the designated Bar 1 action slot.

    Only touches the requested slot (Slot 9 water / Slot 10 food) and clears cursor
    immediately (`ClearCursor()`, never destroys items).
    """
    kind_norm = str(kind or '').strip().lower()
    if kind_norm == 'water':
        eff_slot = CONJURED_WATER_ACTION_SLOT if slot is None else int(slot)
        eff_ids = CONJURED_WATER_ITEM_IDS if item_ids is None else tuple(int(i) for i in item_ids)
    elif kind_norm == 'food':
        eff_slot = CONJURED_FOOD_ACTION_SLOT if slot is None else int(slot)
        eff_ids = CONJURED_FOOD_ITEM_IDS if item_ids is None else tuple(int(i) for i in item_ids)
    else:
        raise ValueError(f'kind must be "water" or "food", got {kind!r}')
    if not (1 <= eff_slot <= 12):
        raise ValueError(f'action slot must be in 1..12, got {eff_slot}')
    id_csv = ','.join(str(i) for i in eff_ids)
    cmd = (
        f'/run if not InCombatLockdown()then '
        f'for _,i in ipairs({{{id_csv}}})do '
        f'if GetItemCount(i)>0 then PickupItem(i)PlaceAction({eff_slot})ClearCursor()break end end end'
    )
    if len(cmd) > 250:
        raise ValueError(f'sync command exceeds 250-char WoW chat limit ({len(cmd)} chars)')
    return cmd


def sync_conjured_consumables_to_bar(runtime, state=None, *, sync_water=True, sync_food=True,
                                     force=False,
                                     water_slot=CONJURED_WATER_ACTION_SLOT,
                                     food_slot=CONJURED_FOOD_ACTION_SLOT,
                                     water_item_ids=CONJURED_WATER_ITEM_IDS,
                                     food_item_ids=CONJURED_FOOD_ITEM_IDS,
                                     verify_timeout_s=1.5,
                                     chat_sender=None):
    """Auto-sync highest-rank conjured water (Slot 9 / key `9`) and/or food (Slot 10 / key `0`)
    when a newly learned rank leaves the action bar bound to an older item ID (`has_water=False`
    or `has_food=False`).

    Never touches Bar 1 slots 1..8, 11..12 or Bar 2 (slots 61..72). Aborts immediately if
    combat starts, player dies, or runtime lacks chat-input capability.
    """
    from .town import send_chat_command

    def _read():
        try:
            return runtime.read(allow_ui_open=True)
        except TypeError:
            return runtime.read()

    cur = state if state is not None else _read()
    rec = dict(
        ok=True,
        reason='already_synced',
        synced_water=False,
        synced_food=False,
        water_result='skipped',
        food_result='skipped',
        commands=[],
        after=cur,
    )
    if not getattr(runtime, 'running', True):
        rec.update(ok=False, reason='stopped')
        return rec
    if cur.get('dead') or cur.get('combat'):
        rec.update(ok=False, reason='dead_or_combat')
        return rec
    if cur.get('speed', 0) > 0 or cur.get('casting') or cur.get('game_menu'):
        rec.update(ok=False, reason='busy_or_ui_open')
        return rec

    has_tel = bool(cur.get('consumables_telemetry'))
    # Protocol v22 zero-chat short-circuit: inspect exact slot item IDs before waiting or opening chat.
    if not force and cur.get('consumable_sync_telemetry'):
        from .consumable_sync import build_v22_consumable_audit, plan_consumable_slot_sync
        v22_audit = build_v22_consumable_audit(
            _read,
            water_slot=water_slot,
            food_slot=food_slot,
            max_reads=30,
        )
        v22_plan = plan_consumable_slot_sync(
            v22_audit,
            water_slot=water_slot,
            food_slot=food_slot,
        )
        if v22_plan.get('ok'):
            planned_kinds = {a['kind'] for a in (v22_plan.get('actions') or ())}
            if not (sync_water and 'water' in planned_kinds) and not (sync_food and 'food' in planned_kinds):
                rec['reason'] = 'already_synced_v22'
                rec['v22_audit'] = v22_audit
                return rec
    need_water = bool(sync_water and (force or (has_tel and not cur.get('has_water'))))
    need_food = bool(sync_food and (force or (has_tel and not cur.get('has_food'))))
    # WowProbeLive refreshes action-bar item counts every ~1.0s; wait briefly before opening chat
    # so we never send a `/run` chat macro when Slot 9/10 is already bound to the conjured item.
    if not force and has_tel and (need_water or need_food):
        wait_until = runtime.clock() + 1.25
        while getattr(runtime, 'running', True) and runtime.clock() < wait_until:
            runtime.sleep(0.12)
            cur = _read()
            if cur.get('dead') or cur.get('combat'):
                rec.update(ok=False, reason='dead_or_combat', after=cur)
                return rec
            need_water = bool(sync_water and not cur.get('has_water'))
            need_food = bool(sync_food and not cur.get('has_food'))
            if not need_water and not need_food:
                rec['after'] = cur
                return rec
    if not need_water and not need_food:
        return rec

    sender = chat_sender
    if sender is None:
        if not (hasattr(runtime, 'type_text') and hasattr(runtime, 'tap_key')):
            rec.update(ok=False, reason='runtime_no_chat_input')
            return rec
        sender = send_chat_command

    def _close_lingering_chat():
        nonlocal cur
        if cur.get('chat_open') and hasattr(runtime, 'tap_key'):
            from .constants import VK_ESCAPE
            runtime.tap_key(VK_ESCAPE)
            runtime.sleep(0.15)
            cur = _read()

    def _sync_one(kind, slot, item_ids, tel_field):
        nonlocal cur
        cmd = build_sync_consumable_slot_command(kind, slot=slot, item_ids=item_ids)
        rec['commands'].append(cmd)
        chat_res = sender(runtime, cmd, wait_after_s=0.35)
        if isinstance(chat_res, dict) and chat_res.get('state') is not None:
            cur = chat_res['state']
        _close_lingering_chat()
        if not (isinstance(chat_res, dict) and chat_res.get('ok')):
            reason = (chat_res.get('reason') if isinstance(chat_res, dict) else 'chat_failed') or 'chat_failed'
            return False, f'chat_{reason}'
        if cur.get('dead') or cur.get('combat'):
            return False, 'combat_or_dead'
        if not cur.get('consumables_telemetry'):
            return True, 'sent_no_telemetry'
        if cur.get(tel_field):
            return True, 'synced'
        deadline = runtime.clock() + max(0.2, float(verify_timeout_s))
        while getattr(runtime, 'running', True) and runtime.clock() < deadline:
            runtime.sleep(0.08)
            cur = _read()
            if cur.get('dead') or cur.get('combat'):
                return False, 'combat_or_dead'
            if cur.get(tel_field):
                return True, 'synced'
        return False, 'still_missing'

    if need_water:
        ok_w, res_w = _sync_one('water', water_slot, water_item_ids, 'has_water')
        rec['synced_water'] = ok_w
        rec['water_result'] = res_w
        rec['after'] = cur
        if cur.get('dead') or cur.get('combat') or not getattr(runtime, 'running', True):
            rec.update(ok=False, reason='interrupted_after_water')
            return rec

    if need_food:
        ok_f, res_f = _sync_one('food', food_slot, food_item_ids, 'has_food')
        rec['synced_food'] = ok_f
        rec['food_result'] = res_f
        rec['after'] = cur
        if cur.get('dead') or cur.get('combat') or not getattr(runtime, 'running', True):
            rec.update(ok=False, reason='interrupted_after_food')
            return rec

    any_synced = rec['synced_water'] or rec['synced_food']
    all_wanted = (not need_water or rec['synced_water']) and (not need_food or rec['synced_food'])
    rec['ok'] = all_wanted
    rec['reason'] = 'synced' if all_wanted else ('partial_sync' if any_synced else 'no_matching_item_in_bags')
    return rec


def action_bar_slot_target(slot, *, bar=None):
    """Resolve an action bar slot to `(frame_name, frame_hash, default_screen_xy)`.

    Supports:
      - Bar 1 (`bar=1` or `1 <= slot <= 12`): `ActionButton1..12`
      - Bar 2 (`bar=2` or `61 <= slot <= 72`): `MultiBarBottomLeftButton1..12`
    """
    slot = int(slot)
    if bar == 3 or (bar is None and 49 <= slot <= 60):
        btn_idx = (slot - 48) if slot >= 49 else slot
        if not (1 <= btn_idx <= 12):
            raise ValueError(f'Bar 3 button index out of range: slot={slot}')
        return (
            f'MultiBarBottomRightButton{btn_idx}',
            MULTI_BAR_BOTTOM_RIGHT_HASHES[btn_idx],
            MULTI_BAR_BOTTOM_RIGHT_POINTS[btn_idx],
        )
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
        attacker_count=getattr(runtime, 'attacker_count', None),
        recently_killed_guids=getattr(runtime, 'recently_killed_guids', None),
        nova_tracker=nova,
        action_bar=action_bar,
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    return out['state'], True


def inspect_spellbook(runtime, *, tabs=(1, 2, 3, 4), action_bar=None, allow_ghost=False):
    """Open Spellbook (`P`), capture each skill-line tab screenshot, and close cleanly."""
    bar = action_bar or ActionBarConfig()
    ambush = AmbushResponse(clock=runtime.clock)
    nova = NovaTracker(bar.nova_cooldown_s)
    state = runtime.wait_ready(allow_ui_open=True)
    rec = dict(result='init', tabs_captured=[], shots=[], ambushed=False)

    if state['dead'] and not allow_ghost:
        rec.update(result='player_dead', final=state)
        return rec
    if state['combat']:
        state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
        rec['ambushed'] = True
        if (state['dead'] and not allow_ghost) or state['combat']:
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
            if state['combat'] or (state['dead'] and not allow_ghost):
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
                focus_check=lambda s, h=tab_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and (allow_ghost or not s.get('dead')),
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
    rec.update(result='completed' if (allow_ghost or not state['dead']) else 'player_dead', final=state)
    return rec


def bind_spells_to_bar(runtime, bindings, *, action_bar=None, allow_ghost=False):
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

    if (state['dead'] and not allow_ghost) or state['combat']:
        if state['combat'] and not state['dead']:
            state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
            rec['ambushed'] = True
        if (state['dead'] and not allow_ghost) or state['combat']:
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
            if state['combat'] or (state['dead'] and not allow_ghost):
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
                focus_check=lambda s, h=tab_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and (allow_ghost or not s.get('dead')),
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
                start_focus_check=lambda s, h=src_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and (allow_ghost or not s.get('dead')),
                end_focus_check=lambda s, h=dst_hash: s.get('mouse_focus_hash') == h and not s.get('combat') and (allow_ghost or not s.get('dead')),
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
            else:
                st_post = runtime.read(allow_ui_open=True)
                if st_post.get('cursor_busy'):
                    from .action_bar_sync import _clear_displaced_cursor_zero_chat
                    _clear_displaced_cursor_zero_chat(runtime, deadline=runtime.clock() + 3.0)
    finally:
        try:
            if runtime.can_send_input(require_fresh=False):
                runtime.tap_key(VK_P, require_fresh=False)
                runtime.sleep(0.20)
                st_cur = runtime.read(allow_ui_open=True)
                if st_cur.get('cursor_busy'):
                    from .action_bar_sync import _clear_displaced_cursor_zero_chat
                    _clear_displaced_cursor_zero_chat(runtime, deadline=runtime.clock() + 3.0)
        except Exception:
            pass

    runtime.io.capture(runtime.telemetry.capture, 'after_bind.png')
    rec['shot'] = str(runtime.io.directory / 'after_bind.png')
    state = runtime.wait_ready(allow_ui_open=True)
    if state['combat'] and not state['dead']:
        state, _ = _defend_if_ambushed(runtime, state, ambush, nova, bar)
        rec['ambushed'] = True
    rec.update(result='bound' if (all_ok and (allow_ghost or not state['dead'])) else 'partial_or_failed', final=state)
    return rec
