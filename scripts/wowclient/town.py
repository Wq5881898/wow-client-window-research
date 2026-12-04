"""Modular town services: verified NPC interaction, repair, bag audit, vendor selling, and spell training.

Strictly adheres to the read-only Lua + external keyboard/mouse input boundary:
  - Uses normal user `/targetexact <NPC>` and strictly read-only `/run print(...)` chat queries.
  - Every UI click and world NPC right-click is gated by closed-loop relative cursor servo
    (`wowclient.cursor`) with advancing-frame `mouse_focus_hash` or `mouseover_guid` verification.
  - Never presses `Esc` (closes frames via verified `*CloseButton` focus clicks).
  - Keeps all world scan points outside the 7px telemetry strip avoidance band.
"""
from client_live_state import name_hash
from client_timed_key import TimedKey

from .constants import VK_RETURN, ZERO_GUID
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui, uiparent_to_raw_ui
from .navigation import turn_to

# Canonical top-left UIParent button coordinates (uiScale-invariant via `uiparent_to_raw_ui`),
# measured directly from live 1920x1080 frames (`trainer_gossip.png`, `repair_scale.png`, `train_scale.png`).
# Every click is still strictly gated by live `mouse_focus_hash` before submission.
UIPARENT_MERCHANT_REPAIR_ALL = (149, 491)
UIPARENT_MERCHANT_REPAIR_ALL_ALT = (149, 495)
UIPARENT_MERCHANT_CLOSE = (333, 127)
UIPARENT_GOSSIP_BTN_1 = (101, 261)
UIPARENT_GOSSIP_BTN_2 = (101, 301)
UIPARENT_GOSSIP_BTN_3 = (101, 318)
UIPARENT_GOSSIP_CLOSE = (343, 133)
UIPARENT_TRAINER_FILTER_ARROW = (332, 179)
UIPARENT_TRAINER_FILTER_UNAVAIL = (260, 230)
UIPARENT_TRAINER_FILTER_UNAVAIL_ALT = (260, 218)
UIPARENT_TRAINER_SKILL_1 = (132, 211)
UIPARENT_TRAINER_SKILL_2 = (132, 228)
UIPARENT_TRAINER_SKILL_3 = (132, 244)
UIPARENT_TRAINER_TRAIN_BTN = (226, 532)
UIPARENT_TRAINER_CLOSE = (340, 127)

# Safe world scan grids (all y <= 600 so cursor stays strictly above telemetry strip raw_y 286..318).
# At (.4140,.6572) facing 1.10 (NW), Kurran Steele stands near screen center (960, 520).
KURRAN_SCAN_POINTS = (
    (960, 520), (1020, 520), (900, 520), (960, 460),
    (1120, 540), (840, 520), (1040, 560), (900, 560),
    (1280, 550), (1440, 550), (1560, 550), (760, 520),
    (960, 580), (1080, 580),
)

ZALDIMAR_SCAN_POINTS = (
    (1060, 540), (1060, 480), (1020, 520), (1100, 520),
    (960, 520), (960, 460), (1140, 520), (1060, 580),
    (900, 520), (1200, 520),
)


def _strip_nudge(runtime):
    return lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False)


def _active_ui(runtime):
    return lambda: runtime.running and runtime.can_send_input()


def _read_advancing(runtime, timeout=1.5):
    """Read a fresh advancing frame while allowing transient FrameGuard recovery after typing."""
    deadline = runtime.clock() + timeout
    while runtime.running and runtime.clock() < deadline:
        try:
            return runtime.read(allow_ui_open=True)
        except RuntimeError as exc:
            if str(exc) == 'waiting for advancing game frames':
                runtime.sleep(0.04)
                continue
            raise
    return runtime.read(allow_ui_open=True)


