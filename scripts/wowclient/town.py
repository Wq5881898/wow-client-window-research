"""Modular town services: verified NPC interaction, repair, bag audit, vendor selling, and spell training.

Strictly adheres to the read-only Lua + external keyboard/mouse input boundary:
  - Uses normal user `/targetexact <NPC>` and strictly read-only `/run print(...)` chat queries.
  - Every UI click and world NPC right-click is gated by closed-loop relative cursor servo
    (`wowclient.cursor`) with advancing-frame `mouse_focus_hash` or `mouseover_guid` verification.
  - Never presses `Esc` (closes frames via verified `*CloseButton` focus clicks).
  - Keeps all world scan points outside the 7px telemetry strip avoidance band.
"""
from dataclasses import dataclass

from client_live_state import name_hash
from client_timed_key import TimedKey

from .constants import UI_BASE_HEIGHT, UI_BASE_WIDTH_16_9, VK_ESCAPE, VK_RETURN, ZERO_GUID
from .cursor import aim_and_click, aim_ui_point, screen_to_raw_ui, uiparent_to_raw_ui
from .navigation import (
    GOLDSHIRE_INN_DOOR_TO_FARLEY,
    GOLDSHIRE_INN_FARLEY_TO_ROAD,
    GOLDSHIRE_ROAD_TO_INN_DOOR,
    MENETHIL_FLIGHT_MASTER_TO_PLAZA,
    MENETHIL_INN_DOOR_TO_HELBREK,
    MENETHIL_INN_HELBREK_TO_PLAZA,
    MENETHIL_PLAZA_TO_FLIGHT_MASTER,
    MENETHIL_PLAZA_TO_INN_DOOR,
    turn_to,
)

# Canonical top-left UIParent button coordinates (uiScale-invariant via `uiparent_to_raw_ui`),
# measured directly from live 1920x1080 frames (`trainer_gossip.png`, `repair_scale.png`, `train_scale.png`).
# Every click is still strictly gated by live `mouse_focus_hash` before submission.
UIPARENT_MERCHANT_REPAIR_ALL = (149, 491)
UIPARENT_MERCHANT_REPAIR_ALL_ALT = (149, 495)
UIPARENT_MERCHANT_CLOSE = (333, 127)
UIPARENT_GOSSIP_BTN_1 = (101, 261)
UIPARENT_GOSSIP_ROW_2 = (101, 281)
UIPARENT_GOSSIP_BTN_2 = (101, 301)
UIPARENT_GOSSIP_BTN_3 = (101, 318)
UIPARENT_GOSSIP_BTN_4 = (101, 318)
UIPARENT_GOSSIP_CLOSE = (343, 133)

# Safe probe order across GossipTitleButton1..4 in WoW 3.3.5a GossipFrame.lua:
#   - 1 quest:  Btn1=Quest1, Btn2=hidden spacer, Btn3=Train (y~301), Btn4=Unlearn
#   - 2 quests: Btn1=Quest1, Btn2=Quest2, Btn3=hidden spacer, Btn4=Train (y~318), Btn5=Unlearn
#   - 0 quests: Btn1=Train (y~261), Btn2=Unlearn, Btn3/Btn4=hidden
# Probing Btn3 -> Btn4 -> Btn1 -> Btn2 hits Training for 0/1/2-quest layouts without
# clicking the second gossip option ("I wish to unlearn my talents").
DEFAULT_TRAINER_GOSSIP_CANDIDATES = (
    (UIPARENT_GOSSIP_BTN_2, 'GossipTitleButton3'),
    ((UIPARENT_GOSSIP_BTN_2[0], UIPARENT_GOSSIP_BTN_2[1] - 4), 'GossipTitleButton3'),
    (UIPARENT_GOSSIP_BTN_4, 'GossipTitleButton4'),
    ((UIPARENT_GOSSIP_BTN_4[0], UIPARENT_GOSSIP_BTN_4[1] + 4), 'GossipTitleButton4'),
    (UIPARENT_GOSSIP_BTN_1, 'GossipTitleButton1'),
    (UIPARENT_GOSSIP_ROW_2, 'GossipTitleButton2'),
)
DEFAULT_TRAINER_CLICK_INTERVAL_S = 1.35
UIPARENT_TRAINER_FILTER_ARROW = (332, 179)
UIPARENT_TRAINER_FILTER_UNAVAIL = (260, 230)
UIPARENT_TRAINER_FILTER_UNAVAIL_ALT = (260, 218)
UIPARENT_TRAINER_SKILL_1 = (132, 211)
UIPARENT_TRAINER_SKILL_2 = (132, 228)
UIPARENT_TRAINER_SKILL_3 = (132, 244)
DEFAULT_TRAINER_SKILL_2_CANDIDATES = (
    UIPARENT_TRAINER_SKILL_2,
    (132, 220),
    (132, 214),
    (132, 232),
)
UIPARENT_TRAINER_TRAIN_BTN = (226, 530)
DEFAULT_TRAINER_TRAIN_BTN_CANDIDATES = (
    UIPARENT_TRAINER_TRAIN_BTN,
    (226, 531),
    (226, 532),
)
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

# Sentinel Hill Quartermaster Lewis / outdoor merchant scan points (all screen y <= 600).
QUARTERMASTER_LEWIS_SCAN_POINTS = (
    (960, 520), (960, 460), (1020, 520), (900, 520),
    (1080, 520), (840, 520), (960, 580), (1040, 460),
    (880, 460), (1160, 540), (760, 540), (960, 400),
)

THARYNN_SCAN_POINTS = (
    (960, 520), (1020, 520), (900, 520), (960, 460),
    (1080, 540), (840, 540), (960, 580), (1140, 520),
)

# Sentinel Hill outdoor repair vendor William MacGregor at (0.5770, 0.5365) facing ~3.05 (S).
# Covers mid-upper torso band (y=290..460) and center fallback, all strictly above telemetry strip.
WILLIAM_MACGREGOR_SCAN_POINTS = (
    (890, 340), (860, 340), (920, 340), (890, 380),
    (850, 380), (930, 380), (890, 300), (960, 340),
    (960, 400), (860, 420), (960, 480), (960, 520),
)

# Standard 3.3.5a bag bar button names for bags 0..4 (Backpack + 4 equipped bags).
BAG_BAR_BUTTON_NAMES = (
    'MainMenuBarBackpackButton',
    'CharacterBag0Slot',
    'CharacterBag1Slot',
    'CharacterBag2Slot',
    'CharacterBag3Slot',
)

# Explicit hard-protected item IDs (Hearthstone + Conjured Water/Food ranks).
# Even though these are non-grey or zero sell price, keeping an explicit whitelist
# guarantees they can never be sold even if client item metadata is anomalous.
DEFAULT_PROTECTED_ITEM_IDS = frozenset({
    6948,   # Hearthstone
    # Mana Gems (Mana Agate / Jade / Citrine / Ruby / Emerald / Sapphire)
    5514, 5513, 8007, 8008, 22044, 33312,
    # Conjured Water (all ranks Lv1-Lv80)
    5350, 2288, 2136, 3772, 8077, 8078, 8079, 30703, 22018, 34062, 43518, 43523,
    # Conjured Food (all ranks Lv1-Lv80)
    5349, 1113, 1114, 1487, 8075, 8076, 22895, 22019, 34062, 43518, 43523,
})

# Configurable vendor bag-clearing profiles (ported from wow pure network SELL_PROFILES).
# All profiles hard-protect Hearthstone (6948), conjured water/food, quest items,
# soulbound items, equipped items, locked/readable items, and Blue/Epic/Legendary (quality >= 3).
SELL_PROFILES = {
    'conservative': {
        'max_quality': 0,
        'allow_consumable': False,
        'description': 'Poor (grey, quality == 0) non-protected junk only.',
    },
    'aggressive_leveling': {
        'max_quality': 2,
        'allow_consumable': False,
        'description': 'Grey + white non-consumable materials/cloth/ore/gear + green BoE gear; protects consumables, quest, bound, Hearthstone, conjured food/water, blue+.',
    },
    'aggressive_leveling_full': {
        'max_quality': 2,
        'allow_consumable': True,
        'allow_bound': False,
        'allow_locked': False,
        'description': 'Grey + white + green non-bound/non-quest/non-protected items including misc consumables; still hard-protects Hearthstone, conjured food/water, quest, bound, equipped, blue+.',
    },
    'sell_everything': {
        'max_quality': 3,
        'allow_consumable': True,
        'allow_bound': True,
        'allow_locked': True,
        'description': 'Sell all sellable grey/white/green/blue bag items including lockboxes, gems/stones, unequipped bags, and replaced soulbound gear via pure pixel-scan + right-click (zero chat box); still hard-protects Hearthstone, Mana Gems, conjured food/water, quest items, equipped items, and zero-sell-price items.',
    },
}

# Bitmask flags encoded by the read-only Lua bag scanner.
ITEM_FLAG_QUEST = 1 << 0
ITEM_FLAG_BOUND = 1 << 1
ITEM_FLAG_CONSUMABLE = 1 << 2
ITEM_FLAG_LOCKED = 1 << 3
ITEM_FLAG_READABLE = 1 << 4
ITEM_FLAG_EQUIPPED = 1 << 5

# Read-only top-center micro-strip protocol (Cyan-Yellow-Red header + Cyan trailer,
# distinct from WowProbeLive's RGB + Magenta strip at bottom-left y=664..672).
RO_STRIP_MAGIC = 0x5A
RO_STRIP_KIND_MERCHANT_STATUS = 1
RO_STRIP_KIND_BAG_PAGE = 2
RO_STRIP_KIND_BAG_BAR = 3
RO_STRIP_DEFAULT_ROWS = range(2, 64)


def _strip_nudge(runtime):
    return lambda dx, dy: runtime.move_mouse_rel(dx, dy, require_fresh=False)


def _active_ui(runtime):
    return lambda: runtime.running and runtime.can_send_input()


def _read_advancing(runtime, timeout=2.5):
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