def send_chat_command(runtime, text, *, wait_after_s=0.35, chunk_size=10):
    """Send a normal chat command (e.g. `/targetexact` or read-only `/run print(...)`).

    Verifies `chat_open` transitions to `True` before typing and back to `False` after Enter.
    Uses `chunk_size=10` (~0.32s per chunk) so FrameGuard's freshness window is never exceeded.
    """
    state = runtime.wait_ready(allow_ui_open=True)
    if state['dead'] or state['combat'] or state.get('game_menu'):
        return dict(ok=False, reason='unsafe_for_chat', state=state)

    # Clear any stale pre-existing open chat input box first so our command starts clean.
    if state.get('chat_open'):
        runtime.tap_key(VK_RETURN)
        end = runtime.clock() + 1.5
        while runtime.running and runtime.clock() < end:
            state = _read_advancing(runtime)
            if not state.get('chat_open'):
                break
            runtime.sleep(0.04)

    if not state.get('chat_open'):
        runtime.tap_key(VK_RETURN)
        end = runtime.clock() + 1.5
        while runtime.running and runtime.clock() < end:
            state = _read_advancing(runtime)
            if state.get('chat_open'):
                break
            runtime.sleep(0.04)
        if not state.get('chat_open'):
            return dict(ok=False, reason='chat_did_not_open', state=state)

    for idx in range(0, len(text), chunk_size):
        if not runtime.running:
            return dict(ok=False, reason='interrupted', state=runtime.latest)
        state = _read_advancing(runtime)
        if state['dead'] or state['combat']:
            return dict(ok=False, reason='interrupted_by_combat', state=state)
        runtime.type_text(text[idx:idx + chunk_size])
        runtime.sleep(0.02)

    _read_advancing(runtime)
    runtime.tap_key(VK_RETURN)
    end = runtime.clock() + 1.8
    while runtime.running and runtime.clock() < end:
        state = _read_advancing(runtime)
        if not state.get('chat_open'):
            break
        runtime.sleep(0.04)

    if wait_after_s > 0:
        runtime.sleep(wait_after_s)
        state = _read_advancing(runtime)

    return dict(ok=not state.get('chat_open'), reason='sent' if not state.get('chat_open') else 'chat_still_open', state=state)