def send_chat_command(runtime, text, *, wait_after_s=0.35, chunk_size=10, active_fn=None):
    """Send a normal chat command (e.g. `/targetexact` or read-only `/run print(...)`).

    Verifies `chat_open` transitions to `True` before typing and back to `False` after Enter.
    Uses `chunk_size=10` (~0.32s per chunk) so FrameGuard's freshness window is never exceeded.
    """
    is_active = active_fn if active_fn is not None else (lambda: runtime.running)
    state = runtime.wait_ready(allow_ui_open=True, running=is_active)
    def cancel_chat(state):
        if is_active() and state.get('chat_open'):
            runtime.tap_key(VK_ESCAPE)
            deadline = runtime.clock() + 1.0
            while is_active() and runtime.clock() < deadline:
                state = _read_advancing(runtime)
                if not state.get('chat_open'):
                    break
                runtime.sleep(.04)
        return state

    if state['dead'] or state['combat'] or state.get('game_menu'):
        return dict(ok=False, reason='unsafe_for_chat', state=state)

    # Clear any stale pre-existing open chat input box first so our command starts clean.
    if state.get('chat_open'):
        state = cancel_chat(state)
        if state.get('chat_open'):
            return dict(ok=False, reason='stale_chat_not_closed', state=state)
        if not is_active() or state['dead'] or state['combat'] or state.get('game_menu'):
            return dict(ok=False, reason='unsafe_for_chat', state=state)

    if not state.get('chat_open'):
        runtime.tap_key(VK_RETURN)
        end = runtime.clock() + 1.5
        while is_active() and runtime.clock() < end:
            state = _read_advancing(runtime)
            if state.get('chat_open'):
                break
            runtime.sleep(0.04)
        if not state.get('chat_open'):
            return dict(ok=False, reason='chat_did_not_open', state=state)

    for idx in range(0, len(text), chunk_size):
        if not is_active():
            return dict(ok=False, reason='interrupted', state=runtime.latest)
        state = _read_advancing(runtime)
        if state['dead'] or state['combat']:
            return dict(ok=False, reason='interrupted_by_combat', state=cancel_chat(state))
        runtime.type_text(text[idx:idx + chunk_size])
        runtime.sleep(0.02)

    state = _read_advancing(runtime)
    if not is_active() or state['dead'] or state['combat'] or not state.get('chat_open'):
        return dict(ok=False, reason='unsafe_before_submit', state=cancel_chat(state))
    runtime.tap_key(VK_RETURN)
    end = runtime.clock() + 1.8
    while is_active() and runtime.clock() < end:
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
                       tolerance=3.5, inspect=False, state_guard=None):
    """Aim via closed-loop relative cursor servo, verify `mouse_focus_hash`, and click once."""
    expected_hash = name_hash(button_name)
    cur_state = _read_advancing(runtime)
    if coord_space == 'uiparent':
        raw_xy = uiparent_to_raw_ui(*target_xy, cur_state)
    elif coord_space == 'raw':
        raw_xy = (float(target_xy[0]), float(target_xy[1]))
    else:
        raw_xy = screen_to_raw_ui(*target_xy)
    res = aim_and_click(
        raw_xy,
        read=lambda: _read_advancing(runtime),
        move_rel=runtime.move_mouse_rel,
        click=lambda: runtime.click_mouse(button, hold_s=0.05),
        active=_active_ui(runtime),
        focus_check=lambda s: (s.get('mouse_focus_hash') == expected_hash and not s['combat']
                               and not s['dead'] and (state_guard is None or state_guard(s))),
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


def _open_trainer_gossip(runtime, *, gossip_candidates=None, budget=4.5):
    """Locate and click the trainer gossip option across `GossipTitleButton1..4`."""
    candidates = tuple(gossip_candidates) if gossip_candidates is not None else DEFAULT_TRAINER_GOSSIP_CANDIDATES
    gossip_res = None
    gossip_attempts = []
    for xy_pt, bname in candidates:
        cand = click_named_button(runtime, xy_pt, bname, budget=budget)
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
    return gossip_res, gossip_attempts


def _train_available_spells_by_school(runtime, *, max_trains=10,
                                      train_interval_s=DEFAULT_TRAINER_CLICK_INTERVAL_S):
    """Train all available spells after filtering, skipping header `ClassTrainerSkill1`.

    Algorithm:
      1. Select `ClassTrainerSkill2` once (skipping row 1 school header `ClassTrainerSkill1`).
      2. Repeatedly click `ClassTrainerTrainButton` every `1.2-1.5s` while `money`
         decreases (`spent > 0`), without re-clicking the left skill list.
      3. Only when `spent == 0` (current school exhausted) click `ClassTrainerSkill2`
         once to advance into the next school and resume clicking `Train`.
      4. Stop as soon as a fresh `ClassTrainerSkill2` selection yields `spent == 0`
         (or `ClassTrainerSkill2` is no longer focusable, or `max_trains` is reached).
    """
    interval_s = max(1.2, min(1.5, float(train_interval_s)))
    trained = []
    spells_trained = 0
    school_switches = 0
    max_school_switches = max(1, int(max_trains)) + 4
    need_select = True
    step = 0

    while runtime.running and spells_trained < max_trains:
        sel = None
        just_selected = False
        if need_select:
            if school_switches >= max_school_switches:
                break
            sel = None
            for sk_xy in DEFAULT_TRAINER_SKILL_2_CANDIDATES:
                sel = click_named_button(runtime, sk_xy, 'ClassTrainerSkill2', budget=2.5)
                if sel['ok']:
                    break
            school_switches += 1
            if not sel or not sel['ok']:
                step += 1
                cur_money = _read_advancing(runtime).get('money', 0)
                trained.append(dict(
                    step=step,
                    select_ok=False,
                    select_button='ClassTrainerSkill2',
                    select_observed_hash=sel.get('observed_hash') if sel else None,
                    reselected=True,
                    button_ok=False,
                    button_reason='skill2_not_focused',
                    money_before=cur_money,
                    money_after=cur_money,
                    spent=0,
                ))
                break
            runtime.sleep(0.20)
            need_select = False
            just_selected = True

        before_st = _read_advancing(runtime)
        before_money = before_st.get('money', 0)
        btn = None
        for train_xy in DEFAULT_TRAINER_TRAIN_BTN_CANDIDATES:
            btn = click_named_button(runtime, train_xy, 'ClassTrainerTrainButton', budget=4.5)
            if btn['ok'] or btn['reason'] not in (
                'focus_lost_before_click',
                'frame_timeout_during_aim',
                'focus_mismatch_at_target',
            ):
                break
            runtime.sleep(0.15)
        if btn['ok']:
            runtime.sleep(interval_s)
        after_st = _read_advancing(runtime)
        after_money = after_st.get('money', 0)
        spent = before_money - after_money
        step += 1

        trained.append(dict(
            step=step,
            select_ok=True,
            select_button=sel['button_name'] if sel is not None else None,
            reselected=just_selected,
            button_ok=bool(btn['ok']),
            button_reason=btn['reason'],
            button_cursor=btn.get('cursor'),
            button_observed_hash=btn.get('observed_hash'),
            button_steps=btn.get('steps'),
            money_before=before_money,
            money_after=after_money,
            spent=spent,
        ))
        if not btn['ok']:
            break
        if spent > 0:
            spells_trained += 1
            runtime.io.capture(runtime.telemetry.capture, f'trainer_after_step_{spells_trained}.png')
            continue

        # spent <= 0: if we just selected Skill2, all schools are empty -> done.
        if just_selected:
            break
        # Otherwise current school is exhausted -> select Skill2 once to switch school.
        need_select = True

    return trained, spells_trained, school_switches


def _trainer_frame_has_red_unavailable(img):
    """Return True if a captured 1920x1080 ClassTrainerFrame still shows red unavailable rows.

    Returns None if `img` is unavailable (e.g. offline mocks), letting the caller
    fall back to the standard filter toggle.
    """
    if img is None:
        return None
    try:
        w, h = img.size
        if w < 400 or h < 460:
            return None
        crop = img.crop((40, 200, 380, 460)).convert('RGB')
        red_px = sum(1 for r, g, b in crop.getdata() if r > 150 and g < 80 and b < 80)
        return red_px >= 250
    except Exception:
        return None


IRONFORGE_TRAINER = 'Juli Stormkettle'
IRONFORGE_TRAINER_GOSSIP = tuple(((101, y), 'GossipTitleButton1') for y in (248, 240, 255, 232, 261))
IRONFORGE_REPAIR_MERCHANT = ('Bingus', ((1025, 580), (1015, 548), (1033, 624)))


def train_at_mage_trainer(runtime, *, npc_name='Zaldimar Wefhellt',
                          face_heading=1.60,
                          scan_points=ZALDIMAR_SCAN_POINTS,
                          max_trains=10, close_after=True,
                          train_interval_s=DEFAULT_TRAINER_CLICK_INTERVAL_S,
                          gossip_candidates=None,
                          spell_name=None, spell_rank=None,
                          lease_type=TimedKey):
    """Train all available spells by default; specify a client-localized name to train just one."""
    if spell_name is not None:
        spell_name = _trainer_term(spell_name)
    if spell_rank is not None:
        if spell_name is None:
            raise ValueError('spell_rank requires spell_name')
        spell_rank = _trainer_term(spell_rank)
    if npc_name.casefold() == IRONFORGE_TRAINER.casefold():
        gossip_candidates = IRONFORGE_TRAINER_GOSSIP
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

    # Click "I am interested in mage training." supporting GossipTitleButton1..4
    # (0 quests -> Btn1, 1 quest -> Btn3, 2 quests e.g. Lv20 -> Btn4, fallback Btn2).
    runtime.phase('town_open_trainer')
    gossip_res, gossip_attempts = _open_trainer_gossip(runtime, gossip_candidates=gossip_candidates)
    rec['gossip_attempts'] = gossip_attempts
    rec['gossip'] = gossip_res
    if not gossip_res or not gossip_res['ok']:
        rec['result'] = 'gossip_button_not_focused'
        rec['final'] = _read_advancing(runtime)
        return rec

    runtime.sleep(0.45)
    runtime.io.capture(runtime.telemetry.capture, 'trainer_list_before.png')

    if spell_name is not None:
        runtime.phase('town_train_named_spell')
        named = train_named_spell(runtime, spell_name, rank=spell_rank)
        rec.update(result=named['result'], named_spell=named, total_spent=named['spent'],
                   trained=[named] if named['result'] == 'trained' else [],
                   spells_trained=int(named['result'] == 'trained'))
        if close_after and runtime.running:
            rec['close'] = click_named_button(runtime, UIPARENT_TRAINER_CLOSE,
                                               'ClassTrainerFrameCloseButton', budget=4.5)
        rec['final'] = _read_advancing(runtime)
        return rec

    # Read-only print of all currently available spells at the trainer (<=220 chars).
    q_avail = send_chat_command(
        runtime,
        '/run local t={};for i=1,GetNumTrainerServices() do local n,r,s=GetTrainerServiceInfo(i);if s=="available" then t[#t+1]=i..":"..n.."("..(r or "")..")" end end;print("AVAIL",#t,table.concat(t,"|"))',
        wait_after_s=0.35,
    )
    rec['queries'].append(dict(kind='avail_before', ok=q_avail['ok']))
    runtime.io.capture(runtime.telemetry.capture, 'trainer_avail_before.png')

    # Hide unavailable (red) trainer services via the standard Filter dropdown so all
    # available spells across every school (Arcane / Fire / Frost) rise under Skill1..N.
    # Because WoW persists the filter toggle within a client session, skip toggling if
    # the live frame confirms red unavailable rows are already hidden.
    runtime.phase('town_filter_trainer')
    pre_filter_img = runtime.telemetry.capture()
    has_red_unavail = _trainer_frame_has_red_unavailable(pre_filter_img)
    if has_red_unavail is False:
        rec['filter'] = dict(skipped='unavailable_already_hidden', open=None, hide_unavailable=None)
    else:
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

    # Train all available spells school-by-school without ever clicking header Skill1.
    runtime.phase('town_train_spells')
    trained, spells_trained, school_switches = _train_available_spells_by_school(
        runtime,
        max_trains=max_trains,
        train_interval_s=train_interval_s,
    )
    rec['trained'] = trained
    rec['spells_trained'] = spells_trained
    rec['school_switches'] = school_switches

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
    total_spent = sum(t['spent'] for t in rec['trained'] if t['spent'] > 0)
    # After training new mage spells (e.g. Conjure Food R3 / Conjure Water R4+), sync
    # Bar 1 Slot 9 (water) / Slot 10 (food) if either stock bit reports missing.
    if (total_spent > 0
            and not final_state.get('dead')
            and not final_state.get('combat')
            and final_state.get('consumables_telemetry')
            and (not final_state.get('has_water') or not final_state.get('has_food'))):
        from .spellbook import sync_conjured_consumables_to_bar
        sync_rec = sync_conjured_consumables_to_bar(
            runtime,
            final_state,
            sync_water=not final_state.get('has_water'),
            sync_food=not final_state.get('has_food'),
        )
        rec['consumables_bar_sync'] = {k: v for k, v in sync_rec.items() if k != 'after'}
        if sync_rec.get('after') is not None:
            final_state = sync_rec['after']

    rec['final'] = final_state
    rec['total_spent'] = total_spent
    rec['result'] = 'trained' if total_spent > 0 else 'no_purchase_delta'
    return rec


# ---------------------------------------------------------------------------
# General Innkeeper Hearthstone Binding Module (declarative registry + closed-loop UI)
# ---------------------------------------------------------------------------

# Innkeeper Farley stands behind Lion's Pride Inn bar counter at Elwynn (0.43771, 0.65779)
# facing South; player approaches to (0.4376, 0.6593) facing North (~6.18 rad).
# All scan points satisfy y <= 600 so cursor stays strictly above telemetry strip (y=664..672).
INNKEEPER_FARLEY_SCAN_POINTS = (
    (960, 480), (960, 420), (960, 520), (1020, 480),
    (900, 480), (1020, 420), (900, 420), (1080, 480),
    (840, 480), (960, 360), (960, 560), (1120, 500),
    (800, 500), (1040, 540), (880, 540),
)

# Default ordered gossip probe candidates for "Make this inn your home."
# Most Alliance/Horde innkeepers list bind as Option 1 (`GossipTitleButton1` at y~261)
# when no quests precede it; candidates 2..4 cover quest/seasonal shifts cleanly.
DEFAULT_INNKEEPER_GOSSIP_CANDIDATES = (
    (UIPARENT_GOSSIP_BTN_1, 'GossipTitleButton1'),
    ((UIPARENT_GOSSIP_BTN_1[0], UIPARENT_GOSSIP_BTN_1[1] - 4), 'GossipTitleButton1'),
    (UIPARENT_GOSSIP_ROW_2, 'GossipTitleButton2'),
    (UIPARENT_GOSSIP_BTN_2, 'GossipTitleButton3'),
    (UIPARENT_GOSSIP_BTN_4, 'GossipTitleButton4'),
)

# Standard WoW 3.3.5a 2-button `StaticPopup1` ("Do you want to make <Inn> your new home?"):
#   - `StaticPopup1` is anchored TOP at UIParent (center_x, -135).
#   - `StaticPopup1Button1` ("Accept", 128x21) sits left of center (`dx ~ -67` UIParent px),
#     at `ui_y ~ 195..238` depending on wrapped line count (1-3 lines).
#   - Every click is strictly gated by `mouse_focus_hash == name_hash('StaticPopup1Button1')`
#     so `StaticPopup1Button2` ("Cancel") can never be clicked.
DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES = (
    ('uiparent_center', (-67, 212)),
    ('uiparent_center', (-67, 224)),
    ('uiparent_center', (-67, 200)),
    ('uiparent_center', (-67, 236)),
    ('uiparent_center', (-67, 188)),
    ('uiparent_center', (-55, 214)),
    ('uiparent_center', (-80, 214)),
    ('uiparent_center', (0, 214)),
    ('screen', (870, 235)),
    ('screen', (870, 255)),
    ('screen', (890, 220)),
)


@dataclass(frozen=True)
class InnkeeperSpec:
    """Declarative specification for an innkeeper Hearthstone binding location."""
    key: str
    npc_name: str
    inn_name: str
    zone: str = 'elwynn'
    stand_xy: tuple = ()
    face_heading: float = None
    scan_points: tuple = INNKEEPER_FARLEY_SCAN_POINTS
    outdoor_approach: tuple = ()
    indoor_approach: tuple = ()
    walk_out: tuple = ()
    gossip_candidates: tuple = DEFAULT_INNKEEPER_GOSSIP_CANDIDATES
    gossip_option_patterns: tuple = ('make this inn your home', 'bind', 'hearthstone')
    popup_candidates: tuple = DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES
    escape_target_xy: tuple = (0.430, 0.650)


# Menethil Harbor Deepwater Tavern indoor scan points for Innkeeper Helbrek (all y <= 600).
INNKEEPER_HELBREK_SCAN_POINTS = (
    (960, 500), (960, 440), (960, 540), (900, 500), (1020, 500),
    (900, 440), (1020, 440), (840, 500), (1080, 500), (960, 380),
    (840, 440), (1080, 440), (960, 580), (760, 500), (1160, 500),
)

# Outdoor flight master hover scan grid (all screen y <= 600 strictly above telemetry strip).
DEFAULT_FLIGHT_MASTER_SCAN_POINTS = (
    (960, 500), (960, 440), (960, 540), (1020, 500), (900, 500),
    (1020, 440), (900, 440), (1080, 500), (840, 500), (960, 380),
    (1080, 440), (840, 440), (960, 580), (1160, 500), (760, 500),
)

# TaxiFrame close button candidates in UIParent space (always mouse_focus_hash verified).
UIPARENT_TAXI_CLOSE_CANDIDATES = (
    (340, 127),
    (343, 133),
    (333, 127),
    (350, 125),
    (346, 138),
)

INNKEEPER_PROFILES = {
    'goldshire': InnkeeperSpec(
        key='goldshire',
        npc_name='Innkeeper Farley',
        inn_name="Lion's Pride Inn",
        zone='elwynn',
        stand_xy=(0.4363, 0.6595),
        face_heading=5.41,
        scan_points=INNKEEPER_FARLEY_SCAN_POINTS,
        outdoor_approach=GOLDSHIRE_ROAD_TO_INN_DOOR,
        indoor_approach=GOLDSHIRE_INN_DOOR_TO_FARLEY,
        walk_out=GOLDSHIRE_INN_FARLEY_TO_ROAD,
        gossip_candidates=DEFAULT_INNKEEPER_GOSSIP_CANDIDATES,
        gossip_option_patterns=('make this inn your home', 'bind', 'hearthstone'),
        popup_candidates=DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES,
        escape_target_xy=(0.430, 0.650),
    ),
    'menethil': InnkeeperSpec(
        key='menethil',
        npc_name='Innkeeper Helbrek',
        inn_name='Deepwater Tavern',
        zone='wetlands',
        stand_xy=(0.1067, 0.6082),
        face_heading=3.45,
        scan_points=INNKEEPER_HELBREK_SCAN_POINTS,
        outdoor_approach=MENETHIL_PLAZA_TO_INN_DOOR,
        indoor_approach=MENETHIL_INN_DOOR_TO_HELBREK,
        walk_out=MENETHIL_INN_HELBREK_TO_PLAZA,
        gossip_candidates=DEFAULT_INNKEEPER_GOSSIP_CANDIDATES,
        gossip_option_patterns=('make this inn your home', 'bind', 'hearthstone'),
        popup_candidates=DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES,
        escape_target_xy=(0.1010, 0.5962),
    ),
}


@dataclass(frozen=True)
class FlightMasterSpec:
    """Declarative specification for a Flight Master / Taxi node unlock location."""
    key: str
    npc_name: str
    node_name: str
    taxi_node_id: int
    zone: str = 'wetlands'
    world_xyz: tuple = ()
    npc_xy: tuple = ()
    stand_xy: tuple = ()
    face_heading: float = None
    scan_points: tuple = DEFAULT_FLIGHT_MASTER_SCAN_POINTS
    approach_route: tuple = ()
    walk_out: tuple = ()
    close_candidates: tuple = UIPARENT_TAXI_CLOSE_CANDIDATES
    escape_target_xy: tuple = (0.1010, 0.5962)


FLIGHT_MASTER_PROFILES = {
    'ironforge': FlightMasterSpec(
        key='ironforge', npc_name='Gryth Thurden', node_name='Ironforge, Dun Morogh',
        taxi_node_id=6, zone='ironforge', world_xyz=(-4821.1, -1152.4, 502.3),
        npc_xy=(0.5550, 0.4774), escape_target_xy=(),
    ),
    'menethil': FlightMasterSpec(
        key='menethil',
        npc_name='Shellei Brondir',
        node_name='Menethil Harbor, Wetlands',
        taxi_node_id=7,  # TaxiNodes.dbc ID 7 -> taximask word 0 bit 6 (1 << 6 = 64)
        zone='wetlands',
        world_xyz=(-3793.2, -782.052, 9.09773),
        npc_xy=(0.0949, 0.5969),
        stand_xy=(0.0958, 0.5960),
        face_heading=2.16,
        scan_points=DEFAULT_FLIGHT_MASTER_SCAN_POINTS,
        approach_route=MENETHIL_PLAZA_TO_FLIGHT_MASTER,
        walk_out=MENETHIL_FLIGHT_MASTER_TO_PLAZA,
        close_candidates=UIPARENT_TAXI_CLOSE_CANDIDATES,
        escape_target_xy=(0.1010, 0.5962),
    ),
}


def register_flight_master_profile(spec):
    """Register or override a `FlightMasterSpec` in `FLIGHT_MASTER_PROFILES`."""
    if not isinstance(spec, FlightMasterSpec) or not spec.key:
        raise ValueError('spec must be a FlightMasterSpec with a non-empty key')
    FLIGHT_MASTER_PROFILES[spec.key.lower()] = spec
    return spec


def get_flight_master_profile(key):
    """Lookup a registered `FlightMasterSpec` by case-insensitive key."""
    norm = str(key or '').strip().lower()
    if norm not in FLIGHT_MASTER_PROFILES:
        known = ', '.join(sorted(FLIGHT_MASTER_PROFILES))
        raise KeyError(f'unknown flight master profile {key!r}; known: {known}')
    return FLIGHT_MASTER_PROFILES[norm]


def list_flight_master_profiles():
    """Return sorted registered flight master profile keys."""
    return tuple(sorted(FLIGHT_MASTER_PROFILES))


def taxi_node_is_unlocked(taximask, taxi_node_id):
    """Return True if `taxi_node_id` (1-based `TaxiNodes.dbc` ID) is set in AzerothCore `taximask`."""
    node_id = int(taxi_node_id)
    if node_id < 1:
        return False
    if isinstance(taximask, str):
        words = [int(tok) for tok in taximask.strip().split() if tok]
    else:
        words = [int(tok) for tok in (taximask or ())]
    word_idx = (node_id - 1) // 32
    bit_idx = (node_id - 1) % 32
    if word_idx >= len(words):
        return False
    return bool(words[word_idx] & (1 << bit_idx))


def unlock_flight_master(runtime, *, node='menethil', spec=None,
                         npc_name=None, face_heading=None,
                         scan_points=None, close_candidates=None,
                         close_after=True, audit_taxi=True,
                         close_budget=2.5,
                         lease_type=TimedKey):
    """Interact with a Flight Master to unlock the flight path node and cleanly close `TaxiFrame`.

    In WotLK 3.3.5a, right-clicking a Flight Master opens `TaxiFrame` and immediately unlocks
    their `TaxiNodes.dbc` node server-side (`characters.taximask`). Never presses `Esc`.
    """
    profile = spec
    if profile is None and node is not None:
        profile = get_flight_master_profile(node)

    eff_npc = npc_name or (profile.npc_name if profile else 'Shellei Brondir')
    eff_heading = face_heading if face_heading is not None else (profile.face_heading if profile else None)
    eff_scan = tuple(scan_points) if scan_points is not None else (
        profile.scan_points if profile else DEFAULT_FLIGHT_MASTER_SCAN_POINTS
    )
    eff_close = tuple(close_candidates) if close_candidates is not None else (
        profile.close_candidates if profile else UIPARENT_TAXI_CLOSE_CANDIDATES
    )

    rec = dict(
        result='init',
        node_key=profile.key if profile else None,
        node_name=profile.node_name if profile else None,
        taxi_node_id=profile.taxi_node_id if profile else None,
        npc_name=eff_npc,
        interact=None,
        gossip_fallback=None,
        taxi_frame_verified=False,
        queries=[],
        close=None,
        close_attempts=[],
    )

    inter = rec['interact'] = interact_with_target_npc(
        runtime,
        eff_npc,
        face_heading=eff_heading,
        scan_points=eff_scan,
        lease_type=lease_type,
    )
    if not inter['ok']:
        rec['result'] = 'interact_' + inter['reason']
        rec['final'] = inter.get('state', runtime.latest)
        return rec

    runtime.sleep(0.55)
    runtime.io.capture(runtime.telemetry.capture, 'flight_master_taxi.png')

    if audit_taxi:
        st_audit = _read_advancing(runtime)
        if not st_audit.get('dead') and not st_audit.get('combat'):
            q = send_chat_command(
                runtime,
                '/run print("TAXI",NumTaxiNodes(),TaxiFrame and TaxiFrame:IsShown() and 1 or 0)',
                wait_after_s=0.35,
            )
            rec['queries'].append(dict(kind='taxi_status', ok=q['ok']))
            runtime.io.capture(runtime.telemetry.capture, 'flight_master_audit.png')

    # Verify TaxiFrame is open by focusing/clicking TaxiCloseButton (or checking gossip fallback).
    if close_after:
        runtime.phase('town_close_taxi_frame')
        for pt in eff_close:
            cand = click_named_button(runtime, pt, 'TaxiCloseButton', budget=close_budget)
            rec['close_attempts'].append(dict(
                point=list(pt),
                ok=cand['ok'],
                reason=cand['reason'],
                expected_hash=cand['expected_hash'],
                observed_hash=cand.get('observed_hash'),
            ))
            if cand['ok']:
                rec['close'] = cand
                rec['taxi_frame_verified'] = True
                break
        if not rec['taxi_frame_verified']:
            # If the NPC opened GossipFrame instead of TaxiFrame directly (e.g. quest gossip),
            # try clicking GossipTitleButton1 and then closing TaxiFrame.
            g_res = click_named_button(runtime, UIPARENT_GOSSIP_BTN_1, 'GossipTitleButton1', budget=2.5)
            rec['gossip_fallback'] = g_res
            if g_res['ok']:
                runtime.sleep(0.45)
                runtime.io.capture(runtime.telemetry.capture, 'flight_master_taxi_after_gossip.png')
                for pt in eff_close:
                    cand = click_named_button(runtime, pt, 'TaxiCloseButton', budget=close_budget)
                    rec['close_attempts'].append(dict(
                        point=list(pt),
                        ok=cand['ok'],
                        reason=cand['reason'],
                        expected_hash=cand['expected_hash'],
                        observed_hash=cand.get('observed_hash'),
                    ))
                    if cand['ok']:
                        rec['close'] = cand
                        rec['taxi_frame_verified'] = True
                        break
        runtime.sleep(0.25)

    rec['final'] = _read_advancing(runtime)
    rec['result'] = 'unlocked' if (rec['taxi_frame_verified'] or not close_after) else 'unlocked_unverified_close'
    return rec


def fly_to_taxi_node(runtime, *, from_node, dest_name, wait_for_arrival=False,
                     takeoff_timeout=8.0, arrival_timeout=240.0):
    """Board from beside a registered flight master using observed UI controls."""
    profile = get_flight_master_profile(from_node)
    dest_name = dest_name.strip()
    _taxi_lua_name(dest_name)  # Validate before any client interaction.
    rec = dict(result='preflight_rejected', from_node=profile.key, dest_name=dest_name)
    start = _read_advancing(runtime)
    guid = start.get('player_guid')

    def safe(state):
        return (guid and state.get('player_guid') == guid
                and not state.get('combat') and not state.get('dead'))

    def stationary(state):
        return (safe(state) and state.get('speed') == 0
                and state.get('zone_hash') == start.get('zone_hash'))

    if not stationary(start) or not start.get('zone_hash'):
        return rec
    inter = rec['interact'] = unlock_flight_master(
        runtime, spec=profile, close_after=False, audit_taxi=False)
    if inter['result'] != 'unlocked':
        rec['result'] = inter['result']
        return rec

    probe = _TaxiControlProbe(runtime, scanner_mode='chat_run')
    try:
        setup = probe.setup()
        if not setup['ok']:
            rec.update(result='taxi_probe_failed', reason=setup['reason'])
            return rec
        kind, index, point = probe.control(profile.node_name, dest_name)
        if kind == 2:
            rec['gossip'] = click_named_button(runtime, point, f'GossipTitleButton{index}',
                                               coord_space='raw', state_guard=stationary)
            if not rec['gossip']['ok']:
                rec['result'] = 'taxi_gossip_click_failed'
                return rec
            runtime.sleep(0.45)
            kind, index, point = probe.control(profile.node_name, dest_name)
    except (RuntimeError, ValueError) as exc:
        rec.update(result='taxi_probe_failed', reason=str(exc))
        return rec
    finally:
        probe.teardown()

    if kind != 1:
        rec['result'] = 'destination_not_verified'
        return rec
    before = _read_advancing(runtime)
    if not stationary(before):
        return rec
    rec['click'] = click_named_button(runtime, point, f'TaxiButton{index}', coord_space='raw',
                                      state_guard=stationary)
    if not rec['click']['ok']:
        rec['result'] = 'destination_click_failed'
        return rec

    deadline = runtime.clock() + takeoff_timeout
    rec['result'] = 'takeoff_unconfirmed'
    while runtime.running and runtime.clock() < deadline:
        state = rec['final'] = _read_advancing(runtime)
        if not safe(state):
            rec['result'] = 'flight_guard_stopped'
            return rec
        paid = before.get('money') is not None and state.get('money') is not None and state['money'] < before['money']
        if paid or (state.get('speed') or 0) > 15:
            rec.update(result='takeoff_confirmed', takeoff=state,
                       takeoff_evidence='fare' if paid else 'speed')
            break
        runtime.sleep(0.15)
    if rec['result'] != 'takeoff_confirmed' or not wait_for_arrival:
        return rec
    deadline = runtime.clock() + arrival_timeout
    rec['result'] = 'arrival_unconfirmed'
    stopped = 0
    while runtime.running and runtime.clock() < deadline:
        state = rec['final'] = _read_advancing(runtime)
        if not safe(state):
            rec['result'] = 'flight_guard_stopped'
            break
        changed = state.get('zone_hash') and state['zone_hash'] != before.get('zone_hash')
        stopped = stopped + 1 if changed and state.get('speed') == 0 else 0
        if stopped == 3:
            rec['result'] = 'arrival_confirmed'
            break
        runtime.sleep(0.2)
    return rec


def _taxi_lua_name(name):
    # Decimal byte escapes preserve localized names and never interpolate Lua syntax.
    if not name or len(name.encode('utf-8')) > 48:
        raise ValueError('taxi node name must be 1–48 UTF-8 bytes')
    return '"' + ''.join(f'\\{byte:03d}' for byte in name.encode('utf-8')) + '"'


def register_innkeeper_profile(spec):
    """Register or override an `InnkeeperSpec` in `INNKEEPER_PROFILES`."""
    if not isinstance(spec, InnkeeperSpec) or not spec.key:
        raise ValueError('spec must be an InnkeeperSpec with a non-empty key')
    INNKEEPER_PROFILES[spec.key.lower()] = spec
    return spec


def get_innkeeper_profile(key):
    """Lookup a registered `InnkeeperSpec` by case-insensitive key."""
    norm = str(key or '').strip().lower()
    if norm not in INNKEEPER_PROFILES:
        known = ', '.join(sorted(INNKEEPER_PROFILES))
        raise KeyError(f'unknown innkeeper profile {key!r}; known: {known}')
    return INNKEEPER_PROFILES[norm]


def list_innkeeper_profiles():
    """Return sorted registered innkeeper profile keys."""
    return tuple(sorted(INNKEEPER_PROFILES))


def _uiparent_center_to_raw_ui(dx_from_center, ui_y, state=None):
    """Convert top-center UIParent offset `(dx_from_center, ui_y)` to WoW bottom-left raw UI coords.

    Scales dynamically by live `state['ui_height']` so centered popups (`StaticPopup1`)
    stay accurate across any `uiScale` on 16:9 displays.
    """
    ui_h = float((state or {}).get('ui_height') or UI_BASE_HEIGHT)
    scale = UI_BASE_HEIGHT / ui_h
    center_raw_x = UI_BASE_WIDTH_16_9 / 2.0
    return (round(center_raw_x + float(dx_from_center) * scale, 2), round(UI_BASE_HEIGHT - float(ui_y) * scale, 2))


def _resolve_popup_raw_xy(coord_space, xy_pt, state):
    if coord_space == 'uiparent_center':
        return _uiparent_center_to_raw_ui(xy_pt[0], xy_pt[1], state)
    if coord_space == 'uiparent':
        return uiparent_to_raw_ui(xy_pt[0], xy_pt[1], state)
    if coord_space == 'screen':
        return screen_to_raw_ui(xy_pt[0], xy_pt[1])
    return (float(xy_pt[0]), float(xy_pt[1]))


def _open_innkeeper_bind_gossip(runtime, *, gossip_candidates=None, budget=4.0):
    """Locate and click the innkeeper bind-hearthstone gossip button."""
    candidates = tuple(gossip_candidates) if gossip_candidates is not None else DEFAULT_INNKEEPER_GOSSIP_CANDIDATES
    gossip_res = None
    gossip_attempts = []
    for xy_pt, bname in candidates:
        cand = click_named_button(runtime, xy_pt, bname, budget=budget)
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
    return gossip_res, gossip_attempts


def _click_static_popup_accept(runtime, *, popup_candidates=None, budget=3.5):
    """Locate and click `StaticPopup1Button1` ('Accept') strictly gated by `mouse_focus_hash`."""
    candidates = tuple(popup_candidates) if popup_candidates is not None else DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES
    popup_res = None
    popup_attempts = []
    cur_state = _read_advancing(runtime)
    for coord_space, xy_pt in candidates:
        raw_xy = _resolve_popup_raw_xy(coord_space, xy_pt, cur_state)
        cand = click_named_button(
            runtime,
            raw_xy,
            'StaticPopup1Button1',
            coord_space='raw',
            budget=budget,
            max_steps=34,
            tolerance=4.0,
        )
        popup_attempts.append(dict(
            coord_space=coord_space,
            point=list(xy_pt),
            ok=cand['ok'],
            reason=cand['reason'],
            expected_hash=cand['expected_hash'],
            observed_hash=cand.get('observed_hash'),
            cursor=cand.get('cursor'),
            target_raw=cand.get('target_raw'),
        ))
        if cand.get('state'):
            cur_state = cand['state']
        if cand['ok']:
            popup_res = cand
            break
    return popup_res, popup_attempts


def bind_hearthstone_at_innkeeper(runtime, *, inn='goldshire', spec=None,
                                  npc_name=None, face_heading=None,
                                  scan_points=None, gossip_candidates=None,
                                  popup_candidates=None,
                                  close_after=True,
                                  audit_bind_location=False,
                                  gossip_budget=4.0,
                                  popup_budget=3.5,
                                  lease_type=TimedKey):
    """Interact with an innkeeper, choose the bind option, confirm `StaticPopup1Button1`, and verify.

    Supports declarative `InnkeeperSpec` profiles via `inn` (e.g. `'goldshire'`) or explicit
    `spec` / keyword overrides. Never presses `Esc` and never clicks `StaticPopup1Button2`.
    """
    profile = spec
    if profile is None and inn is not None:
        profile = get_innkeeper_profile(inn)

    eff_npc = npc_name or (profile.npc_name if profile else 'Innkeeper Farley')
    eff_heading = face_heading if face_heading is not None else (profile.face_heading if profile else None)
    eff_scan = tuple(scan_points) if scan_points is not None else (
        profile.scan_points if profile else INNKEEPER_FARLEY_SCAN_POINTS
    )
    eff_gossip = tuple(gossip_candidates) if gossip_candidates is not None else (
        profile.gossip_candidates if profile else DEFAULT_INNKEEPER_GOSSIP_CANDIDATES
    )
    eff_popup = tuple(popup_candidates) if popup_candidates is not None else (
        profile.popup_candidates if profile else DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES
    )

    rec = dict(
        result='init',
        inn_key=profile.key if profile else None,
        inn_name=profile.inn_name if profile else None,
        npc_name=eff_npc,
        interact=None,
        gossip=None,
        gossip_attempts=[],
        popup=None,
        popup_attempts=[],
        popup_dismissed=False,
        queries=[],
        close=None,
    )

    inter = rec['interact'] = interact_with_target_npc(
        runtime,
        eff_npc,
        face_heading=eff_heading,
        scan_points=eff_scan,
        lease_type=lease_type,
    )
    if not inter['ok']:
        rec['result'] = 'interact_' + inter['reason']
        rec['final'] = inter.get('state', runtime.latest)
        return rec

    runtime.io.capture(runtime.telemetry.capture, 'innkeeper_gossip.png')

    runtime.phase('town_open_bind_gossip')
    gossip_res, gossip_attempts = _open_innkeeper_bind_gossip(
        runtime,
        gossip_candidates=eff_gossip,
        budget=gossip_budget,
    )
    rec['gossip_attempts'] = gossip_attempts
    rec['gossip'] = gossip_res
    if not gossip_res or not gossip_res['ok']:
        rec['result'] = 'gossip_button_not_focused'
        rec['final'] = _read_advancing(runtime)
        return rec

    runtime.sleep(0.45)
    runtime.io.capture(runtime.telemetry.capture, 'innkeeper_popup.png')

    runtime.phase('town_confirm_bind_popup')
    popup_res, popup_attempts = _click_static_popup_accept(
        runtime,
        popup_candidates=eff_popup,
        budget=popup_budget,
    )
    rec['popup_attempts'] = popup_attempts
    rec['popup'] = popup_res
    if not popup_res or not popup_res['ok']:
        if close_after:
            rec['close'] = click_named_button(runtime, UIPARENT_GOSSIP_CLOSE, 'GossipFrameCloseButton', budget=2.5)
            runtime.sleep(0.20)
        rec['result'] = 'popup_not_focused'
        rec['final'] = _read_advancing(runtime)
        return rec

    runtime.sleep(0.45)
    after_bind = _read_advancing(runtime)
    rec['popup_dismissed'] = bool(after_bind.get('mouse_focus_hash') != name_hash('StaticPopup1Button1'))
    runtime.io.capture(runtime.telemetry.capture, 'innkeeper_bound.png')

    if audit_bind_location and not after_bind.get('dead') and not after_bind.get('combat'):
        q_bind = send_chat_command(
            runtime,
            '/run print("BIND",GetBindLocation())',
            wait_after_s=0.35,
        )
        rec['queries'].append(dict(kind='bind_location', ok=q_bind['ok']))
        runtime.io.capture(runtime.telemetry.capture, 'innkeeper_bind_audit.png')

    if close_after:
        # WoW normally closes GossipFrame automatically upon confirming Hearthstone bind;
        # attempt a short bounded close without failing the bind if already closed.
        rec['close'] = click_named_button(runtime, UIPARENT_GOSSIP_CLOSE, 'GossipFrameCloseButton', budget=2.0)
        runtime.sleep(0.20)

    rec['final'] = _read_advancing(runtime)
    rec['result'] = 'bound'
    return rec


def is_sellable_junk_item(item, *, protected_item_ids=DEFAULT_PROTECTED_ITEM_IDS, max_quality=0, sell_profile=None):
    """Strict whitelist/protection check for vendor junk selling.

    Supports configurable `sell_profile` (`conservative`, `aggressive_leveling`,
    `aggressive_leveling_full`). When `sell_profile` is omitted, defaults to backward-compatible
    `max_quality` behavior (Poor `quality == 0` only by default).
    Always hard-protects:
      - Rare/Epic/Legendary (quality >= 3)
      - Quest items (flag or field)
      - Bound / Soulbound / Conjured items (tooltip flag or field)
      - Protected item IDs (Hearthstone 6948, Conjured Food/Water, caller overrides)
      - Equipped items or non-container slots
      - Locked, readable, empty-stack, or zero-sell-price items
    """
    if not isinstance(item, dict):
        return False, 'invalid_item_record'
    bag = item.get('bag')
    slot = item.get('slot')
    if bag not in (0, 1, 2, 3, 4) or not isinstance(slot, int) or slot < 1:
        return False, 'invalid_bag_slot'

    flags = int(item.get('flags', 0) or 0)
    if item.get('is_equipped') or (flags & ITEM_FLAG_EQUIPPED):
        return False, 'equipped_item'

    if sell_profile is not None:
        if sell_profile not in SELL_PROFILES:
            raise ValueError(f'unknown sell_profile: {sell_profile!r}')
        prof = SELL_PROFILES[sell_profile]
        allowed_max = int(prof['max_quality'])
        allow_consumable = bool(prof['allow_consumable'])
        allow_bound = bool(prof.get('allow_bound', False))
        allow_locked = bool(prof.get('allow_locked', False))
    else:
        allowed_max = 1 if int(max_quality) >= 1 else 0
        allow_consumable = False
        allow_bound = False
        allow_locked = False

    quality = item.get('quality')
    if not isinstance(quality, int) or isinstance(quality, bool) or quality < 0 or quality > allowed_max:
        return False, f'quality_{quality}_protected'

    item_id = int(item.get('item_id', 0) or 0)
    if item_id <= 0 or item_id in protected_item_ids:
        return False, 'protected_item_id'

    if item.get('is_quest') or (flags & ITEM_FLAG_QUEST):
        return False, 'quest_item'

    if not allow_bound and (item.get('is_bound') or (flags & ITEM_FLAG_BOUND)):
        return False, 'bound_or_conjured_item'

    if not allow_consumable and (item.get('is_consumable') or (flags & ITEM_FLAG_CONSUMABLE)):
        return False, 'consumable_food_water'

    if item.get('is_conjured'):
        return False, 'conjured_item'

    if not allow_locked and (item.get('locked') or (flags & ITEM_FLAG_LOCKED)):
        return False, 'locked_item'

    if item.get('readable') or (flags & ITEM_FLAG_READABLE):
        return False, 'readable_item'

    count = int(item.get('count', 0) or 0)
    if count < 1:
        return False, 'empty_stack'

    unit_price = int(item.get('unit_sell_price', 0) or 0)
    if unit_price <= 0:
        return False, 'zero_sell_price'

    if quality == 0:
        return True, 'eligible_poor_junk'
    if quality == 1:
        return True, 'eligible_common_item'
    return True, 'eligible_uncommon_boe'


def _ro_strip_checksum(raw_bytes):
    checksum = sum(raw_bytes) % 256
    weighted = sum((idx + 1) * val for idx, val in enumerate(raw_bytes)) % 65521
    return checksum, weighted % 256


def encode_town_strip_bytes(kind, seq, payload):
    """Build checksummed byte payload for the read-only top-center town micro-strip."""
    body = bytes(int(b) & 0xFF for b in payload)
    header = bytes((RO_STRIP_MAGIC, int(kind) & 0xFF, int(seq) & 0xFF, len(body) & 0xFF))
    data = header + body
    c, w = _ro_strip_checksum(data)
    return data + bytes((c, w))


def _strip_marker(pixel, kind):
    r, g, b = pixel[:3]
    if kind == 'cyan':
        return r < 60 and g > 190 and b > 190
    if kind == 'yellow':
        return r > 190 and g > 190 and b < 60
    if kind == 'red':
        return r > 190 and g < 60 and b < 60
    return False


def decode_town_strip_image(image, *, rows=RO_STRIP_DEFAULT_ROWS):
    """Decode the read-only Cyan-Yellow-Red ... Cyan micro-strip from a desktop capture.

    Returns `(kind, seq, payload_bytes)` or raises `ValueError` if absent or checksum fails.
    """
    pixels = image.load()
    width, height = image.size
    search_rows = [y for y in rows if 0 <= y < height] if rows is not None else range(2, min(height - 2, 120))

    for y in search_rows:
        x = 0
        while x < width - 16:
            if not _strip_marker(pixels[x, y], 'cyan'):
                x += 1
                continue
            # Require start of cyan run.
            if x > 0 and _strip_marker(pixels[x - 1, y], 'cyan'):
                x += 1
                continue
            yellow = red = None
            for xx in range(x + 1, min(width, x + 64)):
                if yellow is None and _strip_marker(pixels[xx, y], 'yellow'):
                    yellow = xx
                elif yellow is not None and _strip_marker(pixels[xx, y], 'red'):
                    red = xx
                    break
            if yellow is None or red is None:
                x += 1
                continue

            pitch = (red - x) / 2.0
            if not (4.0 <= pitch <= 24.0):
                x += 1
                continue
            if abs((yellow - x) - pitch) > max(2.0, pitch * 0.35):
                x += 1
                continue

            def sample_byte(cell_index, p):
                sx = int(round(x + (3 + cell_index + 0.5) * p))
                if not (0 <= sx < width):
                    return None
                r, g, b = pixels[sx, y][:3]
                if max(abs(r - g), abs(g - b), abs(r - b)) > 24:
                    return None
                return int(round((r + g + b) / 3.0))

            hdr = [sample_byte(i, pitch) for i in range(4)]
            if any(v is None for v in hdr) or hdr[0] != RO_STRIP_MAGIC:
                x += 1
                continue
            kind, seq, payload_len = hdr[1], hdr[2], hdr[3]
            total_bytes = 4 + payload_len + 2
            approx_trailer = int(round(x + (3 + total_bytes) * pitch))
            if approx_trailer >= width:
                x += 1
                continue

            # Locate exact left edge of trailing Cyan marker near expected offset.
            trailer_left = None
            search_lo = max(red + 1, approx_trailer - int(round(pitch * 2.5)))
            search_hi = min(width - 1, approx_trailer + int(round(pitch * 2.5)))
            for tx in range(search_lo, search_hi + 1):
                if _strip_marker(pixels[tx, y], 'cyan') and (tx == 0 or not _strip_marker(pixels[tx - 1, y], 'cyan')):
                    trailer_left = tx
                    break
            if trailer_left is None:
                x += 1
                continue

            refined_pitch = (trailer_left - x) / float(3 + total_bytes)
            if not (4.0 <= refined_pitch <= 24.0):
                x += 1
                continue

            raw = []
            valid = True
            for i in range(total_bytes):
                val = sample_byte(i, refined_pitch)
                if val is None:
                    valid = False
                    break
                raw.append(val)
            if not valid:
                x += 1
                continue

            body = bytes(raw[:-2])
            c, w = _ro_strip_checksum(body)
            if raw[-2] == c and raw[-1] == w:
                return kind, seq, body[4:]
            x += 1

    raise ValueError('town read-only micro-strip not found or checksum invalid')


def _parse_u16(buf, off):
    return int.from_bytes(buf[off:off + 2], 'little'), off + 2


def _parse_u32(buf, off):
    return int.from_bytes(buf[off:off + 4], 'little'), off + 4


class ReadOnlyLuaMerchantScanner:
    """Read-only Lua `/run` micro-strip scanner for merchant & bag slot inspection.

    Strictly read-only: never invokes any protected/action API (no UseContainerItem,
    no RepairAllItems, no OpenAllBags, no CastSpell, no SendChatMessage). Every `/run`
    line is kept <= 240 chars so WoW 3.3.5a's 255-char chat box never truncates it.
    """

    SETUP_COMMANDS = (
        '/run if not _WF then _WF=CreateFrame("Frame",nil,UIParent)_WF:SetFrameStrata("TOOLTIP")_WF:EnableMouse(false)_WF:SetPoint("TOP",0,-8)_WF:SetWidth(760)_WF:SetHeight(8)_WT={}end _WF:Show()function _WH() for i=1,#_WT do _WT[i]:Hide()end end',
        '/run function _WS(i,r,g,b) local t=_WT[i]if not t then t=_WF:CreateTexture(nil,"OVERLAY")t:SetWidth(8)t:SetHeight(8)t:SetPoint("TOPLEFT",(i-1)*8,0)_WT[i]=t end t:SetTexture(r,g,b,1)t:Show()end',
        '/run function _WP(t,v,n) v=math.floor(tonumber(v)or 0)for _=1,n do t[#t+1]=v%256 v=math.floor(v/256)end end function _WCK(b) local c,w=0,0 for i=1,#b do c=(c+b[i])%256 w=(w+i*b[i])%65521 end b[#b+1]=c b[#b+1]=w%256 end',
        '/run function _WD(k,q,p) _WH()local b={90,k,q,#p}for i=1,#p do b[#b+1]=p[i]end _WCK(b)_WS(1,0,1,1)_WS(2,1,1,0)_WS(3,1,0,0)for i=1,#b do local v=b[i]/255 _WS(i+3,v,v,v)end _WS(#b+4,0,1,1)end',
        '/run if not _WG then _WG=CreateFrame("GameTooltip","_WG",nil,"GameTooltipTemplate")end function _WTX(t) return t==ITEM_SOULBOUND or t==ITEM_BIND_QUEST or t==ITEM_CONJURED end',
        '/run function _WB(b,s) _WG:SetOwner(WorldFrame,"ANCHOR_NONE")_WG:SetBagItem(b,s)for i=1,_WG:NumLines()do local l=_G["_WGTextLeft"..i]if l and _WTX(l:GetText()or"")then return 1 end end return 0 end',
        '/run function _WC(f) if not f or not f:IsVisible()then return 0,0 end local x,y=f:GetCenter()local s=f:GetEffectiveScale()if not x or not y or not s then return 0,0 end return math.floor(x*s+.5),math.floor(y*s+.5)end',
        '/run function _WBF(b) for i=1,5 do local f=_G["ContainerFrame"..i]if f and f:IsShown()and f:GetID()==b then return i end end return 0 end function _WBM() local m=0 for b=0,4 do if _WBF(b)>0 then m=m+2^b end end return m end',
        '/run function _WFL(b,s,it,lk,rd) local iq=GetContainerItemQuestInfo and GetContainerItemQuestInfo(b,s)return ((iq or it=="Quest")and 1 or 0)+(_WB(b,s)==1 and 2 or 0)+(it=="Consumable"and 4 or 0)+(lk and 8 or 0)+(rd and 16 or 0)end',
        '/run function _WPA(p,f,s,i,id,c,v,fl) local x,y=0,0 if f>0 then x,y=_WC(_G["ContainerFrame"..f.."Item"..i])end _WP(p,s,1)_WP(p,i,1)_WP(p,x,2)_WP(p,y,2)_WP(p,id,4)_WP(p,c or 1,1)_WP(p,v or 0,4)_WP(p,0,1)_WP(p,fl,1)end',
        '/run function _WPI(p,b,s,n,f,l) local _,c,k,_,d=GetContainerItemInfo(b,s)local _,_,q,_,_,t,_,_,_,_,v=GetItemInfo(l)if q~=0 then return 0 end _WPA(p,f,s,n+1-s,l:match("item:(%d+)"),c,v,_WFL(b,s,t,k,d))return 1 end',
        '/run function _WSH(b) local f=_WBF(b)local x,y=0,0 if f>0 then x,y=_WC(_G["ContainerFrame"..f.."CloseButton"])end local p={b,f,0,0,0,0}_WP(p,x,2)_WP(p,y,2)return p,GetContainerNumSlots(b)or 0,f end',
        '/run function _WSM(p,x,k,g,q) p[3]=x p[4]=k p[5]=k+g p[6]=g _WD(2,q,p)end',
        '/run function _WSB(b,s0,q) local p,n,f=_WSH(b)local k,x,g=0,0,0 for s=s0,n do local l=GetContainerItemLink(b,s)if l then if _WPI(p,b,s,n,f,l)==1 then k=k+1 if k>2 and s<n then x=s+1 break end else g=g+1 end end end _WSM(p,x,k,g,q)end',
    )

    TEARDOWN_COMMAND = '/run if _WF then _WH()_WF:Hide()end'

    VALID_SCANNER_MODES = ('builtin_addon', 'chat_run', 'auto')

    def __init__(self, runtime, *, decode_strip=decode_town_strip_image, chunk_size=14,
                 scanner_mode=None, prefer_builtin=True, builtin_detect_timeout=1.5):
        if scanner_mode is None:
            mode = 'builtin_addon' if prefer_builtin else 'chat_run'
        else:
            mode = str(scanner_mode)
        if mode not in self.VALID_SCANNER_MODES:
            raise ValueError(f'invalid scanner_mode: {mode!r}')
        self.runtime = runtime
        self.decode_strip = decode_strip
        self.chunk_size = chunk_size
        self.scanner_mode = mode
        self.prefer_builtin = (mode != 'chat_run')
        self.builtin_detect_timeout = builtin_detect_timeout
        self._seq = 0
        self._installed = False
        self._builtin = False
        self._last_builtin_seq = None

    def _next_seq(self):
        self._seq = (self._seq % 250) + 1
        return self._seq

    @staticmethod
    def merchant_status_command(seq):
        return (
            '/run local p,c={},MerchantFrame '
            '_WP(p,c and c:IsShown()and 1 or 0,1)'
            '_WP(p,CanMerchantRepair()and 1 or 0,1)'
            '_WP(p,GetRepairAllCost(),4)'
            '_WP(p,_WBM(),1)'
            'for b=0,4 do _WP(p,GetContainerNumSlots(b),1)end '
            f'_WD({RO_STRIP_KIND_MERCHANT_STATUS},{seq},p)'
        )

    @staticmethod
    def bag_bar_command(seq):
        return (
            '/run local p={}for _,n in ipairs({'
            '"MainMenuBarBackpackButton","CharacterBag0Slot","CharacterBag1Slot",'
            '"CharacterBag2Slot","CharacterBag3Slot"})do '
            'local x,y=_WC(_G[n])_WP(p,x,2)_WP(p,y,2)end '
            f'_WD({RO_STRIP_KIND_BAG_BAR},{seq},p)'
        )

    @staticmethod
    def scan_bag_command(bag_idx, start_slot, seq):
        return f'/run _WSB({int(bag_idx)},{int(start_slot)},{int(seq)})'

    def _detect_builtin_strip(self):
        """Passively detect if built-in `WowProbeTown.lua` is already emitting top micro-strip."""
        deadline = self.runtime.clock() + self.builtin_detect_timeout
        while self.runtime.running and self.runtime.clock() < deadline:
            _read_advancing(self.runtime)
            img = self.runtime.last_image
            if img is not None:
                try:
                    kind, seq, _payload = self.decode_strip(img)
                    if kind in (RO_STRIP_KIND_MERCHANT_STATUS, RO_STRIP_KIND_BAG_BAR, RO_STRIP_KIND_BAG_PAGE):
                        self._last_builtin_seq = seq
                        return True
                except ValueError:
                    pass
            self.runtime.sleep(0.05)
        return False

    def setup(self):
        if self._installed:
            return dict(ok=True, commands=0, mode='builtin_addon' if self._builtin else 'chat_run')
        if self.scanner_mode in ('builtin_addon', 'auto'):
            if self._detect_builtin_strip():
                self._builtin = True
                self._installed = True
                return dict(ok=True, commands=0, mode='builtin_addon')
            if self.scanner_mode == 'builtin_addon':
                return dict(
                    ok=False,
                    commands=0,
                    mode='builtin_addon',
                    reason='builtin_addon_strip_not_detected',
                )
        for idx, cmd in enumerate(self.SETUP_COMMANDS):
            res = send_chat_command(self.runtime, cmd, wait_after_s=0.08, chunk_size=self.chunk_size)
            if not res['ok']:
                return dict(ok=False, reason=f'setup_cmd_{idx}_' + res['reason'], state=res.get('state'))
        self._installed = True
        return dict(ok=True, commands=len(self.SETUP_COMMANDS), mode='chat_run')

    def teardown(self):
        if not self._installed or self._builtin:
            return
        try:
            st = self.runtime.latest
            if st and not st.get('dead') and not st.get('combat') and not st.get('game_menu'):
                send_chat_command(self.runtime, self.TEARDOWN_COMMAND, wait_after_s=0.08, chunk_size=self.chunk_size)
        except Exception:
            pass

    def _poll_builtin_strip(self, predicate, timeout=2.5, require_new_seq=True):
        """Passively wait for a cycling `WowProbeTown.lua` frame matching `predicate(kind, payload)`."""
        deadline = self.runtime.clock() + timeout
        last_err = None
        baseline_seq = self._last_builtin_seq if require_new_seq else None
        while self.runtime.running and self.runtime.clock() < deadline:
            _read_advancing(self.runtime)
            img = self.runtime.last_image
            if img is not None:
                try:
                    kind, seq, payload = self.decode_strip(img)
                    if baseline_seq is not None and seq == baseline_seq:
                        self.runtime.sleep(0.04)
                        continue
                    self._last_builtin_seq = seq
                    baseline_seq = seq
                    if predicate(kind, payload):
                        return kind, seq, payload
                except ValueError as exc:
                    last_err = exc
            self.runtime.sleep(0.04)
        raise RuntimeError(f'builtin_town_strip_timeout(err={last_err})')

    def _query_strip(self, cmd, expected_kind, expected_seq, timeout=1.5):
        if self._builtin:
            _kind, _seq, payload = self._poll_builtin_strip(
                lambda k, _p: k == expected_kind,
                timeout=max(timeout, 10.0),
            )
            return payload
        res = send_chat_command(self.runtime, cmd, wait_after_s=0.10, chunk_size=self.chunk_size)
        if not res['ok']:
            raise RuntimeError('chat_query_' + res['reason'])
        deadline = self.runtime.clock() + timeout
        last_err = None
        while self.runtime.running and self.runtime.clock() < deadline:
            _read_advancing(self.runtime)
            img = self.runtime.last_image
            if img is not None:
                try:
                    kind, seq, payload = self.decode_strip(img)
                    if kind == expected_kind and seq == expected_seq:
                        return payload
                except ValueError as exc:
                    last_err = exc
            self.runtime.sleep(0.06)
        raise RuntimeError(f'town_strip_timeout(kind={expected_kind},seq={expected_seq},err={last_err})')

    def read_merchant_status(self):
        seq = self._next_seq()
        payload = self._query_strip(
            self.merchant_status_command(seq),
            RO_STRIP_KIND_MERCHANT_STATUS,
            seq,
        )
        if len(payload) < 12:
            raise RuntimeError(f'short_merchant_status_payload:{len(payload)}')
        merchant_shown = bool(payload[0])
        can_repair = bool(payload[1])
        repair_cost, off = _parse_u32(payload, 2)
        open_bags_mask = payload[off]
        bag_slots = [payload[off + 1 + b] for b in range(5)]
        return dict(
            merchant_shown=merchant_shown,
            can_repair=can_repair,
            repair_cost=repair_cost,
            open_bags_mask=open_bags_mask,
            bag_slots=bag_slots,
        )

    def read_bag_bar_coords(self):
        seq = self._next_seq()
        payload = self._query_strip(
            self.bag_bar_command(seq),
            RO_STRIP_KIND_BAG_BAR,
            seq,
        )
        if len(payload) < 20:
            raise RuntimeError(f'short_bag_bar_payload:{len(payload)}')
        coords = {}
        off = 0
        for bag_idx in range(5):
            rx, off = _parse_u16(payload, off)
            ry, off = _parse_u16(payload, off)
            coords[bag_idx] = (rx, ry)
        return coords

    def _scan_bag_builtin(self, bag_idx, timeout=16.0):
        """Passively collect a complete page chain for `bag_idx` from `WowProbeTown.lua`."""
        # Wait for a non-BAG_PAGE boundary frame (MERCHANT_STATUS or BAG_BAR) so we always
        # capture page 1 first and never join mid-bag on a trailing page.
        self._poll_builtin_strip(
            lambda k, _p: k in (RO_STRIP_KIND_MERCHANT_STATUS, RO_STRIP_KIND_BAG_BAR),
            timeout=timeout,
            require_new_seq=True,
        )
        items = []
        frame_idx = 0
        close_xy = (0, 0)
        total_non_empty = 0
        non_grey_count = 0
        expected_start = 1
        deadline = self.runtime.clock() + timeout
        while self.runtime.running and self.runtime.clock() < deadline:
            rem = max(0.2, deadline - self.runtime.clock())
            _k, _s, payload = self._poll_builtin_strip(
                lambda k, p: k == RO_STRIP_KIND_BAG_PAGE and len(p) >= 10 and p[0] == bag_idx,
                timeout=rem,
                require_new_seq=True,
            )
            frame_idx = payload[1]
            next_slot = payload[2]
            item_count = payload[3]
            if next_slot != 0 and next_slot <= expected_start:
                # Wrapped back to an earlier page after a skipped frame; wait for expected_start page.
                continue
            total_non_empty += payload[4]
            non_grey_count += payload[5]
            cx, off = _parse_u16(payload, 6)
            cy, off = _parse_u16(payload, off)
            close_xy = (cx, cy)
            seen_slots = {it['slot'] for it in items}
            for _ in range(item_count):
                if off + 17 > len(payload):
                    raise RuntimeError('truncated_bag_item_entry')
                slot = payload[off]
                item_idx = payload[off + 1]
                rx, off = _parse_u16(payload, off + 2)
                ry, off = _parse_u16(payload, off)
                item_id, off = _parse_u32(payload, off)
                cnt = payload[off]
                val, off = _parse_u32(payload, off + 1)
                qual = payload[off]
                flags = payload[off + 1]
                off += 2
                if slot in seen_slots:
                    continue
                seen_slots.add(slot)
                items.append(dict(
                    bag=bag_idx,
                    slot=slot,
                    frame_idx=frame_idx,
                    item_idx=item_idx,
                    raw_x=rx,
                    raw_y=ry,
                    item_id=item_id,
                    count=cnt,
                    unit_sell_price=val,
                    quality=qual,
                    flags=flags,
                    is_quest=bool(flags & ITEM_FLAG_QUEST),
                    is_bound=bool(flags & ITEM_FLAG_BOUND),
                    is_consumable=bool(flags & ITEM_FLAG_CONSUMABLE),
                    locked=bool(flags & ITEM_FLAG_LOCKED),
                    readable=bool(flags & ITEM_FLAG_READABLE),
                    is_equipped=bool(flags & ITEM_FLAG_EQUIPPED),
                ))
            if next_slot == 0 or next_slot <= expected_start:
                break
            expected_start = next_slot
        return dict(
            bag=bag_idx,
            frame_idx=frame_idx,
            close_xy=close_xy,
            total_non_empty=total_non_empty,
            non_grey_count=non_grey_count,
            items=items,
        )

    def scan_bag(self, bag_idx):
        if self._builtin:
            return self._scan_bag_builtin(bag_idx)
        items = []
        frame_idx = 0
        close_xy = (0, 0)
        total_non_empty = 0
        non_grey_count = 0
        start_slot = 1
        for _page in range(20):
            seq = self._next_seq()
            payload = self._query_strip(
                self.scan_bag_command(bag_idx, start_slot, seq),
                RO_STRIP_KIND_BAG_PAGE,
                seq,
            )
            if len(payload) < 10:
                raise RuntimeError(f'short_bag_page_payload:{len(payload)}')
            p_bag = payload[0]
            if p_bag != bag_idx:
                raise RuntimeError(f'bag_page_mismatch:{p_bag}!={bag_idx}')
            frame_idx = payload[1]
            next_slot = payload[2]
            item_count = payload[3]
            total_non_empty += payload[4]
            non_grey_count += payload[5]
            cx, off = _parse_u16(payload, 6)
            cy, off = _parse_u16(payload, off)
            close_xy = (cx, cy)
            seen_slots = {it['slot'] for it in items}
            for _ in range(item_count):
                if off + 17 > len(payload):
                    raise RuntimeError('truncated_bag_item_entry')
                slot = payload[off]
                item_idx = payload[off + 1]
                rx, off = _parse_u16(payload, off + 2)
                ry, off = _parse_u16(payload, off)
                item_id, off = _parse_u32(payload, off)
                cnt = payload[off]
                val, off = _parse_u32(payload, off + 1)
                qual = payload[off]
                flags = payload[off + 1]
                off += 2
                if slot in seen_slots:
                    continue
                seen_slots.add(slot)
                items.append(dict(
                    bag=bag_idx,
                    slot=slot,
                    frame_idx=frame_idx,
                    item_idx=item_idx,
                    raw_x=rx,
                    raw_y=ry,
                    item_id=item_id,
                    count=cnt,
                    unit_sell_price=val,
                    quality=qual,
                    flags=flags,
                    is_quest=bool(flags & ITEM_FLAG_QUEST),
                    is_bound=bool(flags & ITEM_FLAG_BOUND),
                    is_consumable=bool(flags & ITEM_FLAG_CONSUMABLE),
                    locked=bool(flags & ITEM_FLAG_LOCKED),
                    readable=bool(flags & ITEM_FLAG_READABLE),
                    is_equipped=bool(flags & ITEM_FLAG_EQUIPPED),
                ))
            if next_slot == 0 or next_slot <= start_slot:
                break
            start_slot = next_slot
        return dict(
            bag=bag_idx,
            frame_idx=frame_idx,
            close_xy=close_xy,
            total_non_empty=total_non_empty,
            non_grey_count=non_grey_count,
            items=items,
        )


class _TaxiControlProbe(ReadOnlyLuaMerchantScanner):
    """Return a checksummed, fresh observation of one unambiguous control."""

    SETUP_COMMANDS = ReadOnlyLuaMerchantScanner.SETUP_COMMANDS[:4] + (
        next(cmd for cmd in ReadOnlyLuaMerchantScanner.SETUP_COMMANDS
             if cmd.startswith('/run function _WC(')),
        '/run function _WTF(t) for _,r in ipairs({t:GetRegions()})do if r:GetObjectType()=="Texture"and r:IsVisible()and tostring(r:GetTexture()):lower():find("taxigossipicon",1,true)then return true end end end',
        '/run function _WTB(prefix,i) local b=_G[prefix..i]if b and b:IsVisible()then return b end end',
        '/run function _WTN(k,n,i,b) if n~=0 then return -1,0,0,0 end local x,y=_WC(b)return k,i,x,y end',
        '/run function _WTT() local n=0 for i=1,NumTaxiNodes()do if TaxiNodeGetType(i)=="CURRENT"and TaxiNodeName(i)==_WTS then n=n+1 end end return n end',
        '/run function _WTR() local n,j,x,y=0,0,0,0 for i=1,NumTaxiNodes()do local b=_WTB("TaxiButton",i)if b and TaxiNodeGetType(i)=="REACHABLE"and TaxiNodeName(i)==_WTD then n,j,x,y=_WTN(1,n,i,b)end end return n,j,x,y end',
        '/run function _WTG() local n,j,x,y=0,0,0,0 for i=1,32 do local b=_WTB("GossipTitleButton",i)if b and _WTF(b)then n,j,x,y=_WTN(2,n,i,b)end end return n,j,x,y end',
        '/run function _WTO() if TaxiFrame and TaxiFrame:IsVisible()then if _WTT()==1 then return _WTR()end elseif GossipFrame and GossipFrame:IsVisible()then return _WTG()end return 0,0,0,0 end',
        '/run function _WTQ(q) local n,i,x,y=_WTO()local p={math.max(0,n),i}_WP(p,x,2)_WP(p,y,2)_WD(4,q,p)end',
    )

    def control(self, source, destination):
        seq = self._next_seq()
        commands = (
            '/run _WTS=' + _taxi_lua_name(source),
            '/run _WTD=' + _taxi_lua_name(destination),
        )
        for cmd in commands:
            result = send_chat_command(self.runtime, cmd, wait_after_s=0.08)
            if not result['ok']:
                raise RuntimeError('taxi_name_query_' + result['reason'])
        payload = self._query_strip(f'/run _WTQ({seq})', 4, seq)
        if len(payload) != 6:
            raise ValueError('invalid taxi control payload')
        kind, index = payload[:2]
        point = (int.from_bytes(payload[2:4], 'little'), int.from_bytes(payload[4:6], 'little'))
        if kind not in (1, 2) or not index or not all(point):
            return 0, 0, None
        return kind, index, point


def _trainer_term(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip().encode('utf-8')) > 48:
        raise ValueError('trainer name or rank must be 1–48 UTF-8 bytes')
    return value.strip()


class _TrainerControlProbe(ReadOnlyLuaMerchantScanner):
    """Inspect trainer rows, selection and spellbook without buying through Lua."""

    KIND = 5
    SETUP_COMMANDS = _TaxiControlProbe.SETUP_COMMANDS[:5] + (
        '/run function _WNM(n,r)return n and n:lower()==_WNN and (_WNR=="" or (r or ""):lower()==_WNR)end',
        '/run function _WNH(r)local h=0 for i=1,#r do h=(h*31+r:byte(i))%65521 end return h end',
        '/run function _WNK()local k,h=0,0 for t=1,GetNumSpellTabs()do local _,_,o,c=GetSpellTabInfo(t)for i=o+1,o+c do local n,r=GetSpellName(i,BOOKTYPE_SPELL)if _WNM(n,r)then k=k+1 h=(h+_WNH(r or ""))%65521 end end end return k,h end',
        '/run function _WNI()local j,k,m=0,0,0 for i=1,GetNumTrainerServices()do local n,r,s=GetTrainerServiceInfo(i)if s~="header" and _WNM(n,r)then m=m+1 if s=="available"then j=i k=k+1 end end end return j,k,m end',
        '/run function _WNB(j,o)if j==0 then return 0,nil end local i=j-o if i<1 then return 12,ClassTrainerListScrollFrameScrollBarScrollUpButton end if i>11 then return 13,ClassTrainerListScrollFrameScrollBarScrollDownButton end',
        '/run function _WNV(j,o)local i,b=_WNB(j,o)if i then return i,b end local r=_G["ClassTrainerSkill"..(j-o)]if r and r:GetID()==j then return j-o,r end return 0,nil end',
        '/run function _WNC(p,b)local x,y=_WC(b)_WP(p,x,2)_WP(p,y,2)end',
        '/run function _WNQ(q)local p={0}if ClassTrainerFrame and ClassTrainerFrame:IsVisible()then p[1]=1 _WNP(p)end local k,h=_WNK()_WP(p,k,2)_WP(p,h,2)_WD(5,q,p)end',
        '/run function _WNP(p)local j,k,m=_WNI()local i,b=_WNV(j,FauxScrollFrame_GetOffset(ClassTrainerListScrollFrame))_WP(p,j,2)_WP(p,k,2)_WP(p,m,2)_WP(p,i,1)_WNC(p,b) _WNS(p,j)end',
        '/run function _WNS(p,j)local s=GetTrainerSelectionIndex()_WP(p,s,2)_WP(p,j>0 and GetTrainerServiceCost(j) or 0,4)_WNC(p,ClassTrainerTrainButton)end',
    )

    def set_target(self, name, rank):
        for var, text in (('_WNN', name), ('_WNR', rank or '')):
            # Escape bytes before interpolating into Lua; lower in the client to match its locale.
            literal = ''.join(f'\\{byte:03d}' for byte in text.encode('utf-8'))
            sent = send_chat_command(self.runtime, f'/run {var}=("{literal}"):lower()', wait_after_s=0.08)
            if not sent['ok']:
                raise RuntimeError('trainer_name_query_' + sent['reason'])

    def snapshot(self):
        seq = self._next_seq()
        payload = self._query_strip(f'/run _WNQ({seq})', self.KIND, seq)
        if len(payload) == 5 and payload[0] == 0:
            return dict(open=False, known=_parse_u16(payload, 1)[0], rank_sum=_parse_u16(payload, 3)[0])
        if len(payload) != 26 or payload[0] != 1:
            raise ValueError('invalid trainer control payload')
        index, count, listed = (_parse_u16(payload, off)[0] for off in (1, 3, 5))
        return dict(open=True, index=index, available=count, listed=listed, row=payload[7],
                    point=tuple(_parse_u16(payload, off)[0] for off in (8, 10)),
                    selected=_parse_u16(payload, 12)[0], cost=_parse_u32(payload, 14)[0],
                    train_point=tuple(_parse_u16(payload, off)[0] for off in (18, 20)),
                    known=_parse_u16(payload, 22)[0], rank_sum=_parse_u16(payload, 24)[0])


def train_named_spell(runtime, spell_name, *, rank=None, max_scroll_steps=60):
    """Buy one exact skill in an open trainer window. Names and ranks use the client language."""
    name = _trainer_term(spell_name)
    rank = _trainer_term(rank) if rank is not None else None
    rec = dict(result='not_started', spell_name=name, rank=rank, spent=0)
    probe = _TrainerControlProbe(runtime, scanner_mode='chat_run')
    scroll_limit = max(0, int(max_scroll_steps))
    try:
        setup = probe.setup()
        if not setup['ok']:
            rec.update(result='trainer_probe_failed', detail=setup['reason'])
            return rec
        probe.set_target(name, rank)
        scroll_buttons = {12: 'ClassTrainerListScrollFrameScrollBarScrollUpButton',
                          13: 'ClassTrainerListScrollFrameScrollBarScrollDownButton'}
        for step in range(scroll_limit + 1):
            view = probe.snapshot()
            if not view['open']:
                rec['result'] = 'trainer_not_open'
                return rec
            if view['available'] != 1:
                rec['result'] = ('ambiguous_spell' if view['available'] > 1 else
                                 'already_known' if view['known'] else
                                 'spell_unavailable' if view['listed'] else 'spell_not_listed')
                return rec
            row = view['row']
            if 1 <= row <= 11 and all(view['point']):
                break
            if row not in scroll_buttons or not all(view['point']) or step >= scroll_limit:
                rec['result'] = 'spell_row_not_visible'
                return rec
            if not click_named_button(runtime, view['point'], scroll_buttons[row], coord_space='raw')['ok']:
                rec['result'] = 'trainer_scroll_failed'
                return rec

        if not click_named_button(runtime, view['point'], f'ClassTrainerSkill{row}', coord_space='raw')['ok']:
            rec['result'] = 'spell_row_not_focused'
            return rec
        checked = probe.snapshot()
        if (not checked['open'] or checked['available'] != 1 or
                checked['selected'] != checked['index'] or not all(checked['train_point'])):
            rec['result'] = 'spell_selection_not_verified'
            return rec
        state = _read_advancing(runtime)
        before = state['money']
        if before < checked['cost']:
            rec['result'] = 'not_enough_money'
            return rec
        rec['train_button'] = click_named_button(runtime, checked['train_point'],
                                                  'ClassTrainerTrainButton', coord_space='raw',
                                                  state_guard=lambda s: not s.get('chat_open')
                                                  and not s.get('game_menu') and s.get('money') == before)
        if not rec['train_button']['ok']:
            rec['result'] = 'train_button_not_focused'
            return rec
        rec['result'] = 'purchase_unverified'
        runtime.sleep(1.3)
        after = probe.snapshot()
        rec['spent'] = before - _read_advancing(runtime)['money']
        book_changed = (after['known'] > checked['known'] or
                        after['known'] == checked['known'] > 0 and after['rank_sum'] != checked['rank_sum'])
        if book_changed and rec['spent'] == checked['cost']:
            rec['result'] = 'trained'
        return rec
    except (RuntimeError, ValueError) as exc:
        if rec['result'] != 'purchase_unverified':
            rec['result'] = 'trainer_probe_failed'
        rec['detail'] = str(exc)
        return rec
    finally:
        probe.teardown()


def _toggle_bag_via_bar(runtime, bag_idx, bag_bar_coords, *, budget=4.5, max_attempts=2):
    xy_pt = bag_bar_coords.get(bag_idx)
    if not xy_pt or (xy_pt[0] == 0 and xy_pt[1] == 0):
        return dict(ok=False, reason='bag_bar_coord_unavailable', bag=bag_idx)
    btn_name = BAG_BAR_BUTTON_NAMES[bag_idx]
    res = None
    for _ in range(max_attempts):
        res = click_named_button(runtime, xy_pt, btn_name, button='left', coord_space='raw', budget=budget)
        if res['ok']:
            runtime.sleep(0.28)
            return res
        runtime.sleep(0.10)
    return res


def _close_bag_frame(runtime, bag_idx, frame_idx, close_xy, bag_bar_coords, *, budget=4.0):
    if frame_idx and close_xy and (close_xy[0] > 0 or close_xy[1] > 0):
        res = click_named_button(
            runtime,
            close_xy,
            f'ContainerFrame{frame_idx}CloseButton',
            button='left',
            coord_space='raw',
            budget=budget,
        )
        if res['ok']:
            runtime.sleep(0.25)
            return res
    return _toggle_bag_via_bar(runtime, bag_idx, bag_bar_coords, budget=budget)


def _wait_sale_confirmation(runtime, pre_money, pre_bags, *, timeout_s=1.6):
    """Wait for advancing frames confirming money increase and (when refreshed) bag_items decrease.

    Note: `WowProbeLive.lua` updates `money` every tick (~0.1s) and `bag_items` every
    10 ticks (~1.0s), so polling up to ~1.6s captures both post-conditions reliably.
    """
    deadline = runtime.clock() + timeout_s
    latest = _read_advancing(runtime)
    while runtime.running and runtime.clock() < deadline:
        latest = _read_advancing(runtime)
        if latest.get('dead') or latest.get('combat'):
            return latest, 'combat_or_dead'
        money_delta = latest.get('money', 0) - pre_money
        bag_delta = pre_bags - latest.get('bag_items', pre_bags)
        if money_delta > 0 and bag_delta >= 1:
            return latest, 'money_and_bag'
        runtime.sleep(0.08)
    money_delta = latest.get('money', 0) - pre_money
    bag_delta = pre_bags - latest.get('bag_items', pre_bags)
    if money_delta > 0 and bag_delta >= 1:
        return latest, 'money_and_bag'
    if money_delta > 0:
        return latest, 'money_only'
    if bag_delta >= 1:
        return latest, 'bag_only'
    return latest, 'no_delta'


def vendor_sell_junk(
    runtime,
    *,
    npc_name='Kurran Steele',
    face_heading=1.10,
    scan_points=KURRAN_SCAN_POINTS,
    already_open=False,
    do_repair=True,
    close_after=True,
    max_sales=64,
    max_slot_retries=2,
    budget_s=120.0,
    confirm_timeout_s=1.6,
    protected_item_ids=DEFAULT_PROTECTED_ITEM_IDS,
    max_quality=0,
    sell_profile=None,
    scanner=None,
    scanner_mode='builtin_addon',
    lease_type=TimedKey,
):
    """Sell Poor (quality == 0) junk items at a WotLK 3.3.5a merchant, then repair & audit.

    WotLK 3.3.5a has no native `MerchantSellAllJunkButton`, so selling proceeds by:
      1. Opening the verified merchant window (unless `already_open=True`).
      2. Scanning bags 0..4 via read-only Lua (`GetItemInfo`, `GetContainerItemQuestInfo`,
         hidden read-only tooltip Soulbound/Quest/Conjured check) — never guessing by color.
      3. Enforcing Python-side `is_sellable_junk_item` protection (never sells green+,
         white/common, quest, food/water/consumables, conjured, bound, or equipped items).
      4. Opening one junk-bearing bag at a time in `ContainerFrame1` (bottom-right, strictly
         below the 7px telemetry strip), right-clicking each verified `ContainerFrame<F>Item<I>`
         with `mouse_focus_hash` confirmation, and dual-verifying `money` + `bag_items` deltas.
      5. Reusing `MerchantRepairAllButton` repair-all and read-only durability audit.
    """
    started = runtime.clock()
    deadline = started + budget_s
    rec = dict(
        result='init',
        npc_name=npc_name,
        sell_profile=sell_profile or ('conservative' if int(max_quality) <= 0 else f'max_quality_{int(max_quality)}'),
        interact=None,
        merchant_status=None,
        money_before=0,
        bag_items_before=0,
        money_after_sell=0,
        bag_items_after_sell=0,
        sell_money_delta=0,
        sell_bag_delta=0,
        non_grey_count=0,
        sold=[],
        skipped=[],
        failed_slots=[],
        repair=None,
        money_after_repair=0,
        repair_cost_delta=0,
        audit_queries=[],
        close=None,
        elapsed_s=0.0,
    )

    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat') or state.get('game_menu'):
        rec['result'] = 'unsafe_state'
        rec['final'] = state
        rec['elapsed_s'] = round(runtime.clock() - started, 2)
        return rec

    if not already_open:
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
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            return rec
        state = inter['state']
        runtime.io.capture(runtime.telemetry.capture, 'sell_merchant_opened.png')

    rec['money_before'] = state.get('money', 0)
    rec['bag_items_before'] = state.get('bag_items', 0)

    sc = scanner or ReadOnlyLuaMerchantScanner(runtime, scanner_mode=scanner_mode)
    aborted_reason = None
    try:
        runtime.phase('town_sell_scan')
        setup_res = sc.setup()
        rec['scanner_mode'] = setup_res.get('mode', 'unknown')
        if not setup_res.get('ok'):
            rec['result'] = 'scanner_' + setup_res.get('reason', 'setup_failed')
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            return rec

        mstatus = sc.read_merchant_status()
        rec['merchant_status'] = mstatus
        if not mstatus.get('merchant_shown'):
            rec['result'] = 'merchant_not_open'
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            return rec

        bag_bar_coords = sc.read_bag_bar_coords()
        bag_slots = mstatus.get('bag_slots', [16, 0, 0, 0, 0])

        # Survey all bags read-only first so we only open bags that actually hold eligible grey junk.
        bags_with_junk = []
        for bag_idx in range(5):
            if bag_idx >= len(bag_slots) or bag_slots[bag_idx] <= 0:
                continue
            if runtime.clock() >= deadline:
                aborted_reason = 'budget_exhausted'
                break
            scan = sc.scan_bag(bag_idx)
            rec['non_grey_count'] += int(scan.get('non_grey_count', 0))
            eligible_in_bag = []
            for item in scan.get('items', ()):
                ok, reason = is_sellable_junk_item(
                    item,
                    protected_item_ids=protected_item_ids,
                    max_quality=max_quality,
                    sell_profile=sell_profile,
                )
                if ok:
                    eligible_in_bag.append(item)
                else:
                    rec['skipped'].append(dict(
                        bag=item.get('bag'),
                        slot=item.get('slot'),
                        item_id=item.get('item_id'),
                        quality=item.get('quality'),
                        count=item.get('count'),
                        unit_sell_price=item.get('unit_sell_price'),
                        reason=reason,
                    ))
            if eligible_in_bag:
                bags_with_junk.append(bag_idx)

        # Process already-open junk bag first (usually Bag 0 auto-opened with MerchantFrame).
        open_mask = int(mstatus.get('open_bags_mask', 0))
        bags_with_junk.sort(key=lambda b: (0 if (open_mask & (1 << b)) else 1, b))

        # Close any currently open bags that do NOT have junk so ContainerFrame1 stays clear.
        for b in range(5):
            if (open_mask & (1 << b)) and (not bags_with_junk or b != bags_with_junk[0]):
                if runtime.clock() >= deadline:
                    break
                _toggle_bag_via_bar(runtime, b, bag_bar_coords, budget=min(4.0, max(0.5, deadline - runtime.clock())))

        runtime.phase('town_sell_junk')
        for bag_idx in bags_with_junk:
            if aborted_reason is not None:
                break
            if not runtime.running:
                aborted_reason = 'interrupted'
                break
            if runtime.clock() >= deadline:
                aborted_reason = 'budget_exhausted'
                break
            if len(rec['sold']) >= max_sales:
                aborted_reason = 'max_sales_reached'
                break

            cur_status = sc.read_merchant_status()
            if not cur_status.get('merchant_shown'):
                aborted_reason = 'merchant_closed_mid_sell'
                break

            cur_open = int(cur_status.get('open_bags_mask', 0))
            # Close other open bags before opening `bag_idx` so it anchors in ContainerFrame1 (below telemetry strip).
            closed_any = False
            for other_b in range(5):
                if other_b != bag_idx and (cur_open & (1 << other_b)):
                    _toggle_bag_via_bar(
                        runtime,
                        other_b,
                        bag_bar_coords,
                        budget=min(4.0, max(0.5, deadline - runtime.clock())),
                    )
                    closed_any = True
            if closed_any:
                # Re-read mask because toggling Bag 0 (MainMenuBarBackpackButton) can close all bags in WotLK 3.3.5a.
                cur_status = sc.read_merchant_status()
                cur_open = int(cur_status.get('open_bags_mask', 0))

            opened_here = False
            if not (cur_open & (1 << bag_idx)):
                open_res = _toggle_bag_via_bar(
                    runtime,
                    bag_idx,
                    bag_bar_coords,
                    budget=min(4.5, max(0.5, deadline - runtime.clock())),
                )
                if not open_res.get('ok'):
                    rec['failed_slots'].append(dict(bag=bag_idx, slot=None, reason='bag_open_' + open_res.get('reason', 'failed')))
                    continue
                opened_here = True

            bag_scan = sc.scan_bag(bag_idx)
            frame_idx = bag_scan.get('frame_idx', 0)
            close_xy = bag_scan.get('close_xy', (0, 0))
            if not frame_idx:
                rec['failed_slots'].append(dict(bag=bag_idx, slot=None, reason='bag_frame_not_visible'))
                continue

            for item in bag_scan.get('items', ()):
                if not runtime.running:
                    aborted_reason = 'interrupted'
                    break
                if runtime.clock() >= deadline:
                    aborted_reason = 'budget_exhausted'
                    break
                if len(rec['sold']) >= max_sales:
                    aborted_reason = 'max_sales_reached'
                    break

                ok, reason = is_sellable_junk_item(
                    item,
                    protected_item_ids=protected_item_ids,
                    max_quality=max_quality,
                    sell_profile=sell_profile,
                )
                if not ok:
                    continue

                raw_xy = (item.get('raw_x', 0), item.get('raw_y', 0))
                item_idx = item.get('item_idx', 0)
                if not item_idx or (raw_xy[0] == 0 and raw_xy[1] == 0):
                    rec['failed_slots'].append(dict(
                        bag=bag_idx,
                        slot=item.get('slot'),
                        item_id=item.get('item_id'),
                        reason='slot_coord_unavailable',
                    ))
                    continue

                btn_name = f'ContainerFrame{frame_idx}Item{item_idx}'
                expected_gain = int(item['unit_sell_price']) * int(item['count'])
                sold_entry = None
                last_fail_reason = 'no_delta'

                for attempt in range(1, max_slot_retries + 1):
                    rem = deadline - runtime.clock()
                    if rem <= 0.4:
                        aborted_reason = 'budget_exhausted'
                        break

                    pre_st = _read_advancing(runtime)
                    if pre_st.get('dead') or pre_st.get('combat'):
                        aborted_reason = 'combat_or_dead'
                        break
                    pre_money = pre_st.get('money', 0)
                    pre_bags = pre_st.get('bag_items', 0)

                    click_res = click_named_button(
                        runtime,
                        raw_xy,
                        btn_name,
                        button='right',
                        coord_space='raw',
                        budget=min(4.5, rem),
                        tolerance=5.0,
                    )
                    if not click_res['ok']:
                        last_fail_reason = 'click_' + click_res['reason']
                        if click_res.get('state') and (click_res['state'].get('dead') or click_res['state'].get('combat')):
                            aborted_reason = 'combat_or_dead'
                            break
                        continue

                    post_st, verified = _wait_sale_confirmation(
                        runtime,
                        pre_money,
                        pre_bags,
                        timeout_s=min(confirm_timeout_s, max(0.3, deadline - runtime.clock())),
                    )
                    if verified == 'combat_or_dead':
                        aborted_reason = 'combat_or_dead'
                        break

                    money_delta = post_st.get('money', 0) - pre_money
                    bag_delta = pre_bags - post_st.get('bag_items', pre_bags)
                    if verified in ('money_and_bag', 'money_only', 'bag_only'):
                        sold_entry = dict(
                            bag=bag_idx,
                            slot=item['slot'],
                            item_id=item['item_id'],
                            quality=item['quality'],
                            count=item['count'],
                            unit_sell_price=item['unit_sell_price'],
                            expected_gain=expected_gain,
                            money_before=pre_money,
                            money_after=post_st.get('money', 0),
                            money_delta=money_delta,
                            bag_items_before=pre_bags,
                            bag_items_after=post_st.get('bag_items', pre_bags),
                            bag_delta=bag_delta,
                            button_name=btn_name,
                            verified=verified,
                            attempts=attempt,
                        )
                        rec['sold'].append(sold_entry)
                        break

                    last_fail_reason = 'no_money_or_bag_delta'
                    # Verify merchant window is still open before retrying.
                    chk = sc.read_merchant_status()
                    if not chk.get('merchant_shown'):
                        aborted_reason = 'merchant_closed_mid_sell'
                        break

                if aborted_reason is not None:
                    break
                if sold_entry is None:
                    rec['failed_slots'].append(dict(
                        bag=bag_idx,
                        slot=item['slot'],
                        item_id=item['item_id'],
                        button_name=btn_name,
                        reason=last_fail_reason,
                    ))

            # Always close the bag frame we processed so the next bag opens cleanly in ContainerFrame1.
            if aborted_reason not in ('combat_or_dead', 'interrupted') and (opened_here or len(bags_with_junk) > 1 or close_after):
                if runtime.clock() < deadline:
                    _close_bag_frame(
                        runtime,
                        bag_idx,
                        frame_idx,
                        close_xy,
                        bag_bar_coords,
                        budget=min(4.0, max(0.5, deadline - runtime.clock())),
                    )

        # Allow one final bag_count tick (~1.1s) after selling so bag_items_after_sell is fresh.
        if rec['sold'] and aborted_reason not in ('combat_or_dead', 'interrupted'):
            if any(s['verified'] == 'money_only' for s in rec['sold'][-1:]):
                runtime.sleep(1.1)
        after_sell_st = _read_advancing(runtime)
        rec['money_after_sell'] = after_sell_st.get('money', 0)
        rec['bag_items_after_sell'] = after_sell_st.get('bag_items', 0)
        rec['sell_money_delta'] = rec['money_after_sell'] - rec['money_before']
        rec['sell_bag_delta'] = rec['bag_items_before'] - rec['bag_items_after_sell']
        runtime.io.capture(runtime.telemetry.capture, 'sell_after_junk.png')

        # Post-sale repair-all + durability audit (reusing verified repair_and_audit_at_merchant pattern).
        if do_repair and aborted_reason not in ('combat_or_dead', 'interrupted', 'merchant_closed_mid_sell'):
            runtime.phase('town_repair_after_sell')
            rep_status = sc.read_merchant_status()
            if rep_status.get('merchant_shown') and rep_status.get('can_repair') and rep_status.get('repair_cost', 0) > 0:
                money_before_rep = _read_advancing(runtime).get('money', 0)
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
                runtime.sleep(0.45)
                after_rep = _read_advancing(runtime)
                rec['repair'] = rep
                rec['money_after_repair'] = after_rep.get('money', 0)
                rec['repair_cost_delta'] = money_before_rep - rec['money_after_repair']
                runtime.io.capture(runtime.telemetry.capture, 'sell_after_repair.png')
            else:
                reason = 'no_repair_needed' if rep_status.get('can_repair') else 'merchant_cannot_repair'
                rec['repair'] = dict(ok=True, reason=reason, repair_cost=rep_status.get('repair_cost', 0))
                rec['money_after_repair'] = rec['money_after_sell']
                rec['repair_cost_delta'] = 0

            # Read-only durability audit print for screenshot evidence (skip in zero-chat builtin_addon mode).
            if rec.get('scanner_mode') != 'builtin_addon' and not after_sell_st.get('dead') and not after_sell_st.get('combat'):
                q_dur = send_chat_command(
                    runtime,
                    '/run local t={};for s=1,19 do local c,m=GetInventoryItemDurability(s);if m then t[#t+1]=s..":"..c.."/"..m end end;print("DUR",table.concat(t," "))',
                    wait_after_s=0.35,
                )
                rec['audit_queries'].append(dict(kind='durability', ok=q_dur['ok']))
                runtime.io.capture(runtime.telemetry.capture, 'sell_audit_durability.png')
        else:
            rec['money_after_repair'] = rec['money_after_sell']

        if close_after and aborted_reason not in ('combat_or_dead', 'interrupted', 'merchant_closed_mid_sell'):
            rec['close'] = click_named_button(runtime, UIPARENT_MERCHANT_CLOSE, 'MerchantFrameCloseButton', budget=4.5)
            runtime.sleep(0.25)

    except Exception as exc:
        aborted_reason = f'scanner_error:{exc}'
    finally:
        if toggled_bag_for_probe and hasattr(runtime, 'tap_key'):
            try:
                # Close any bag we opened to wake WowProbeTown.lua (ESC safely closes open bags without opening menu if a bag is open;
                # or re-tap 'B' only if backpack is still open).
                if sc._installed:
                    ms_end = sc.read_merchant_status()
                    if int(ms_end.get('open_bags_mask', 0)) != 0:
                        runtime.tap_key(0x42)
                        runtime.sleep(0.2)
            except Exception:
                pass
        sc.teardown()

    final_state = _read_advancing(runtime)
    rec['final'] = final_state
    rec['elapsed_s'] = round(runtime.clock() - started, 2)

    if aborted_reason in ('combat_or_dead', 'interrupted', 'merchant_closed_mid_sell') or (
        isinstance(aborted_reason, str) and aborted_reason.startswith('scanner_error:')
    ):
        rec['result'] = aborted_reason
    elif aborted_reason in ('budget_exhausted', 'max_sales_reached'):
        rec['result'] = 'partial_' + aborted_reason if rec['sold'] else aborted_reason
    elif rec['failed_slots']:
        rec['result'] = 'partial_with_failures' if rec['sold'] else 'sell_failed'
    elif rec['sold']:
        rec['result'] = 'sold_junk'
    else:
        rec['result'] = 'no_junk_found'
    return rec


def free_bag_slot_destroy_grey(
    runtime,
    *,
    scanner=None,
    scanner_mode='builtin_addon',
    protected_item_ids=DEFAULT_PROTECTED_ITEM_IDS,
    allow_cheap_white_fallback=True,
    budget_s=35.0,
):
    """Emergency field bag-slot recovery: destroy 1 lowest-value grey (quality == 0) item,
    falling back to 1 lowest-value non-quest/non-bound/non-conjured white junk item (quality == 1)
    when zero grey items exist and `allow_cheap_white_fallback=True` (HR-001).

    Hard red-line: NEVER destroys hearthstone, conjured water/food/gems, quest items,
    bound items, protected IDs, or green/blue/epic items (quality >= 2).
    """
    started = runtime.clock()
    deadline = started + budget_s
    rec = dict(
        ok=False,
        result='init',
        bag_items_before=0,
        bag_items_after=0,
        destroyed=None,
    )
    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat') or state.get('game_menu'):
        rec['result'] = 'unsafe_state'
        rec['final'] = state
        return rec
    rec['bag_items_before'] = int(state.get('bag_items', 0) or 0)

    sc = scanner or ReadOnlyLuaMerchantScanner(runtime, scanner_mode=scanner_mode)
    toggled_bag_for_probe = False
    try:
        setup_res = sc.setup()
        if not setup_res.get('ok') and scanner is None and scanner_mode in ('builtin_addon', 'auto'):
            # WowProbeTown.lua emits strip when any bag is open; tap 'B' (0x42) to wake it zero-chat!
            if hasattr(runtime, 'tap_key'):
                runtime.tap_key(0x42)
                toggled_bag_for_probe = True
                runtime.sleep(0.45)
                setup_res = sc.setup()
        if not setup_res.get('ok'):
            rec['result'] = 'scanner_' + setup_res.get('reason', 'setup_failed')
            return rec
        mstatus = sc.read_merchant_status()
        bag_slots = mstatus.get('bag_slots', [16, 0, 0, 0, 0])
        bag_bar_coords = sc.read_bag_bar_coords()

        grey_candidates = []
        white_candidates = []
        for bag_idx in range(5):
            if bag_idx >= len(bag_slots) or bag_slots[bag_idx] <= 0:
                continue
            if runtime.clock() >= deadline:
                rec['result'] = 'budget_exhausted'
                return rec
            scan = sc.scan_bag(bag_idx)
            for item in scan.get('items', ()):
                q = int(item.get('quality', -1) if item.get('quality') is not None else -1)
                iid = int(item.get('item_id', 0) or 0)
                if iid in protected_item_ids or item.get('is_quest') or item.get('is_conjured') or item.get('is_bound'):
                    continue
                ok_grey, _reason = is_sellable_junk_item(
                    item,
                    protected_item_ids=protected_item_ids,
                    sell_profile='conservative',
                )
                total_val = int(item.get('unit_sell_price', 0) or 0) * max(1, int(item.get('count', 1) or 1))
                if ok_grey and q == 0:
                    grey_candidates.append((total_val, bag_idx, item))
                elif allow_cheap_white_fallback and q == 1 and int(item.get('unit_sell_price', 0) or 0) > 0:
                    ok_white, _w_reason = is_sellable_junk_item(
                        item,
                        protected_item_ids=protected_item_ids,
                        sell_profile='aggressive_leveling',
                    )
                    if ok_white:
                        white_candidates.append((total_val, bag_idx, item))
            # Fast-path: as soon as we find any grey item in an earlier bag, stop scanning remaining bags
            # so field recovery finishes in ~5-8s instead of waiting ~30s for all 5 bags.
            if grey_candidates:
                break

        if grey_candidates:
            grey_candidates.sort(key=lambda t: (t[0], t[1], t[2].get('slot', 0)))
            _val, target_bag, _target_item = grey_candidates[0]
            destroy_tier = 'grey'
        elif white_candidates:
            white_candidates.sort(key=lambda t: (t[0], t[1], t[2].get('slot', 0)))
            _val, target_bag, _target_item = white_candidates[0]
            destroy_tier = 'cheap_white'
        else:
            rec['result'] = 'no_destroyable_item_found'
            return rec
        rec['tier'] = destroy_tier

        open_mask = int(mstatus.get('open_bags_mask', 0))
        opened_here = False
        # Keep any already-open bag (such as Backpack opened via 'B') open so
        # WowProbeTown.lua's read-only micro-strip never drops out mid-operation.
        if not (open_mask & (1 << target_bag)):
            open_res = _toggle_bag_via_bar(runtime, target_bag, bag_bar_coords, budget=min(4.0, max(0.5, deadline - runtime.clock())))
            if not open_res.get('ok'):
                rec['result'] = 'bag_open_' + open_res.get('reason', 'failed')
                return rec
            opened_here = True

        bag_scan = sc.scan_bag(target_bag)
        frame_idx = bag_scan.get('frame_idx', 0)
        close_xy = bag_scan.get('close_xy', (0, 0))
        if not frame_idx:
            rec['result'] = 'bag_frame_not_visible'
            return rec

        picked = None
        for it in bag_scan.get('items', ()):
            if it.get('slot') == _target_item.get('slot') and it.get('item_id') == _target_item.get('item_id'):
                picked = it
                break
        if picked is None:
            rec['result'] = 'target_slot_changed'
            return rec

        raw_xy = (picked.get('raw_x', 0), picked.get('raw_y', 0))
        item_idx = picked.get('item_idx', 0)
        if not item_idx or (raw_xy[0] == 0 and raw_xy[1] == 0):
            rec['result'] = 'slot_coord_unavailable'
            return rec

        btn_name = f'ContainerFrame{frame_idx}Item{item_idx}'
        rec['picked_debug'] = dict(
            bag=target_bag,
            slot=picked.get('slot'),
            item_id=picked.get('item_id'),
            btn=btn_name,
            raw_xy=[raw_xy[0], raw_xy[1]],
        )
        expected_hash = name_hash(btn_name)
        aim_res = aim_ui_point(
            (float(raw_xy[0]), float(raw_xy[1])),
            read=lambda: _read_advancing(runtime),
            move_rel=runtime.move_mouse_rel,
            active=_active_ui(runtime),
            focus_check=lambda s: (s.get('mouse_focus_hash') == expected_hash and not s['combat'] and not s['dead']),
            tolerance=5.0,
            max_steps=36,
            budget=max(5.0, min(8.0, deadline - runtime.clock())),
            strip_nudge=_strip_nudge(runtime),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        if not aim_res.ok:
            rec['result'] = 'pick_' + aim_res.reason
            return rec

        # Real hold-and-drag out of right-side bags into open world space (LeftDown -> smooth drag -> LeftUp)
        # so WoW 3.3.5a reliably pops the DELETE_ITEM confirmation dialog.
        backend = getattr(runtime, 'input_backend', None)
        if backend is not None and hasattr(backend, 'mouse_button'):
            backend.mouse_button('left', True)
            try:
                runtime.sleep(0.15)
                for _ in range(8):
                    runtime.move_mouse_rel(-65, -35, require_fresh=False)
                    runtime.sleep(0.05)
                runtime.sleep(0.15)
            finally:
                backend.mouse_button('left', False)
            runtime.sleep(0.20)
            # In WoW 3.3.5a, releasing a bag-item drag over WorldFrame sometimes leaves the item
            # on the cursor until a fresh LeftClick on WorldFrame triggers DELETE_ITEM.
            st_after_drag = _read_advancing(runtime)
            rec['after_drag_focus'] = st_after_drag.get('mouse_focus_hash')
            if st_after_drag.get('mouse_focus_hash') == name_hash('WorldFrame'):
                runtime.click_mouse('left', hold_s=0.06)
            rec['drop_ok'] = True
            rec['drop_reason'] = 'real_drag_and_world_click'
        else:
            # Unit-test fallback when mock runtime has no raw input_backend
            drop_raw = screen_to_raw_ui(960, 420)
            drop_res = aim_and_click(
                drop_raw,
                read=lambda: _read_advancing(runtime),
                move_rel=runtime.move_mouse_rel,
                click=lambda: runtime.click_mouse('left', hold_s=0.06),
                active=_active_ui(runtime),
                focus_check=lambda _s: True,
                tolerance=45.0,
                max_steps=32,
                budget=max(4.0, min(6.0, deadline - runtime.clock())),
                strip_nudge=_strip_nudge(runtime),
                clock=runtime.clock,
                sleep=runtime.sleep,
            )
            rec['drop_ok'] = bool(getattr(drop_res, 'ok', False))
            rec['drop_reason'] = getattr(drop_res, 'reason', None)
        runtime.sleep(0.35)

        delete_popup_candidates = (
            ('uiparent_center', (-67, 188)),
            ('uiparent_center', (-67, 176)),
            ('uiparent_center', (-67, 198)),
            ('uiparent_center', (-67, 164)),
            ('uiparent_center', (-67, 210)),
            ('uiparent_center', (-55, 184)),
            ('uiparent_center', (-80, 184)),
            ('uiparent_center', (-67, 224)),
        )
        popup_res, popup_attempts = _click_static_popup_accept(
            runtime,
            popup_candidates=delete_popup_candidates,
            budget=2.0,
        )
        confirm_ok = bool(popup_res and popup_res.get('ok'))
        if not confirm_ok:
            rec['popup_attempts'] = popup_attempts[:6]
            try:
                if hasattr(runtime, 'telemetry') and runtime.telemetry is not None:
                    runtime.telemetry.capture().save(Path(__file__).resolve().parents[2] / '.cache' / 'desktop-check' / 'hr001_popup_debug.png')
            except Exception:
                pass

        if opened_here and runtime.clock() < deadline:
            _close_bag_frame(
                runtime,
                target_bag,
                frame_idx,
                close_xy,
                bag_bar_coords,
                budget=min(3.5, max(0.5, deadline - runtime.clock())),
            )

        if not confirm_ok:
            rec['result'] = 'delete_confirm_failed'
            return rec

        runtime.sleep(1.1)
        after_st = _read_advancing(runtime)
        rec['bag_items_after'] = int(after_st.get('bag_items', rec['bag_items_before']) or 0)
        rec['final'] = after_st
        rec['destroyed'] = dict(
            bag=target_bag,
            slot=picked.get('slot'),
            item_id=picked.get('item_id'),
            count=picked.get('count'),
            unit_sell_price=picked.get('unit_sell_price'),
        )
        if rec['bag_items_after'] < rec['bag_items_before']:
            rec['ok'] = True
            rec['result'] = f'destroyed_{destroy_tier}_item'
        else:
            rec['result'] = 'bag_count_unchanged'
        return rec
    finally:
        if toggled_bag_for_probe and hasattr(runtime, 'tap_key'):
            try:
                # Close any bag we opened to wake WowProbeTown.lua (ESC safely closes open bags without opening menu if a bag is open;
                # or re-tap 'B' only if backpack is still open).
                if sc._installed:
                    ms_end = sc.read_merchant_status()
                    if int(ms_end.get('open_bags_mask', 0)) != 0:
                        runtime.tap_key(0x42)
                        runtime.sleep(0.2)
            except Exception:
                pass
        sc.teardown()