def click_named_button(runtime, target_xy, button_name, *, button='left',
                       coord_space='uiparent', budget=5.0, max_steps=38,
                       tolerance=3.5, inspect=False):
    """Aim via closed-loop relative cursor servo, verify `mouse_focus_hash`, and click once."""
    expected_hash = name_hash(button_name)
    cur_state = _read_advancing(runtime)
    raw_xy = (
        uiparent_to_raw_ui(*target_xy, cur_state)
        if coord_space == 'uiparent'
        else screen_to_raw_ui(*target_xy)
    )
    res = aim_and_click(
        raw_xy,
        read=lambda: _read_advancing(runtime),
        move_rel=runtime.move_mouse_rel,
        click=lambda: runtime.click_mouse(button, hold_s=0.05),
        active=_active_ui(runtime),
        focus_check=lambda s: s.get('mouse_focus_hash') == expected_hash and not s['combat'] and not s['dead'],
        inspect=inspect,
        tolerance=tolerance,
        max_steps=max_steps,
        budget=budget,
        strip_nudge=_strip_nudge(runtime),
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    return dict(
        ok=res.ok,
        reason=res.reason,
        button_name=button_name,
        expected_hash=expected_hash,
        observed_hash=res.state.get('mouse_focus_hash') if res.state else None,
        cursor=[res.state.get('ui_cursor_x'), res.state.get('ui_cursor_y')] if res.state else None,
        target_raw=list(raw_xy),
        steps=res.steps,
        clicked=res.clicked,
        state=res.state,
    )


def interact_with_target_npc(runtime, npc_name, *, face_heading=None,
                             scan_points=KURRAN_SCAN_POINTS,
                             budget=10.0, lease_type=TimedKey):
    """Target `npc_name` via `/targetexact`, hover until `mouseover_guid` matches, and right-click."""
    runtime.phase('town_target_npc')
    expected_hash = name_hash(npc_name)
    chat_res = send_chat_command(runtime, f'/targetexact {npc_name}', wait_after_s=0.30)
    if not chat_res['ok']:
        return dict(ok=False, reason='target_chat_' + chat_res['reason'], state=chat_res['state'])

    state = chat_res['state']
    if (not state.get('target_exists')
            or state.get('target_guid', ZERO_GUID) == ZERO_GUID
            or state.get('target_name_hash') != expected_hash):
        return dict(
            ok=False,
            reason='target_not_matched',
            expected_hash=expected_hash,
            observed_hash=state.get('target_name_hash'),
            state=state,
        )

    target_guid = state['target_guid']
    if face_heading is not None:
        turn_to(
            face_heading,
            state,
            read=lambda: _read_advancing(runtime),
            send=runtime.send_key,
            allowed=lambda s: runtime.running and not s['dead'] and not s['combat'] and not s['chat_open'] and not s['game_menu'],
            tolerance=0.14,
            timeout=2.5,
            clock=runtime.clock,
            lease_type=lease_type,
        )
        state = runtime.read(allow_ui_open=True)

    runtime.phase('town_interact_npc')
    runtime.io.capture(runtime.telemetry.capture, 'interact_before.png')
    deadline = runtime.clock() + budget
    attempts = []

    def hovered_npc(s):
        return bool(
            not s['dead']
            and not s['combat']
            and (
                (s.get('mouseover_exists') and s.get('mouseover_guid') == target_guid)
                or s.get('cursor_name_hash') == expected_hash
            )
        )

    for sx, sy in scan_points:
        rem = deadline - runtime.clock()
        if not runtime.running or rem <= 0.35:
            break
        aim_res = aim_ui_point(
            screen_to_raw_ui(sx, sy),
            read=lambda: _read_advancing(runtime),
            move_rel=runtime.move_mouse_rel,
            active=_active_ui(runtime),
            focus_check=hovered_npc,
            tolerance=14.0,
            max_steps=30,
            budget=min(2.6, rem),
            strip_nudge=_strip_nudge(runtime),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        attempts.append(dict(point=[sx, sy], ok=aim_res.ok, reason=aim_res.reason, steps=aim_res.steps))
        if aim_res.ok or hovered_npc(aim_res.state):
            runtime.click_mouse('right', hold_s=0.05)
            runtime.sleep(0.45)
            after = _read_advancing(runtime)
            return dict(
                ok=True,
                reason='interacted',
                npc_name=npc_name,
                target_guid=target_guid,
                point=[sx, sy],
                attempts=attempts,
                state=after,
            )

    return dict(
        ok=False,
        reason='npc_hover_not_found',
        npc_name=npc_name,
        target_guid=target_guid,
        attempts=attempts,
        state=runtime.latest,
    )


def repair_and_audit_at_merchant(runtime, *, npc_name='Kurran Steele',
                                 face_heading=1.10,
                                 scan_points=KURRAN_SCAN_POINTS,
                                 close_after=True, lease_type=TimedKey):
    """Interact with repair merchant, click Repair All Items, and capture read-only durability & bag audit."""
    rec = dict(result='init', npc_name=npc_name, interact=None, repair=None, audit_queries=[], close=None)
    inter = rec['interact'] = interact_with_target_npc(
        runtime,
        npc_name,
        face_heading=face_heading,
        scan_points=scan_points,
        lease_type=lease_type,
    )
    if not inter['ok']:
        rec['result'] = 'interact_' + inter['reason']
        rec['final'] = inter.get('state', runtime.latest)
        return rec

    runtime.io.capture(runtime.telemetry.capture, 'merchant_opened.png')
    before_state = inter['state']
    rec['money_before'] = before_state.get('money', 0)

    # Read-only merchant & repair cost check.
    q_cost = send_chat_command(
        runtime,
        '/run print("MCHK",MerchantFrame:IsShown(),UnitName("npc"),CanMerchantRepair(),GetRepairAllCost(),GetMoney())',
        wait_after_s=0.35,
    )
    rec['audit_queries'].append(dict(kind='merchant_check', ok=q_cost['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'merchant_check.png')

    # Click verified MerchantRepairAllButton (top-edge target (149, 491) -> screen y=629, raw_y=320.7,
    # keeping cursor gauntlet cleanly above the y=664..672 telemetry strip).
    runtime.phase('town_repair_all')
    rep = None
    for rep_xy in (UIPARENT_MERCHANT_REPAIR_ALL, UIPARENT_MERCHANT_REPAIR_ALL_ALT, (152, 492)):
        rep = click_named_button(
            runtime,
            rep_xy,
            'MerchantRepairAllButton',
            button='left',
            budget=5.0,
        )
        if rep['ok']:
            break
    rec['repair'] = rep
    runtime.sleep(0.45)
    after_rep = _read_advancing(runtime)
    rec['money_after_repair'] = after_rep.get('money', 0)
    rec['repair_cost_delta'] = rec['money_before'] - rec['money_after_repair']
    runtime.io.capture(runtime.telemetry.capture, 'merchant_repaired.png')

    # Read-only durability + Action Bar 1..8 rank + bag contents audit (all <=215 chars).
    q_dur = send_chat_command(
        runtime,
        '/run local t={};for s=1,19 do local c,m=GetInventoryItemDurability(s);if m then t[#t+1]=s..":"..c.."/"..m end end;print("DUR",table.concat(t," "))',
        wait_after_s=0.35,
    )
    rec['audit_queries'].append(dict(kind='durability', ok=q_dur['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'audit_durability.png')

    q_bar = send_chat_command(
        runtime,
        '/run local b={};for s=1,8 do local t,i=GetActionInfo(s);local n,r="","";if t=="spell" then n,r=GetSpellName(i,"spell") end;b[s]=s..":"..(n or "").."("..(r or "")..")" end;print("BAR",table.concat(b,"|"))',
        wait_after_s=0.35,
    )
    rec['audit_queries'].append(dict(kind='action_bar_1_8', ok=q_bar['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'audit_action_bar.png')

    for bag_idx in range(5):
        q_bag = send_chat_command(
            runtime,
            f'/run local t={{}};for s=1,16 do local l=GetContainerItemLink({bag_idx},s);if l then local _,_,q=GetItemInfo(l);t[#t+1]=s.."q"..(q or 0).."#"..(l:match("item:(%d+)") or 0) end end;print("B{bag_idx}",table.concat(t," "))',
            wait_after_s=0.35,
        )
        rec['audit_queries'].append(dict(kind=f'bag_{bag_idx}', ok=q_bag['ok']))
        runtime.io.capture(runtime.telemetry.capture, f'audit_bag_{bag_idx}.png')

    if close_after:
        rec['close'] = click_named_button(runtime, UIPARENT_MERCHANT_CLOSE, 'MerchantFrameCloseButton', budget=4.5)
        runtime.sleep(0.25)

    final_state = _read_advancing(runtime)
    rec['final'] = final_state
    rec['result'] = 'repaired_and_audited' if rep['ok'] else ('repair_button_' + rep['reason'])
    return rec


def train_at_mage_trainer(runtime, *, npc_name='Zaldimar Wefhellt',
                          face_heading=1.60,
                          scan_points=ZALDIMAR_SCAN_POINTS,
                          max_trains=10, close_after=True,
                          lease_type=TimedKey):
    """Interact with Mage Trainer, open training list, train available spells, and audit action bar 1..8."""
    rec = dict(result='init', npc_name=npc_name, interact=None, gossip=None, trained=[], queries=[], close=None)
    inter = rec['interact'] = interact_with_target_npc(
        runtime,
        npc_name,
        face_heading=face_heading,
        scan_points=scan_points,
        lease_type=lease_type,
    )
    if not inter['ok']:
        rec['result'] = 'interact_' + inter['reason']
        rec['final'] = inter.get('state', runtime.latest)
        return rec

    runtime.io.capture(runtime.telemetry.capture, 'trainer_gossip.png')

    # Click "I am interested in mage training."
    # In WoW 3.3.5a GossipFrame.lua, a quest occupies GossipTitleButton1 and a hidden
    # spacer occupies GossipTitleButton2, placing the first gossip option on GossipTitleButton3
    # at UIParent (101, 301). When no quest is listed, the first option is GossipTitleButton1
    # at UIParent (101, 261). Never click the second gossip option ("unlearn my Talents").
    runtime.phase('town_open_trainer')
    gossip_res = None
    gossip_attempts = []
    for xy_pt, bname in (
        (UIPARENT_GOSSIP_BTN_2, 'GossipTitleButton3'),
        ((UIPARENT_GOSSIP_BTN_2[0], UIPARENT_GOSSIP_BTN_2[1] - 4), 'GossipTitleButton3'),
    ):
        cand = click_named_button(runtime, xy_pt, bname, budget=4.5)
        gossip_attempts.append(dict(
            button_name=bname,
            ok=cand['ok'],
            reason=cand['reason'],
            expected_hash=cand['expected_hash'],
            observed_hash=cand.get('observed_hash'),
            cursor=cand.get('cursor'),
            target_raw=cand.get('target_raw'),
        ))
        if cand['ok']:
            gossip_res = cand
            break
    rec['gossip_attempts'] = gossip_attempts
    rec['gossip'] = gossip_res
    if not gossip_res or not gossip_res['ok']:
        rec['result'] = 'gossip_button_not_focused'
        rec['final'] = _read_advancing(runtime)
        return rec

    runtime.sleep(0.45)
    runtime.io.capture(runtime.telemetry.capture, 'trainer_list_before.png')

    # Read-only print of all currently available spells at the trainer (<=220 chars).
    q_avail = send_chat_command(
        runtime,
        '/run local t={};for i=1,GetNumTrainerServices() do local n,r,s=GetTrainerServiceInfo(i);if s=="available" then t[#t+1]=i..":"..n.."("..(r or "")..")" end end;print("AVAIL",#t,table.concat(t,"|"))',
        wait_after_s=0.35,
    )
    rec['queries'].append(dict(kind='avail_before', ok=q_avail['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'trainer_avail_before.png')

    # Hide unavailable (red) trainer services via the standard Filter dropdown so all
    # available spells across every school (Arcane / Fire / Frost) rise to Skill1..N.
    runtime.phase('town_filter_trainer')
    filt_open = click_named_button(runtime, UIPARENT_TRAINER_FILTER_ARROW, 'ClassTrainerFrameFilterDropDownButton', budget=4.0)
    filt_unavail = None
    if filt_open['ok']:
        runtime.sleep(0.25)
        for u_xy in (UIPARENT_TRAINER_FILTER_UNAVAIL, UIPARENT_TRAINER_FILTER_UNAVAIL_ALT, (260, 242)):
            cand = click_named_button(runtime, u_xy, 'DropDownList1Button2', budget=3.0)
            filt_unavail = cand
            if cand['ok']:
                break
        runtime.sleep(0.35)
        runtime.io.capture(runtime.telemetry.capture, 'trainer_filtered.png')
    rec['filter'] = dict(open=filt_open, hide_unavailable=filt_unavail)

    # Train top available spell iteratively while money decreases.
    # In 3.3.5a ClassTrainerFrame, Skill1 is the first visible service row (fallback Skill2/Skill3).
    runtime.phase('town_train_spells')
    skill_candidates = (
        (UIPARENT_TRAINER_SKILL_1, 'ClassTrainerSkill1'),
        (UIPARENT_TRAINER_SKILL_2, 'ClassTrainerSkill2'),
        (UIPARENT_TRAINER_SKILL_3, 'ClassTrainerSkill3'),
    )
    for step in range(max_trains):
        before_st = _read_advancing(runtime)
        before_money = before_st.get('money', 0)
        sel = None
        btn = None
        after_money = before_money
        spent = 0

        for skill_xy, skill_name in skill_candidates:
            sel = click_named_button(runtime, skill_xy, skill_name, budget=3.5)
            if not sel['ok']:
                continue
            runtime.sleep(0.20)
            btn = click_named_button(runtime, UIPARENT_TRAINER_TRAIN_BTN, 'ClassTrainerTrainButton', budget=4.5)
            runtime.sleep(0.45)
            after_st = _read_advancing(runtime)
            after_money = after_st.get('money', 0)
            spent = before_money - after_money
            if spent > 0:
                break

        rec['trained'].append(dict(
            step=step + 1,
            select_ok=bool(sel and sel['ok']),
            select_button=sel['button_name'] if sel else None,
            button_ok=bool(btn and btn['ok']),
            button_reason=btn['reason'] if btn else 'no_skill_focused',
            money_before=before_money,
            money_after=after_money,
            spent=spent,
        ))
        if not btn or not btn['ok'] or spent <= 0:
            break
        runtime.io.capture(runtime.telemetry.capture, f'trainer_after_step_{step + 1}.png')

    # Read-only verification of remaining available spells and Action Bar 1..8 (<=255 chars each).
    q_after = send_chat_command(
        runtime,
        '/run local a={};for i=1,GetNumTrainerServices() do local n,r,s=GetTrainerServiceInfo(i);if s=="available" then a[#a+1]=n.."("..(r or "")..")" end end;print("REM",#a,table.concat(a,","))',
        wait_after_s=0.35,
    )
    rec['queries'].append(dict(kind='avail_after', ok=q_after['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'trainer_avail_after.png')

    q_bar = send_chat_command(
        runtime,
        '/run local b={};for s=1,8 do local t,i=GetActionInfo(s);local n,r="","";if t=="spell" then n,r=GetSpellName(i,"spell") end;b[s]=s..":"..(n or "").."("..(r or "")..")" end;print("BAR",table.concat(b,"|"))',
        wait_after_s=0.35,
    )
    rec['queries'].append(dict(kind='action_bar_1_8', ok=q_bar['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'trainer_action_bar.png')

    if close_after:
        rec['close'] = click_named_button(runtime, UIPARENT_TRAINER_CLOSE, 'ClassTrainerFrameCloseButton', budget=4.5)
        runtime.sleep(0.25)

    final_state = _read_advancing(runtime)
    rec['final'] = final_state
    total_spent = sum(t['spent'] for t in rec['trained'] if t['spent'] > 0)
    rec['total_spent'] = total_spent
    rec['result'] = 'trained' if total_spent > 0 else 'no_purchase_delta'
    return rec
