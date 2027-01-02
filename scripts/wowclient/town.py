"""Modular town services: verified NPC interaction, repair, bag audit, vendor selling, and spell training.

Strictly adheres to the read-only Lua + external keyboard/mouse input boundary:
  - Uses normal user `/targetexact <NPC>` and strictly read-only `/run print(...)` chat queries.
  - Every UI click and world NPC right-click is gated by closed-loop relative cursor servo
    (`wowclient.cursor`) with advancing-frame `mouse_focus_hash` or `mouseover_guid` verification.
  - Never presses `Esc` (closes frames via verified `*CloseButton` focus clicks).
  - Keeps all world scan points outside the 7px telemetry strip avoidance band.
"""
from dataclasses import dataclass
import json
import math
from pathlib import Path

from client_live_state import name_hash
from client_timed_key import TimedKey

from .constants import (
    CHORD_FRIENDLY_NAMEPLATES,
    CHORD_OPEN_ALL_BAGS,
    HASH_ZONE_DUSKWOOD,
    HASH_ZONE_DUSTWALLOW,
    HASH_ZONE_ELWYNN_FOREST,
    HASH_ZONE_IRONFORGE,
    HASH_ZONE_STORMWIND,
    HASH_ZONE_STRANGLETHORN,
    HASH_ZONE_TANARIS,
    HASH_ZONE_WESTERN_PLAGUELANDS,
    HASH_ZONE_WESTFALL,
    HASH_ZONE_WETLANDS,
    HASH_ZONE_WINTERSPRING,
    UI_BASE_HEIGHT,
    UI_BASE_WIDTH_16_9,
    VK_B,
    VK_C,
    VK_ESCAPE,
    VK_RETURN,
    VK_SHIFT,
    VK_V,
    ZERO_GUID,
    ZONE_WORLD_MAP_BOUNDS,
    world_to_zone_norm,
    yards_to_norm_radius,
    zone_norm_to_world,
    zone_xy_ratio,
)
from .targeting import (
    DEFAULT_FRIENDLY_CLICK_Y_OFFSETS,
    scan_friendly_nameplate_bars,
)
from .cursor import (
    aim_and_click,
    aim_ui_point,
    raw_cursor_near_point,
    screen_to_raw_ui,
    uiparent_to_raw_ui,
)
from .navigation import (
    GOLDSHIRE_BLACKSMITH_DOOR_IN as _GOLDSHIRE_BLACKSMITH_DOOR_IN_FALLBACK,
    GOLDSHIRE_BLACKSMITH_TO_ROAD as _GOLDSHIRE_BLACKSMITH_TO_ROAD_FALLBACK,
    GOLDSHIRE_INN_DOOR_TO_FARLEY as _GOLDSHIRE_INN_DOOR_TO_FARLEY_FALLBACK,
    GOLDSHIRE_INN_FARLEY_TO_ROAD as _GOLDSHIRE_INN_FARLEY_TO_ROAD_FALLBACK,
    GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH as _GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH_FALLBACK,
    GOLDSHIRE_ROAD_TO_INN_DOOR as _GOLDSHIRE_ROAD_TO_INN_DOOR_FALLBACK,
    GOLDSHIRE_ROAD_TO_THARYNN as _GOLDSHIRE_ROAD_TO_THARYNN_FALLBACK,
    GOLDSHIRE_THARYNN_TO_ROAD as _GOLDSHIRE_THARYNN_TO_ROAD_FALLBACK,
    MENETHIL_FLIGHT_MASTER_TO_GREENBELT as _MENETHIL_FLIGHT_MASTER_TO_GREENBELT_FALLBACK,
    MENETHIL_FLIGHT_MASTER_TO_PLAZA as _MENETHIL_FLIGHT_MASTER_TO_PLAZA_FALLBACK,
    MENETHIL_INN_DOOR_TO_HELBREK as _MENETHIL_INN_DOOR_TO_HELBREK_FALLBACK,
    MENETHIL_INN_HELBREK_TO_PLAZA as _MENETHIL_INN_HELBREK_TO_PLAZA_FALLBACK,
    MENETHIL_PLAZA_TO_FLIGHT_MASTER as _MENETHIL_PLAZA_TO_FLIGHT_MASTER_FALLBACK,
    MENETHIL_PLAZA_TO_INN_DOOR as _MENETHIL_PLAZA_TO_INN_DOOR_FALLBACK,
    MENETHIL_PLAZA_TO_WETLANDS_GREENBELT as _MENETHIL_PLAZA_TO_WETLANDS_GREENBELT_FALLBACK,
    heading_to,
    trim_waypoints_from_position,
    turn_to,
    walk_to_waypoint,
    xy,
)


def build_town_nav3d(*, zone_hash=None, zone=None, map_id=None, nav3d=None):
    """Auto-assemble an available `Detour3DNavigator` for town indoor/outdoor walks.

    - If caller already passed an explicit `nav3d`, returns it unchanged.
    - Returns `None` for Ironforge (strict grate-avoidance street guard `max_stalls=0`).
    - Automatically selects the appropriate persistent `.vmap` exclusion table
      (`tanaris_vmap_exclusions.json` for Tanaris, default `nav3d_exclusions.json` otherwise).
    - Never raises if `.mmap` / `agent_wow_nav.exe` is unavailable; returns `None` cleanly.
    """
    if nav3d is not None:
        return nav3d
    zone_norm = str(zone or '').strip().lower()
    if zone_hash == HASH_ZONE_IRONFORGE or zone_norm == 'ironforge':
        return None
    try:
        from pathlib import Path
        from .nav3d import DEFAULT_EXCLUSIONS_PATH, Detour3DNavigator

        is_tanaris = (zone_hash == HASH_ZONE_TANARIS) or ('tanaris' in zone_norm) or ('gadgetzan' in zone_norm)
        excl_path = (
            Path(DEFAULT_EXCLUSIONS_PATH).with_name('tanaris_vmap_exclusions.json')
            if is_tanaris
            else DEFAULT_EXCLUSIONS_PATH
        )
        cand = Detour3DNavigator(exclusions_path=excl_path)
        if cand.available():
            return cand
    except Exception:
        return None
    return None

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
UIPARENT_TRAINER_COLLAPSE_ALL = (82, 191)
DEFAULT_TRAINER_COLLAPSE_ALL_CANDIDATES = (
    UIPARENT_TRAINER_COLLAPSE_ALL,
    (95, 191),
    (74, 191),
    (82, 186),
    (82, 196),
)
UIPARENT_TRAINER_SKILL_1 = (132, 211)
DEFAULT_TRAINER_SKILL_1_CANDIDATES = (
    UIPARENT_TRAINER_SKILL_1,
    (132, 207),
    (132, 215),
)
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

# Safe world scan grids (all y <= 600; telemetry strips now sit at TOP center raw_y 806..843).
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
ITEM_FLAG_LOOTABLE = 1 << 6
ITEM_FLAG_LOCKBOX = 1 << 7

# Verified 1-60 (and WotLK) unlocked right-click loot containers (sell_val == 0)
# that are always safe to open when out-of-combat with >=1 free bag slot.
# Used as a fallback alongside the live `ITEM_FLAG_LOOTABLE` bit from
# `GetContainerItemInfo(b, s)` 6th return (`lootable`).
DEFAULT_OPENABLE_CONTAINER_IDS = frozenset({
    20768,  # Oozing Bag
    20767,  # Scum Covered Bag
    20766,  # Slimy Bag
    5523,   # Small Barnacled Clam
    5524,   # Thick-shelled Clam
    7973,   # Big-mouth Clam
    24476,  # Jaggal Clam
    36781,  # Darkwater Clam
})

# Explicit deny-list of lockboxes / pickpocket junkboxes requiring Rogue Lockpicking.
# Combined with the read-only tooltip `ITEM_FLAG_LOCKBOX` bit so locked boxes are
# never right-clicked by the container opener.
LOCKED_LOCKBOX_ITEM_IDS = frozenset({
    4632,   # Ornate Bronze Lockbox
    4633,   # Heavy Bronze Lockbox
    4634,   # Iron Lockbox
    4636,   # Strong Iron Lockbox
    4637,   # Steel Lockbox
    4638,   # Reinforced Steel Lockbox
    5758,   # Mithril Lockbox
    5759,   # Thorium Lockbox
    5760,   # Eternium Lockbox
    16882,  # Battered Junkbox
    16883,  # Worn Junkbox
    16884,  # Sturdy Junkbox
    16885,  # Heavy Junkbox
    29569,  # Strong Junkbox
    31952,  # Khorium Lockbox
    43575,  # Reinforced Junkbox
    43622,  # Froststeel Lockbox
    43624,  # Titanium Lockbox
    45986,  # Tiny Titanium Lockbox
})

# Standard WotLK 3.3.5a LootFrame top-left UIParent button centers (used when
# Auto-Loot is disabled or inverted and LootFrame opens after right-clicking a container).
UIPARENT_LOOT_BUTTONS = (
    (43, 188),
    (43, 229),
    (43, 270),
    (43, 311),
)
UIPARENT_LOOT_CLOSE = (168, 121)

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


def is_chat_typing_disabled():
    """Return True when global zero-chat kill-switch `WOWCLIENT_NO_CHAT_TYPING` is enabled."""
    import os
    return os.environ.get('WOWCLIENT_NO_CHAT_TYPING', '').strip().lower() in ('1', 'true', 'yes', 'on')


def send_chat_command(runtime, text, *, wait_after_s=0.35, chunk_size=10, active_fn=None):
    """Send a normal chat command (e.g. `/targetexact` or read-only `/run print(...)`).

    Verifies `chat_open` transitions to `True` before typing and back to `False` after Enter.
    Uses `chunk_size=10` (~0.32s per chunk) so FrameGuard's freshness window is never exceeded.
    Respects global kill-switch `WOWCLIENT_NO_CHAT_TYPING=1` (HR-004 zero-chat mode).
    """
    if is_chat_typing_disabled():
        return dict(ok=False, reason='chat_typing_disabled', command_prefix=str(text)[:24])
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
        if not state.get('chat_open'):
            return dict(ok=False, reason='chat_closed_mid_typing', state=state)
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

    if state.get('chat_open'):
        return dict(ok=False, reason='chat_still_open', state=cancel_chat(state))
    return dict(ok=True, reason='sent', state=state)


def click_named_button(runtime, target_xy, button_name, *, button='left',
                       shift=False,
                       coord_space='uiparent', budget=5.0, max_steps=38,
                       tolerance=3.5, inspect=False, state_guard=None,
                       allow_ghost=False):
    """Aim via closed-loop relative cursor servo, verify `mouse_focus_hash`, and click once."""
    expected_hash = name_hash(button_name)
    cur_state = _read_advancing(runtime)
    if coord_space == 'uiparent':
        raw_xy = uiparent_to_raw_ui(*target_xy, cur_state)
    elif coord_space == 'raw':
        raw_xy = (float(target_xy[0]), float(target_xy[1]))
    else:
        raw_xy = screen_to_raw_ui(*target_xy)

    def _do_click():
        if shift:
            try:
                return runtime.click_mouse(button, shift=True, hold_s=0.05)
            except TypeError:
                return runtime.click_mouse(button, hold_s=0.05)
        return runtime.click_mouse(button, hold_s=0.05)

    res = aim_and_click(
        raw_xy,
        read=lambda: _read_advancing(runtime),
        move_rel=runtime.move_mouse_rel,
        click=_do_click,
        active=_active_ui(runtime),
        focus_check=lambda s: (s.get('mouse_focus_hash') == expected_hash and not s['combat']
                               and (allow_ghost or not s['dead']) and (state_guard is None or state_guard(s))),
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


def _interact_with_target_npc_zero_chat(runtime, npc_name, *, expected_hash,
                                        face_heading=None,
                                        scan_points=KURRAN_SCAN_POINTS,
                                        budget=10.0, lease_type=TimedKey):
    """Zero-chat NPC interaction: optional turn, hover scan, left-click verify hash, right-click."""
    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat') or state.get('game_menu'):
        return dict(
            ok=False,
            reason='unsafe_state',
            mode='zero_chat',
            npc_name=npc_name,
            expected_hash=expected_hash,
            target_guid=ZERO_GUID,
            attempts=[],
            state=state,
        )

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
    rejected_guids = set()

    def hovered_candidate(s):
        if not s or s.get('dead') or s.get('combat'):
            return False
        if s.get('cursor_name_hash') == expected_hash:
            return True
        m_guid = s.get('mouseover_guid', ZERO_GUID)
        return bool(
            s.get('mouseover_exists')
            and m_guid
            and m_guid != ZERO_GUID
            and m_guid not in rejected_guids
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
            focus_check=hovered_candidate,
            tolerance=14.0,
            max_steps=30,
            budget=min(2.6, rem),
            strip_nudge=_strip_nudge(runtime),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        hover_st = aim_res.state
        hovered = bool(aim_res.ok or hovered_candidate(hover_st))
        attempt = dict(
            point=[sx, sy],
            ok=aim_res.ok,
            reason=aim_res.reason,
            steps=aim_res.steps,
            mouseover_guid=hover_st.get('mouseover_guid') if hover_st else None,
        )
        attempts.append(attempt)
        if not hovered:
            continue

        m_guid = hover_st.get('mouseover_guid', ZERO_GUID) if hover_st else ZERO_GUID
        runtime.click_mouse('left', hold_s=0.05)
        runtime.sleep(0.20)
        sel_state = _read_advancing(runtime)
        sel_guid = sel_state.get('target_guid', ZERO_GUID)
        obs_hash = sel_state.get('target_name_hash')
        matched = bool(
            not sel_state.get('dead')
            and not sel_state.get('combat')
            and sel_state.get('target_exists')
            and sel_guid
            and sel_guid != ZERO_GUID
            and obs_hash == expected_hash
        )
        attempt['selected_guid'] = sel_guid
        attempt['observed_hash'] = obs_hash
        attempt['matched'] = matched
        if matched:
            runtime.click_mouse('right', hold_s=0.05)
            runtime.sleep(0.45)
            after = _read_advancing(runtime)
            return dict(
                ok=True,
                reason='interacted',
                mode='zero_chat',
                npc_name=npc_name,
                expected_hash=expected_hash,
                target_guid=sel_guid,
                point=[sx, sy],
                attempts=attempts,
                state=after,
            )
        if m_guid and m_guid != ZERO_GUID and sel_guid == m_guid:
            rejected_guids.add(m_guid)

    return dict(
        ok=False,
        reason='npc_hover_not_found',
        mode='zero_chat',
        npc_name=npc_name,
        expected_hash=expected_hash,
        target_guid=ZERO_GUID,
        attempts=attempts,
        state=runtime.latest,
    )


def interact_with_target_npc(runtime, npc_name, *, face_heading=None,
                             scan_points=KURRAN_SCAN_POINTS,
                             budget=10.0, lease_type=TimedKey):
    """Target `npc_name` and right-click to interact (uses zero-chat hover-verify when chat typing is disabled)."""
    runtime.phase('town_target_npc')
    expected_hash = name_hash(npc_name)
    if is_chat_typing_disabled():
        return _interact_with_target_npc_zero_chat(
            runtime,
            npc_name,
            expected_hash=expected_hash,
            face_heading=face_heading,
            scan_points=scan_points,
            budget=budget,
            lease_type=lease_type,
        )
    chat_res = send_chat_command(runtime, f'/targetexact {npc_name}', wait_after_s=0.30)
    if not chat_res['ok']:
        return dict(ok=False, reason='target_chat_' + chat_res['reason'], state=chat_res.get('state', runtime.latest))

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


_GOSSIP_FOCUS_HASHES = frozenset({
    name_hash('GossipFrame'),
    name_hash('GossipFrameCloseButton'),
    name_hash('GossipGreetingScrollFrame'),
    name_hash('GossipTitleButton1'),
    name_hash('GossipTitleButton2'),
    name_hash('GossipTitleButton3'),
    name_hash('GossipTitleButton4'),
})
_TRAINER_FOCUS_HASHES = frozenset({
    name_hash('ClassTrainerFrame'),
    name_hash('ClassTrainerFrameCloseButton'),
    name_hash('ClassTrainerTrainButton'),
    name_hash('ClassTrainerSkill1'),
    name_hash('ClassTrainerSkill2'),
    name_hash('ClassTrainerSkill3'),
})
_NPC_DIALOG_FOCUS_HASHES = _GOSSIP_FOCUS_HASHES | _TRAINER_FOCUS_HASHES


def _send_friendly_nameplates_toggle(runtime, *, lease_type=TimedKey, require_fresh=True):
    """Tap `Shift+V` to toggle WoW 3.3.5a friendly NPC nameplates."""
    def _send(down):
        try:
            runtime.send_key(CHORD_FRIENDLY_NAMEPLATES, down, require_fresh=require_fresh)
        except TypeError:
            runtime.send_key(CHORD_FRIENDLY_NAMEPLATES, down)

    with lease_type(_send, 0.06):
        runtime.sleep(0.06)


def _detect_open_npc_dialog(runtime, state, *, expected_hash=None, prev_ui_errors=None, verify_ui_probe=True):
    """Check whether a Gossip/ClassTrainer NPC dialog is open.

    Returns `(opened: bool, dialog_kind: str | None, latest_state: dict)`.
    Fast-paths on explicit flags (`trainer_open`, `gossip_open`, `taxi_gossip_shown`),
    known Gossip/ClassTrainer `mouse_focus_hash`, or non-mouseover `npc_name_hash` hits.
    On live v13+ telemetry where `npc_name_hash` shares offset 136 with `cursor_name_hash`,
    verifies dialog visibility via a read-only hover probe over `GossipFrameCloseButton` /
    `ClassTrainerFrameCloseButton` when `verify_ui_probe=True` and no new `ui_errors` fired.
    """
    if not state:
        return False, None, state
    if state.get('trainer_open'):
        return True, 'trainer', state
    if state.get('gossip_open') or state.get('taxi_gossip_shown'):
        return True, 'gossip', state
    focus = state.get('mouse_focus_hash')
    if focus in _TRAINER_FOCUS_HASHES:
        return True, 'trainer', state
    if focus in _GOSSIP_FOCUS_HASHES:
        return True, 'gossip', state

    npc_h = state.get('npc_name_hash')
    if npc_h and (expected_hash is None or npc_h == expected_hash):
        proto = int(state.get('protocol', 0) or 0)
        is_v13_mouseover_echo = (
            proto >= 13
            and 'cursor_name_hash' in state
            and state.get('cursor_name_hash') == npc_h
            and bool(state.get('mouseover_exists', False))
        )
        if not is_v13_mouseover_echo:
            return True, 'npc_hash', state

    if prev_ui_errors is not None and int(state.get('ui_errors', 0) or 0) > int(prev_ui_errors):
        return False, None, state

    if not verify_ui_probe or not runtime.running or state.get('dead') or state.get('combat'):
        return False, None, state

    for ui_pt in (UIPARENT_GOSSIP_CLOSE, UIPARENT_TRAINER_CLOSE):
        raw_pt = uiparent_to_raw_ui(*ui_pt, state)
        probe = aim_ui_point(
            raw_pt,
            read=lambda: _read_advancing(runtime),
            move_rel=runtime.move_mouse_rel,
            active=_active_ui(runtime),
            focus_check=lambda s: (
                s.get('mouse_focus_hash') in _NPC_DIALOG_FOCUS_HASHES
                or raw_cursor_near_point(raw_pt, 12.0)(s)
            ),
            tolerance=12.0,
            max_steps=18,
            budget=0.85,
            strip_nudge=_strip_nudge(runtime),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        ps = probe.state or state
        pf = ps.get('mouse_focus_hash')
        if pf in _TRAINER_FOCUS_HASHES:
            return True, 'trainer', ps
        if pf in _GOSSIP_FOCUS_HASHES:
            return True, 'gossip', ps
        state = ps
    return False, None, state


def interact_patrolling_friendly_npc(
    runtime,
    npc_name=None,
    *,
    wait_budget_s=55.0,
    poll_interval_s=0.35,
    click_y_offsets=DEFAULT_FRIENDLY_CLICK_Y_OFFSETS,
    toggle_friendly_nameplates=True,
    verify_dialog_via_ui_probe=True,
    allow_close_in=True,
    look_around_interval_s=8.0,
    scan_kwargs=None,
    lease_type=TimedKey,
):
    """Wait on-floor for a patrolling friendly NPC via Shift+V green nameplate bars and right-click below bar.

    Algorithm (HR-018):
      1. After confirming safe state on the target floor, send `Shift+V` to enable friendly NPC
         nameplates (with a `finally` guard that ALWAYS sends `Shift+V` again to restore them OFF
         so subsequent combat enemy nameplate scans are never polluted).
      2. Bounded wait loop (`wait_budget_s`, default 55s): capture full-screen frames and run
         `scan_friendly_nameplate_bars`. When `look_around_interval_s > 0` and no green bar is
         detected for that duration, perform a safe in-place right-turn (~75 deg, NO `W` press)
         so the camera sweeps 360 deg instead of staring at a wall while the NPC patrols behind.
      3. On detecting green bars, move cursor to offsets below the bar and right-click: if
         `npc_name` is set, prioritize clicking when `cursor_name_hash` matches
         `name_hash(npc_name)`, skip if hover explicitly names a different NPC (ignoring empty
         djb2 hash `5381`), and still try right-clicking below the bar when hover is empty.
      4. Confirm NPC dialog / trainer frame opening (`npc_name_hash`, `gossip_open`/`trainer_open`,
         or Gossip/ClassTrainer focus probe) and return immediately for downstream training clicks.
         Set `allow_close_in=False` on elevated towers/ledges (e.g. Theramore Mage Tower) so
         out-of-range clicks never blindly walk forward into a stairwell drop.
    """
    runtime.phase('town_wait_patrolling_npc')
    expected_hash = name_hash(npc_name) if npc_name else None
    state = _read_advancing(runtime)
    if not runtime.running or state.get('dead') or state.get('combat') or state.get('game_menu'):
        return dict(
            ok=False,
            reason='unsafe_state',
            npc_name=npc_name,
            polls=0,
            bars_seen=0,
            look_around_turns=0,
            attempts=[],
            friendly_nameplates_toggled=False,
            friendly_nameplates_restored=False,
            state=state,
        )

    already_open, already_kind, state = _detect_open_npc_dialog(
        runtime, state, expected_hash=expected_hash, verify_ui_probe=False,
    )
    if already_open:
        return dict(
            ok=True,
            reason='interacted',
            dialog_kind=already_kind,
            npc_name=npc_name,
            polls=0,
            bars_seen=0,
            look_around_turns=0,
            attempts=[],
            friendly_nameplates_toggled=False,
            friendly_nameplates_restored=False,
            state=state,
        )

    friendly_toggled = False
    friendly_restored = False
    started = runtime.clock()
    deadline = started + max(1.0, float(wait_budget_s))
    last_bar_or_turn_t = started
    polls = 0
    bars_seen = 0
    close_in_steps = 0
    look_around_turns = 0
    attempts = []
    res = None

    def _matched_hover(s):
        if s.get('dead') or s.get('combat'):
            return False
        if expected_hash is not None:
            if s.get('cursor_name_hash') == expected_hash:
                return True
            if (s.get('mouseover_exists') and s.get('target_exists')
                    and s.get('target_name_hash') == expected_hash
                    and s.get('mouseover_guid') == s.get('target_guid')):
                return True
            return False
        return bool(s.get('mouseover_exists') and not s.get('mouseover_dead'))

    try:
        if toggle_friendly_nameplates:
            _send_friendly_nameplates_toggle(runtime, lease_type=lease_type, require_fresh=True)
            friendly_toggled = True
            runtime.sleep(0.25)

        runtime.io.capture(runtime.telemetry.capture, 'patrol_npc_wait_start.png')
        extra_scan = dict(scan_kwargs or {})

        while runtime.running and runtime.clock() < deadline:
            state = _read_advancing(runtime)
            if state.get('dead') or state.get('combat') or state.get('game_menu'):
                res = dict(
                    ok=False,
                    reason='interrupted_by_safety',
                    npc_name=npc_name,
                    polls=polls,
                    bars_seen=bars_seen,
                    look_around_turns=look_around_turns,
                    attempts=attempts,
                    friendly_nameplates_toggled=friendly_toggled,
                    friendly_nameplates_restored=False,
                    state=state,
                )
                break

            img = runtime.telemetry.capture()
            polls += 1
            bars = scan_friendly_nameplate_bars(
                img,
                click_y_offsets=click_y_offsets,
                **extra_scan,
            ) if img is not None else []

            if not bars:
                now_t = runtime.clock()
                rem = deadline - now_t
                if rem <= 0:
                    break
                if (
                    look_around_interval_s
                    and float(look_around_interval_s) > 0.0
                    and (now_t - last_bar_or_turn_t) >= float(look_around_interval_s)
                    and rem > 0.7
                    and hasattr(runtime, 'send_key')
                ):
                    from .constants import VK_D
                    # Safe in-place ~75 deg sweep (NO W press) to scan 360 deg on elevated floors.
                    runtime.send_key(VK_D, True, require_fresh=False)
                    runtime.sleep(0.42)
                    runtime.send_key(VK_D, False, require_fresh=False)
                    runtime.sleep(0.18)
                    look_around_turns += 1
                    last_bar_or_turn_t = runtime.clock()
                    continue
                runtime.sleep(min(float(poll_interval_s), rem))
                continue

            last_bar_or_turn_t = runtime.clock()
            bars_seen += len(bars)
            interacted = False
            for bar in bars:
                if not runtime.running or runtime.clock() >= deadline:
                    break
                pts = bar.get('click_points') or tuple(
                    (int(bar['x']), int(bar['y']) + int(dy)) for dy in click_y_offsets
                )
                for cx, cy in pts:
                    rem = deadline - runtime.clock()
                    if not runtime.running or rem <= 0.15:
                        break
                    raw_pt = screen_to_raw_ui(cx, cy)
                    aim_res = aim_ui_point(
                        raw_pt,
                        read=lambda: _read_advancing(runtime),
                        move_rel=runtime.move_mouse_rel,
                        active=_active_ui(runtime),
                        focus_check=lambda s: _matched_hover(s) or raw_cursor_near_point(raw_pt, 6.0)(s),
                        tolerance=6.0,
                        max_steps=16,
                        budget=min(0.90, rem),
                        strip_nudge=_strip_nudge(runtime),
                        clock=runtime.clock,
                        sleep=runtime.sleep,
                    )
                    aim_st = aim_res.state or state
                    if aim_st.get('dead') or aim_st.get('combat') or aim_st.get('game_menu'):
                        res = dict(
                            ok=False,
                            reason='interrupted_by_safety',
                            npc_name=npc_name,
                            polls=polls,
                            bars_seen=bars_seen,
                            look_around_turns=look_around_turns,
                            attempts=attempts,
                            friendly_nameplates_toggled=friendly_toggled,
                            friendly_nameplates_restored=False,
                            state=aim_st,
                        )
                        interacted = True
                        break

                    hover_matched = _matched_hover(aim_st)
                    obs_hover_hash = aim_st.get('cursor_name_hash')
                    empty_hash = name_hash('')
                    wrong_npc = bool(
                        expected_hash is not None
                        and not hover_matched
                        and obs_hover_hash not in (None, 0, empty_hash, expected_hash)
                    )
                    if wrong_npc:
                        attempts.append(dict(
                            poll=polls,
                            bar=[bar['x'], bar['y'], bar['w'], bar['h']],
                            point=[cx, cy],
                            hover_matched=False,
                            skipped='wrong_npc_hover',
                            observed_cursor_hash=obs_hover_hash,
                        ))
                        continue

                    ui_errors_before = int(aim_st.get('ui_errors', 0) or 0)
                    runtime.click_mouse('right', hold_s=0.05)
                    runtime.sleep(0.35 if hover_matched else 0.22)
                    after = _read_advancing(runtime)
                    run_ui_probe = bool(
                        verify_dialog_via_ui_probe
                        and (hover_matched or after.get('target_exists') or after.get('mouseover_exists'))
                    )
                    opened, dialog_kind, after = _detect_open_npc_dialog(
                        runtime,
                        after,
                        expected_hash=expected_hash,
                        prev_ui_errors=ui_errors_before,
                        verify_ui_probe=run_ui_probe,
                    )
                    attempts.append(dict(
                        poll=polls,
                        bar=[bar['x'], bar['y'], bar['w'], bar['h']],
                        point=[cx, cy],
                        hover_matched=hover_matched,
                        observed_cursor_hash=obs_hover_hash,
                        clicked=True,
                        opened=opened,
                        dialog_kind=dialog_kind,
                    ))
                    if opened:
                        res = dict(
                            ok=True,
                            reason='interacted',
                            dialog_kind=dialog_kind,
                            npc_name=npc_name,
                            bar=dict(x=bar['x'], y=bar['y'], w=bar['w'], h=bar['h']),
                            point=[cx, cy],
                            hover_matched=hover_matched,
                            polls=polls,
                            bars_seen=bars_seen,
                            look_around_turns=look_around_turns,
                            attempts=attempts,
                            elapsed_s=round(runtime.clock() - started, 2),
                            friendly_nameplates_toggled=friendly_toggled,
                            friendly_nameplates_restored=False,
                            state=after,
                        )
                        interacted = True
                        break
                    # If right-clicking the matched NPC fired a UI error ("You need to be closer
                    # to interact with that target."), either step closer (when `allow_close_in=True`)
                    # or stay safely on the tower ring and wait for the NPC to patrol closer.
                    target_matched = bool(
                        expected_hash is not None
                        and after.get('target_exists')
                        and after.get('target_name_hash') == expected_hash
                    )
                    if (
                        (hover_matched or target_matched)
                        and int(after.get('ui_errors', 0) or 0) > ui_errors_before
                    ):
                        if allow_close_in and close_in_steps < 3 and hasattr(runtime, 'send_key'):
                            from .constants import VK_A, VK_D, VK_W
                            bar_cx = int(bar['x'])
                            if bar_cx < 860:
                                turn_s = min(0.45, max(0.12, (960 - bar_cx) / 1700.0))
                                runtime.send_key(VK_A, True, require_fresh=False)
                                runtime.sleep(turn_s)
                                runtime.send_key(VK_A, False, require_fresh=False)
                            elif bar_cx > 1060:
                                turn_s = min(0.45, max(0.12, (bar_cx - 960) / 1700.0))
                                runtime.send_key(VK_D, True, require_fresh=False)
                                runtime.sleep(turn_s)
                                runtime.send_key(VK_D, False, require_fresh=False)
                            runtime.send_key(VK_W, True, require_fresh=False)
                            runtime.sleep(0.55)
                            runtime.send_key(VK_W, False, require_fresh=False)
                            runtime.sleep(0.20)
                            close_in_steps += 1
                        break
                if interacted:
                    break
            if res is not None:
                break
            rem = deadline - runtime.clock()
            if rem <= 0:
                break
            runtime.sleep(min(float(poll_interval_s), rem))

        if res is None:
            res = dict(
                ok=False,
                reason='patrol_wait_timeout' if runtime.running else 'stopped',
                npc_name=npc_name,
                polls=polls,
                bars_seen=bars_seen,
                look_around_turns=look_around_turns,
                attempts=attempts,
                elapsed_s=round(runtime.clock() - started, 2),
                friendly_nameplates_toggled=friendly_toggled,
                friendly_nameplates_restored=False,
                state=runtime.latest or state,
            )
    finally:
        if friendly_toggled:
            try:
                _send_friendly_nameplates_toggle(runtime, lease_type=lease_type, require_fresh=False)
                runtime.sleep(0.15)
                friendly_restored = True
            except Exception:
                friendly_restored = False
            if res is not None:
                res['friendly_nameplates_restored'] = friendly_restored

    return res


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

    # Read-only merchant & repair cost check (skipped under zero-chat mode).
    if not is_chat_typing_disabled():
        q_cost = send_chat_command(
            runtime,
            '/run print("MCHK",MerchantFrame:IsShown(),UnitName("npc"),CanMerchantRepair(),GetRepairAllCost(),GetMoney())',
            wait_after_s=0.35,
        )
        rec['audit_queries'].append(dict(kind='merchant_check', ok=q_cost['ok']))
        runtime.io.capture(runtime.telemetry.capture, 'merchant_check.png')
    else:
        rec['audit_queries'].append(dict(kind='merchant_check', skipped='zero_chat'))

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

    # Read-only durability + Action Bar 1..8 rank + bag contents audit (skipped under zero-chat mode).
    if not is_chat_typing_disabled():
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
    else:
        rec['audit_queries'].append(dict(kind='post_repair_audit', skipped='zero_chat'))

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


def _expand_trainer_headers_once(runtime, *, clicks=1, try_skill1_fallback=False):
    """Expand collapsed trainer school headers via `ClassTrainerCollapseAllButton` (or `Skill1` fallback).

    When `clicks=2`, clicks `ClassTrainerCollapseAllButton` twice in succession
    (collapse all -> expand all) so partially collapsed school trees (e.g. `+ Fire`
    collapsed while `- Frost` is expanded) deterministically end fully expanded.
    """
    n_clicks = max(1, int(clicks))
    completed = 0
    last_res = None
    for _ in range(n_clicks):
        hit = None
        for c_xy in DEFAULT_TRAINER_COLLAPSE_ALL_CANDIDATES:
            cand = click_named_button(runtime, c_xy, 'ClassTrainerCollapseAllButton', budget=2.5)
            last_res = cand
            if cand['ok']:
                hit = cand
                break
        if hit is None:
            break
        completed += 1
        runtime.sleep(0.25)

    if completed > 0:
        return dict(
            ok=True,
            button_name='ClassTrainerCollapseAllButton',
            clicks=completed,
            res=last_res,
        )

    if try_skill1_fallback:
        for s1_xy in DEFAULT_TRAINER_SKILL_1_CANDIDATES:
            cand = click_named_button(runtime, s1_xy, 'ClassTrainerSkill1', budget=2.5)
            last_res = cand
            if cand['ok']:
                runtime.sleep(0.25)
                return dict(
                    ok=True,
                    button_name='ClassTrainerSkill1',
                    clicks=1,
                    res=cand,
                )

    return dict(ok=False, button_name=None, clicks=0, res=last_res)


def _train_available_spells_by_school(runtime, *, max_trains=10,
                                      train_interval_s=DEFAULT_TRAINER_CLICK_INTERVAL_S,
                                      expand_collapsed_headers=True):
    """Train all available spells after filtering, skipping header `ClassTrainerSkill1`.

    Algorithm:
      1. Select `ClassTrainerSkill2` once (skipping row 1 school header `ClassTrainerSkill1`).
      2. Repeatedly click `ClassTrainerTrainButton` every `1.2-1.5s` while `money`
         decreases (`spent > 0`), without re-clicking the left skill list.
      3. Only when `spent == 0` (current school exhausted) click `ClassTrainerSkill2`
         once to advance into the next school and resume clicking `Train`.
      4. Before concluding no trainable spells remain (either `ClassTrainerSkill2`
         not focusable or fresh `Skill2` + `Train` yielding `spent == 0`), expand
         collapsed school headers (e.g. `+ Frost` hiding `Frostbolt R1`) via
         `ClassTrainerCollapseAllButton` (with bounded `Skill1` fallback only when
         `Skill2` is hidden) and retry.
      5. Stop cleanly once no trainable spells remain after header expansion or
         when `max_trains` is reached.
    """
    interval_s = max(1.2, min(1.5, float(train_interval_s)))
    trained = []
    spells_trained = 0
    school_switches = 0
    max_school_switches = max(1, int(max_trains)) + 4
    need_select = True
    step = 0
    expand_attempts_since_train = 0
    max_expand_attempts_since_train = 2
    total_expands = 0
    max_total_expands = 4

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
                if (
                    expand_collapsed_headers
                    and expand_attempts_since_train < max_expand_attempts_since_train
                    and total_expands < max_total_expands
                ):
                    exp = _expand_trainer_headers_once(
                        runtime, clicks=1, try_skill1_fallback=True
                    )
                    expand_attempts_since_train += 1
                    if exp['ok']:
                        total_expands += 1
                        step += 1
                        cur_money = _read_advancing(runtime).get('money', 0)
                        trained.append(dict(
                            step=step,
                            action='expand_collapsed_headers',
                            trigger='skill2_not_focused',
                            expand_button=exp['button_name'],
                            expand_clicks=exp['clicks'],
                            money_before=cur_money,
                            money_after=cur_money,
                            spent=0,
                        ))
                        need_select = True
                        continue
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
            expand_attempts_since_train = 0
            runtime.io.capture(runtime.telemetry.capture, f'trainer_after_step_{spells_trained}.png')
            continue

        # spent <= 0: if we just selected Skill2, expand collapsed school headers
        # before concluding all schools are empty.
        if just_selected:
            if (
                expand_collapsed_headers
                and expand_attempts_since_train < max_expand_attempts_since_train
                and total_expands < max_total_expands
            ):
                # 1st attempt clicks `All` once (expands `+ All`); 2nd attempt clicks
                # `All` twice (collapse all -> expand all) to recover partially toggled headers.
                exp = _expand_trainer_headers_once(
                    runtime,
                    clicks=1 if expand_attempts_since_train == 0 else 2,
                    try_skill1_fallback=False,
                )
                expand_attempts_since_train += 1
                if exp['ok']:
                    total_expands += 1
                    step += 1
                    trained.append(dict(
                        step=step,
                        action='expand_collapsed_headers',
                        trigger='no_purchase_after_select',
                        expand_button=exp['button_name'],
                        expand_clicks=exp['clicks'],
                        money_before=after_money,
                        money_after=after_money,
                        spent=0,
                    ))
                    need_select = True
                    continue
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
IRONFORGE_TRAINER_GOSSIP = (
    tuple(((101, y), 'GossipTitleButton3') for y in (292, 286, 300, 278, 308))
    + tuple(((101, y), 'GossipTitleButton1') for y in (248, 240, 255, 232, 261))
    + tuple(((101, y), 'GossipTitleButton4') for y in (315, 308, 322))
)
# Theramore Mage Tower trainer Horace Alder (entry=27704, gossip_menu_id=9580):
# 0 quests; OptionID 0 = "I am interested in mage training." -> GossipTitleButton1.
# Explicitly pin GossipTitleButton1 so OptionID 2 ("Learn about Dual Talent Specialization"
# at Lv40+) on GossipTitleButton3 is never clicked by DEFAULT_TRAINER_GOSSIP_CANDIDATES.
HORACE_TRAINER = 'Horace Alder'
HORACE_TRAINER_GOSSIP = (
    ((101, 276), 'GossipTitleButton1'),
    ((101, 271), 'GossipTitleButton1'),
    ((101, 282), 'GossipTitleButton1'),
    (UIPARENT_GOSSIP_BTN_1, 'GossipTitleButton1'),
    ((UIPARENT_GOSSIP_BTN_1[0], UIPARENT_GOSSIP_BTN_1[1] - 4), 'GossipTitleButton1'),
    ((UIPARENT_GOSSIP_BTN_1[0], UIPARENT_GOSSIP_BTN_1[1] + 4), 'GossipTitleButton1'),
)
IRONFORGE_REPAIR_MERCHANT = ('Bingus', ((1025, 580), (1015, 548), (1033, 624)))

# Chillwind Camp (Western Plaguelands) stationary repair+vendor NPC verified against
# local `acore_world.creature` + `creature_template` (entry=12942, npcflag=4226:
# VENDOR|REPAIR|QUESTGIVER, gossip_menu_id=0 -> direct MerchantFrame on right-click).
# Scan points prioritize right-of-character & lower-torso band (y=540..630, safely above
# telemetry strip y>=650) so the player's own 3D model never blocks hovering Leonard Porter.
CHILLWIND_CAMP_SCAN_POINTS = (
    (1060, 580), (1080, 615), (1030, 600), (1110, 580),
    (1040, 540), (1140, 600), (900, 600), (860, 580),
    (960, 615), (960, 560), (960, 520), (1020, 520),
    (900, 520), (1080, 520), (840, 520), (960, 460),
)
CHILLWIND_CAMP_REPAIR_MERCHANT = ('Leonard Porter', CHILLWIND_CAMP_SCAN_POINTS)
CHILLWIND_CAMP_VENDOR_SPEC = {
    'key': 'chillwind_leonard',
    'npc_name': 'Leonard Porter',
    'entry': 12942,
    'subname': 'Leatherworking Supplies',
    'npcflag': 4226,
    'gossip_menu_id': 0,
    'stationary': True,
    'zone': 'western-plaguelands',
    'zone_hash': HASH_ZONE_WESTERN_PLAGUELANDS,
    'map_id': 0,
    'world_xyz': (949.885, -1435.65, 62.6731),
    'stand_world_xyz': (950.226, -1432.871, 62.6731),
    'npc_xy': (0.43077, 0.84306),
    'stand_xy': (0.43013, 0.84294),
    'face_heading': 4.5903,
    'scan_points': CHILLWIND_CAMP_SCAN_POINTS,
    'return_anchors_world': (
        (1035.442, -1585.680, 62.518),  # Sorrow Hill west road exit
        (1030.0, -1490.0, 64.0),        # Chillwind road midpoint
        (980.0, -1455.0, 62.5),         # Chillwind Camp north road approach (stays in WPL, avoids Alterac zone flip)
        (950.226, -1432.871, 62.6731),  # Stand 2.8 yd in front of Leonard Porter
    ),
}


def plan_wpl_to_chillwind_vendor_route(start_world, *, nav3d=None, max_slope_deg=44.0):
    """Build a verified low-slope 3D return path from Sorrow Hill / WPL to Leonard Porter.

    Connects `start_world` through the Chillwind Camp road anchors (<= 8.1 deg, 0 VMAP hits)
    ending 2.8 yd in front of Leonard Porter `(950.226, -1432.871, 62.6731)`.
    Returns a dict with `ok`, `waypoints_world`, `waypoints_norm`, `max_slope_deg`, and `vendor`.
    """
    if not start_world or len(start_world) < 2:
        raise ValueError('start_world must be a 2/3-tuple (wx, wy[, wz])')
    sx, sy = float(start_world[0]), float(start_world[1])
    sz = float(start_world[2]) if len(start_world) >= 3 else 62.5
    anchors = list(CHILLWIND_CAMP_VENDOR_SPEC['return_anchors_world'])
    stand = anchors[-1]
    if math.hypot(sx - stand[0], sy - stand[1]) <= 4.0:
        stand_norm = world_to_zone_norm(stand[0], stand[1], HASH_ZONE_WESTERN_PLAGUELANDS)
        return dict(
            ok=True,
            waypoints_world=[list(stand)],
            waypoints_norm=[stand_norm],
            max_slope_deg=0.0,
            vendor=dict(CHILLWIND_CAMP_VENDOR_SPEC),
        )
    nearest_i = min(range(len(anchors)), key=lambda i: math.hypot(sx - anchors[i][0], sy - anchors[i][1]))
    # Always step toward Chillwind; if closer to a later anchor, skip earlier ones.
    # If approaching from the southwest road (wx < 945, wy < -1460), route around the ridge via
    # (955, -1500) -> (980, -1455) so Detour never attempts the steep direct ridge climb.
    if sx < 945.0 and sy < -1460.0:
        targets = [(955.0, -1500.0, 67.7), anchors[-2], anchors[-1]]
    else:
        targets = anchors[nearest_i:]
    if nav3d is None:
        from .nav3d import DEFAULT_MMAPS_DIR, Detour3DNavigator
        from audit_wpl_vmap import WPL_VMAP_BOX, nearby_obstacles
        obs = list(nearby_obstacles(DEFAULT_MMAPS_DIR.with_name('vmaps'), WPL_VMAP_BOX))
        nav3d = Detour3DNavigator(exclusions=obs, bypass_cache_path=None)

    merged_world = [(sx, sy, sz)]
    cur = (sx, sy, sz)
    worst_slope = 0.0
    for target in targets:
        if math.hypot(cur[0] - target[0], cur[1] - target[1]) <= 2.5:
            continue
        leg = nav3d.plan_path_world(cur, target, map_id=0, max_slope_deg=max_slope_deg)
        if not (isinstance(leg, dict) and leg.get('ok') and leg.get('slope_ok') and len(leg.get('waypoints_world') or ()) >= 2):
            return dict(
                ok=False,
                reason=(leg.get('reason') if isinstance(leg, dict) else 'nav3d_failed') or 'unsafe_leg',
                failed_leg=[list(cur), list(target)],
                waypoints_world=[],
                waypoints_norm=[],
                max_slope_deg=float(leg.get('max_slope_deg', 999.0)) if isinstance(leg, dict) else 999.0,
                vendor=dict(CHILLWIND_CAMP_VENDOR_SPEC),
            )
        worst_slope = max(worst_slope, float(leg.get('max_slope_deg') or 0.0))
        for pt in leg['waypoints_world'][1:]:
            if math.hypot(merged_world[-1][0] - pt[0], merged_world[-1][1] - pt[1]) > 1.5:
                merged_world.append((float(pt[0]), float(pt[1]), float(pt[2])))
        cur = merged_world[-1]

    waypoints_world = [list(p) for p in merged_world[1:]] or [list(stand)]
    waypoints_norm = [
        world_to_zone_norm(p[0], p[1], HASH_ZONE_WESTERN_PLAGUELANDS)
        for p in waypoints_world
    ]
    return dict(
        ok=True,
        waypoints_world=waypoints_world,
        waypoints_norm=waypoints_norm,
        max_slope_deg=round(worst_slope, 2),
        vendor=dict(CHILLWIND_CAMP_VENDOR_SPEC),
    )


def train_at_mage_trainer(runtime, *, npc_name='Zaldimar Wefhellt',
                          face_heading=1.60,
                          scan_points=ZALDIMAR_SCAN_POINTS,
                          max_trains=10, close_after=True,
                          train_interval_s=DEFAULT_TRAINER_CLICK_INTERVAL_S,
                          gossip_candidates=None,
                          spell_name=None, spell_rank=None,
                          expand_collapsed_headers=True,
                          patrolling=False,
                          patrol_wait_budget_s=55.0,
                          patrol_poll_interval_s=0.35,
                          patrol_click_y_offsets=DEFAULT_FRIENDLY_CLICK_Y_OFFSETS,
                          patrol_toggle_friendly_nameplates=True,
                          patrol_verify_dialog_via_ui_probe=True,
                          patrol_allow_close_in=True,
                          patrol_look_around_interval_s=8.0,
                          lease_type=TimedKey):
    """Train all available spells by default; specify a client-localized name to train just one.

    When `patrolling=True` (e.g. Theramore Mage Tower trainer `Horace Alder`), uses
    `interact_patrolling_friendly_npc` (Shift+V friendly green nameplate wait + right-click
    below bar with guaranteed `finally` Shift+V restore) instead of static blind scanning.
    """
    if spell_name is not None:
        spell_name = _trainer_term(spell_name)
    if spell_rank is not None:
        if spell_name is None:
            raise ValueError('spell_rank requires spell_name')
        spell_rank = _trainer_term(spell_rank)
    if gossip_candidates is None:
        if npc_name.casefold() == IRONFORGE_TRAINER.casefold():
            gossip_candidates = IRONFORGE_TRAINER_GOSSIP
        elif npc_name.casefold() == HORACE_TRAINER.casefold():
            gossip_candidates = HORACE_TRAINER_GOSSIP
    rec = dict(result='init', npc_name=npc_name, interact=None, gossip=None, trained=[], queries=[], close=None)
    if patrolling:
        inter = rec['interact'] = interact_patrolling_friendly_npc(
            runtime,
            npc_name,
            wait_budget_s=patrol_wait_budget_s,
            poll_interval_s=patrol_poll_interval_s,
            click_y_offsets=patrol_click_y_offsets,
            toggle_friendly_nameplates=patrol_toggle_friendly_nameplates,
            verify_dialog_via_ui_probe=patrol_verify_dialog_via_ui_probe,
            allow_close_in=patrol_allow_close_in,
            look_around_interval_s=patrol_look_around_interval_s,
            lease_type=lease_type,
        )
    else:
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
    # If patrolling interaction already confirmed ClassTrainerFrame directly, skip gossip.
    if inter.get('dialog_kind') == 'trainer':
        rec['gossip_attempts'] = []
        rec['gossip'] = dict(ok=True, reason='trainer_frame_already_open')
    else:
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

    # Read-only print of all currently available spells at the trainer (skipped under zero-chat mode).
    if not is_chat_typing_disabled():
        q_avail = send_chat_command(
            runtime,
            '/run local t={};for i=1,GetNumTrainerServices() do local n,r,s=GetTrainerServiceInfo(i);if s=="available" then t[#t+1]=i..":"..n.."("..(r or "")..")" end end;print("AVAIL",#t,table.concat(t,"|"))',
            wait_after_s=0.35,
        )
        rec['queries'].append(dict(kind='avail_before', ok=q_avail['ok']))
        runtime.io.capture(runtime.telemetry.capture, 'trainer_avail_before.png')
    else:
        rec['queries'].append(dict(kind='avail_before', skipped='zero_chat'))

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

    # Train all available spells school-by-school without ever clicking header Skill1
    # (expanding collapsed school headers via `All` before concluding empty).
    runtime.phase('town_train_spells')
    trained, spells_trained, school_switches = _train_available_spells_by_school(
        runtime,
        max_trains=max_trains,
        train_interval_s=train_interval_s,
        expand_collapsed_headers=expand_collapsed_headers,
    )
    rec['trained'] = trained
    rec['spells_trained'] = spells_trained
    rec['school_switches'] = school_switches
    rec['headers_expanded'] = sum(
        1 for t in trained if t.get('action') == 'expand_collapsed_headers'
    )

    # Read-only verification of remaining available spells and Action Bar 1..8 (skipped under zero-chat mode).
    if not is_chat_typing_disabled():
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
    else:
        rec['queries'].append(dict(kind='post_train_audit', skipped='zero_chat'))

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
    ((101, 276), 'GossipTitleButton1'),
    ((101, 290), 'GossipTitleButton1'),
    ((101, 248), 'GossipTitleButton1'),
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
    world_xyz: tuple = ()
    zone_hash: int = 0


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

_TOWN_ROUTES_DIR = Path(__file__).with_name('routes')

# HR-038 versioned 3D route-library assets for Theramore Isle (map 1, Dustwallow Marsh, zone_hash=2294).
THERAMORE_TOWN_ROUTE_ASSETS = {
    'inn_janene': 'theramore_inn_janene_v1.json',
    'vendor_piter': 'theramore_vendor_piter_v1.json',
    'flight_master_baldruc': 'theramore_flight_master_baldruc_v1.json',
    'fm_to_tower': 'theramore_fm_to_tower_v1.json',
    'mailbox': 'theramore_mailbox_v1.json',
}

# HR-038 versioned 3D route-library assets for Goldshire (map 0, Elwynn Forest, zone_hash=48885).
GOLDSHIRE_TOWN_ROUTE_ASSETS = {
    'blacksmith_kurran': 'goldshire_blacksmith_kurran_v1.json',
    'inn_farley': 'goldshire_inn_farley_v1.json',
    'vendor_tharynn': 'goldshire_vendor_tharynn_v1.json',
    'mailbox': 'goldshire_mailbox_v1.json',
}

# HR-038 versioned 3D route-library assets for Menethil Harbor (map 0, Wetlands, zone_hash=27655).
MENETHIL_TOWN_ROUTE_ASSETS = {
    'inn_helbrek': 'menethil_inn_helbrek_v1.json',
    'flight_master_shellei': 'menethil_flight_master_shellei_v1.json',
    'fm_to_greenbelt': 'menethil_fm_to_greenbelt_v1.json',
}

# HR-038 versioned 3D route-library assets for Gadgetzan (map 1, Tanaris, zone_hash=40151).
GADGETZAN_TOWN_ROUTE_ASSETS = {
    'inn_fizzgrimble': 'gadgetzan_inn_fizzgrimble_v1.json',
    'vendor_krinkle': 'gadgetzan_vendor_krinkle_v1.json',
    'flight_master_bera': 'gadgetzan_flight_master_bera_v1.json',
    'mailbox': 'gadgetzan_mailbox_v1.json',
    'south_gate_corridor': 'gadgetzan_south_gate_corridor_v1.json',
}

# HR-038 versioned 3D route-library assets for Everlook (map 1, Winterspring, zone_hash=48305).
EVERLOOK_TOWN_ROUTE_ASSETS = {
    'vendor_daleohm': 'everlook_fm_to_daleohm_v1.json',
}

# HR-038 versioned 3D route-library assets for Chillwind Camp (map 0, Western Plaguelands, zone_hash=1821).
CHILLWIND_CAMP_TOWN_ROUTE_ASSETS = {
    'vendor_leonard': 'chillwind_fm_to_leonard_v1.json',
}

TOWN_ROUTE_ASSETS = {
    'theramore': THERAMORE_TOWN_ROUTE_ASSETS,
    'goldshire': GOLDSHIRE_TOWN_ROUTE_ASSETS,
    'menethil': MENETHIL_TOWN_ROUTE_ASSETS,
    'gadgetzan': GADGETZAN_TOWN_ROUTE_ASSETS,
    'everlook': EVERLOOK_TOWN_ROUTE_ASSETS,
    'chillwind_camp': CHILLWIND_CAMP_TOWN_ROUTE_ASSETS,
}


def load_town_library_route_world(
    route_filename,
    *,
    field='waypoints_world',
    routes_dir=None,
):
    """Load 3D world waypoints from a versioned route-library JSON in `wowclient/routes/` (HR-038)."""
    base = Path(routes_dir) if routes_dir is not None else _TOWN_ROUTES_DIR
    path = base / str(route_filename)
    doc = json.loads(path.read_text(encoding='utf-8'))
    pts = doc.get(field)
    if not isinstance(pts, list) or not pts:
        raise ValueError(f'{path.name} missing non-empty {field!r}')
    return tuple(
        tuple(float(v) for v in pt[:3])
        for pt in pts
        if isinstance(pt, (list, tuple)) and len(pt) >= 2
    )


def load_town_library_route_norm(
    route_filename,
    *,
    zone_hash=HASH_ZONE_DUSTWALLOW,
    field='waypoints_world',
    fallback=(),
    routes_dir=None,
    ndigits=5,
):
    """Load a versioned 3D route-library JSON and project it to `(x, y)` zone-normalized waypoints.

    Prioritizes the versioned route-library asset (`wowclient/routes/*.json`, HR-038)
    and falls back to `fallback` only if the asset is unavailable.
    """
    try:
        world_pts = load_town_library_route_world(
            route_filename,
            field=field,
            routes_dir=routes_dir,
        )
        return tuple(
            tuple(round(v, int(ndigits)) for v in world_to_zone_norm(pt[0], pt[1], zone_hash))
            for pt in world_pts
        )
    except Exception:
        return tuple(fallback)


# Theramore Isle 3D `.mmap`-verified town service approaches (Dustwallow Marsh, map 1, zone_hash=2294).
# Primary source of truth: versioned 3D route-library JSONs registered on `:8817` (HR-038).
# Inline fallbacks retained solely for resilience / backward-compatible exports.
_THERAMORE_FM_TO_INN_DOOR_FALLBACK = (
    (0.67476, 0.51301),
    (0.67375, 0.50400),
    (0.67306, 0.49790),
    (0.67240, 0.49204),
    (0.67168, 0.48571),
    (0.67028, 0.48150),
    (0.66762, 0.47352),
    (0.66488, 0.46743),
    (0.66356, 0.46447),
    (0.66215, 0.46133),
    (0.66061, 0.45790),
)
# 3D `.mmap` + `.vmap` verified (0 M2/planter/table/chair/keg collisions, <=20.8 deg bidirectional):
# clears Stormwindwindowplanterb.m2 (-3621.5..-3619.4), enters dead-center of the north doorway
# (x=-3617..-3614 -> -3616.0), routes west of Duskwoodbookshelf01 partition & Inntable/chairs,
# and stops at (-3615.65, -4465.30) right in front of Innkeeper Janene (5.54 yd, z=14.35).
_THERAMORE_INN_DOOR_TO_JANENE_FALLBACK = (
    (0.66061, 0.45790),
    (0.65895, 0.45505),
    (0.65895, 0.45048),
    (0.65990, 0.45166),
    (0.66132, 0.45242),
    (0.66193, 0.45371),
    (0.66223, 0.45364),
    (0.66290, 0.45360),
    (0.66460, 0.45300),
    (0.66520, 0.45210),
)
_THERAMORE_INN_JANENE_TO_PLAZA_FALLBACK = (
    (0.66460, 0.45300),
    (0.66290, 0.45360),
    (0.66223, 0.45364),
    (0.66193, 0.45371),
    (0.66132, 0.45242),
    (0.65990, 0.45166),
    (0.65895, 0.45048),
    (0.65895, 0.45505),
    (0.66061, 0.45790),
    (0.66215, 0.46133),
    (0.66488, 0.46743),
)
_THERAMORE_FM_TO_PITER_FALLBACK = (
    (0.67476, 0.51301),
    (0.67384, 0.50400),
    (0.67321, 0.49790),
    (0.67261, 0.49211),
    (0.67196, 0.48575),
    (0.67139, 0.48024),
    (0.67168, 0.47352),
    (0.67468, 0.47131),
    (0.67719, 0.47610),
    (0.67834, 0.47962),
    (0.67641, 0.48175),
    (0.67428, 0.47962),
    (0.67405, 0.47895),
)
_THERAMORE_FM_TO_TOWER_FALLBACK = (
    (0.67476, 0.51301),
    (0.67345, 0.50400),
    (0.67257, 0.49790),
    (0.67168, 0.49181),
    (0.67024, 0.48571),
    (0.66853, 0.47962),
    (0.66609, 0.47688),
    (0.66356, 0.47582),
    (0.65949, 0.47488),
    (0.65624, 0.47428),
    (0.65477, 0.47756),
    (0.65345, 0.47937),
)

THERAMORE_FM_TO_INN_DOOR = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['inn_janene'],
    field='outdoor_approach_world',
    fallback=_THERAMORE_FM_TO_INN_DOOR_FALLBACK,
)
THERAMORE_PLAZA_TO_INN_DOOR = THERAMORE_FM_TO_INN_DOOR
THERAMORE_INN_DOOR_TO_JANENE = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['inn_janene'],
    field='indoor_approach_world',
    fallback=_THERAMORE_INN_DOOR_TO_JANENE_FALLBACK,
)
THERAMORE_INN_JANENE_TO_PLAZA = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['inn_janene'],
    field='walk_out_world',
    fallback=_THERAMORE_INN_JANENE_TO_PLAZA_FALLBACK,
)
THERAMORE_FM_TO_PITER = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['vendor_piter'],
    field='waypoints_world',
    fallback=_THERAMORE_FM_TO_PITER_FALLBACK,
)
THERAMORE_PIER_TO_BALDRUC = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['flight_master_baldruc'],
    field='waypoints_world',
    fallback=(),
)
THERAMORE_FM_TO_TOWER = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['fm_to_tower'],
    field='waypoints_world',
    fallback=_THERAMORE_FM_TO_TOWER_FALLBACK,
)
THERAMORE_FM_TO_MAILBOX = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['mailbox'],
    field='waypoints_world',
    fallback=(),
)
THERAMORE_MAILBOX_TO_ROAD = load_town_library_route_norm(
    THERAMORE_TOWN_ROUTE_ASSETS['mailbox'],
    field='walk_out_world',
    fallback=(),
)
THERAMORE_JANENE_NPC_XY = (0.66587, 0.45223)
THERAMORE_PITER_NPC_XY = (0.67393, 0.47864)

# Verified Theramore Inn interior world bounding box (Dustwallow Marsh, map 1).
THERAMORE_INN_INTERIOR_X_RANGE = (-3645.0, -3605.0)
THERAMORE_INN_INTERIOR_Y_RANGE = (-4478.0, -4430.0)


def is_inside_theramore_inn(world_xy) -> bool:
    """Return True when a Dustwallow world `(x, y)` lies inside Theramore Inn."""
    if not world_xy or len(world_xy) < 2:
        return False
    wx, wy = float(world_xy[0]), float(world_xy[1])
    return (
        THERAMORE_INN_INTERIOR_X_RANGE[0] <= wx <= THERAMORE_INN_INTERIOR_X_RANGE[1]
        and THERAMORE_INN_INTERIOR_Y_RANGE[0] <= wy <= THERAMORE_INN_INTERIOR_Y_RANGE[1]
    )


def maybe_exit_theramore_inn(
    runtime,
    *,
    state=None,
    walk_fn=None,
    timeout=60.0,
    exit_heading_fn=None,
    in_bounds=None,
) -> dict:
    """If currently inside Theramore Inn, walk out to Theramore Plaza with `nav3d=None`.

    Shared reusable guard for Theramore vendor (`piter`), trainer (`horace`), and
    flight departure (`baldruc` / `fly_to_taxi_node(..., from_node='theramore')`).
    No-ops cleanly when already outdoors or outside Dustwallow Marsh.
    """
    cur_st = state if isinstance(state, dict) and state else _read_advancing(runtime)
    if not isinstance(cur_st, dict) or cur_st.get('zone_hash') != HASH_ZONE_DUSTWALLOW:
        return dict(ok=True, exited=False, reason='not_in_dustwallow', final=cur_st)
    if cur_st.get('pos_x') is None or cur_st.get('pos_y') is None:
        return dict(ok=True, exited=False, reason='missing_position', final=cur_st)
    cur_w = zone_norm_to_world(*xy(cur_st), HASH_ZONE_DUSTWALLOW)
    if not is_inside_theramore_inn(cur_w):
        return dict(ok=True, exited=False, reason='not_inside_theramore_inn', final=cur_st)

    inn_pts = []
    if cur_w[0] <= -3623.0 and cur_w[1] <= -4464.5:
        inn_pts.extend([
            world_to_zone_norm(-3628.27, -4464.27, HASH_ZONE_DUSTWALLOW),
            world_to_zone_norm(-3626.67, -4464.01, HASH_ZONE_DUSTWALLOW),
        ])
    inn_trim = cur_w[1] > -4445.0
    exit_route = tuple(inn_pts) + tuple(THERAMORE_INN_JANENE_TO_PLAZA)
    eff_walk_fn = walk_fn
    if eff_walk_fn is None:
        from .recovery import walk_route_guarded
        eff_walk_fn = walk_route_guarded
    eff_bounds = (
        in_bounds
        if in_bounds is not None
        else (lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW)
    )
    inn_rec = eff_walk_fn(
        runtime,
        exit_route,
        cast_armor=False,
        arrival_radius=yards_to_norm_radius(1.8, HASH_ZONE_DUSTWALLOW),
        max_step_s=0.45,
        detour_strafe=False,
        trim_start=inn_trim,
        timeout=float(timeout),
        exit_heading_fn=exit_heading_fn,
        in_bounds=eff_bounds,
        nav3d=None,
        xy_ratio=zone_xy_ratio(HASH_ZONE_DUSTWALLOW),
    )
    if inn_rec.get('result') != 'completed':
        return dict(
            ok=False,
            exited=False,
            reason='inn_exit_' + str(inn_rec.get('result')),
            walk=inn_rec,
            final=inn_rec.get('final') or cur_st,
        )
    return dict(
        ok=True,
        exited=True,
        reason='completed',
        walk=inn_rec,
        final=inn_rec.get('final') or cur_st,
    )


def maybe_exit_theramore_citadel(
    runtime,
    *,
    state=None,
    walk_fn=None,
    timeout=60.0,
    in_bounds=None,
):
    """Exit Theramore Foothold Citadel (Piter Verance's room, subzone_hash=53274) cleanly.

    Uses short indoor step sizes (`max_step_s=0.42`, `arrival_radius=1.6 yd`, `trim_start=False`)
    so the character threads the weaponsmith counter and stone archway without sprinting into
    racks or doorframes. Returns `{'ok': True, 'exited': False, ...}` when already outdoors.
    """
    st = dict(state) if isinstance(state, dict) else _read_advancing(runtime)
    if st.get('zone_hash') != HASH_ZONE_DUSTWALLOW or int(st.get('subzone_hash') or 0) != 53274:
        return dict(ok=True, exited=False, reason='outside_theramore_citadel', final=st)
    if st.get('pos_x') is None or st.get('pos_y') is None:
        return dict(ok=True, exited=False, reason='missing_position', final=st)

    cur_w = zone_norm_to_world(float(st['pos_x']), float(st['pos_y']), HASH_ZONE_DUSTWALLOW)
    if math.dist(cur_w, (-3709.658, -4513.762)) > 25.0:
        return dict(ok=True, exited=False, reason='outside_piter_wing', final=st)

    from .recovery import walk_route_guarded

    eff_walk = walk_fn or walk_route_guarded
    eff_bounds = in_bounds or (lambda s: s.get('zone_hash') == HASH_ZONE_DUSTWALLOW)
    # If wedged west/south of Piter's counter (e.g. near (-3713.6, -4521.8)), step back into
    # Piter's open floor (0.67428, 0.47962) first before threading the stone archway outward.
    citadel_exit = (
        (0.67428, 0.47962),
        (0.67641, 0.48175),
        (0.67834, 0.47962),
        (0.67719, 0.47610),
        (0.67468, 0.47131),
        (0.67168, 0.47352),
    )
    walk_rec = eff_walk(
        runtime,
        citadel_exit,
        cast_armor=False,
        arrival_radius=yards_to_norm_radius(1.6, HASH_ZONE_DUSTWALLOW),
        max_step_s=0.42,
        detour_strafe=True,
        trim_start=False,
        xy_ratio=zone_xy_ratio(HASH_ZONE_DUSTWALLOW),
        nav3d=None,
        timeout=min(60.0, float(timeout)),
        in_bounds=eff_bounds,
    )
    ok = isinstance(walk_rec, dict) and walk_rec.get('result') == 'completed'
    return dict(
        ok=ok,
        exited=ok,
        reason='completed' if ok else str((walk_rec or {}).get('result') or 'citadel_exit_failed'),
        walk=walk_rec,
        final=(walk_rec.get('final') if isinstance(walk_rec, dict) else None) or st,
    )


def plan_theramore_approach_to_baldruc(
    cur_xy,
    *,
    nav3d=None,
    arrival_yd=3.0,
) -> list:
    """Plan a 3D-safe outdoor approach from any Theramore spot (Tower/Plaza/Piter/Pier) to Baldruc.

    Prefers verified 3D route rails when starting within 15 yd of:
      - `reversed(THERAMORE_FM_TO_TOWER)` (Mage Tower base / bridge)
      - `reversed(THERAMORE_FM_TO_PITER)` (Piter Verance / Citadel courtyard)
      - `THERAMORE_PIER_TO_BALDRUC` (Theramore boat pier)
    Otherwise (e.g. Theramore Plaza after Inn exit), plans a clean 3D Detour path via
    `nav3d.plan_path_norm` directly to Baldruc's stand position without wall/bridge hangs.
    """
    zh = HASH_ZONE_DUSTWALLOW
    ratio = zone_xy_ratio(zh)
    cur_w = zone_norm_to_world(float(cur_xy[0]), float(cur_xy[1]), zh)
    spec = FLIGHT_MASTER_PROFILES['theramore']
    target_norm = spec.stand_xy or spec.npc_xy or world_to_zone_norm(spec.world_xyz[0], spec.world_xyz[1], zh)

    # Prefer real 3D Detour `.mmap` first so tight doorway/courtyard exits (e.g. Piter Verance's
    # shop wall at (-3713.6, -4521.8) -> doorway (-3718.1, -4518.4)) are threaded with 0.5yd
    # fidelity rather than clipped by coarse static rail segments.
    if nav3d is not None and zh in ZONE_WORLD_MAP_BOUNDS:
        plan = nav3d.plan_path_norm(
            cur_xy,
            target_norm,
            zh,
            max_slope_deg=44.0,
            epsilon_yd=0.5,
        )
        if isinstance(plan, dict) and plan.get('ok') and plan.get('waypoints_norm'):
            pts = list(plan['waypoints_norm'][1:])
            if pts:
                return pts
            return [target_norm]

    candidates = [
        tuple(reversed(THERAMORE_FM_TO_TOWER)),
        tuple(reversed(THERAMORE_FM_TO_PITER)),
        tuple(THERAMORE_PIER_TO_BALDRUC),
    ]
    best_rail = None
    best_dist_yd = float('inf')
    for rail in candidates:
        if len(rail) < 2:
            continue
        # Measure distance to non-terminal points (avoid snapping to the shared Baldruc endpoint
        # when we are actually far away in the Plaza or elsewhere).
        d_min = min(
            math.dist(cur_w, zone_norm_to_world(wx, wy, zh))
            for wx, wy in rail[:-1]
        )
        if d_min < best_dist_yd:
            best_dist_yd = d_min
            best_rail = rail

    if best_rail is not None and best_dist_yd <= 15.0:
        trimmed = trim_waypoints_from_position(
            best_rail,
            cur_xy,
            arrival_radius=yards_to_norm_radius(max(float(arrival_yd), 3.5), zh),
            xy_ratio=ratio,
        )
        if trimmed:
            return list(trimmed)

    fallback_rail = spec.approach_route or best_rail
    if fallback_rail:
        trimmed = trim_waypoints_from_position(
            fallback_rail,
            cur_xy,
            arrival_radius=yards_to_norm_radius(max(float(arrival_yd), 3.5), zh),
            xy_ratio=ratio,
        )
        if trimmed:
            return list(trimmed)
    return [target_norm]

# Goldshire (map 0, Elwynn Forest, zone_hash=48885) & Menethil Harbor (map 0, Wetlands, zone_hash=27655)
# HR-038 versioned 3D route-library loaders (JSON primary, `navigation.py` tuples fallback).
GOLDSHIRE_ROAD_TO_INN_DOOR = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['inn_farley'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='outdoor_approach_world',
    fallback=_GOLDSHIRE_ROAD_TO_INN_DOOR_FALLBACK,
)
GOLDSHIRE_INN_DOOR_TO_FARLEY = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['inn_farley'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='indoor_approach_world',
    fallback=_GOLDSHIRE_INN_DOOR_TO_FARLEY_FALLBACK,
)
GOLDSHIRE_INN_FARLEY_TO_ROAD = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['inn_farley'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='walk_out_world',
    fallback=_GOLDSHIRE_INN_FARLEY_TO_ROAD_FALLBACK,
)
GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['blacksmith_kurran'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='outdoor_approach_world',
    fallback=_GOLDSHIRE_ROAD_TO_BLACKSMITH_PORCH_FALLBACK,
)
GOLDSHIRE_BLACKSMITH_DOOR_IN = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['blacksmith_kurran'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='indoor_approach_world',
    fallback=_GOLDSHIRE_BLACKSMITH_DOOR_IN_FALLBACK,
)
GOLDSHIRE_BLACKSMITH_TO_ROAD = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['blacksmith_kurran'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='walk_out_world',
    fallback=_GOLDSHIRE_BLACKSMITH_TO_ROAD_FALLBACK,
)
GOLDSHIRE_ROAD_TO_THARYNN = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['vendor_tharynn'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='waypoints_world',
    fallback=_GOLDSHIRE_ROAD_TO_THARYNN_FALLBACK,
)
GOLDSHIRE_THARYNN_TO_ROAD = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['vendor_tharynn'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='walk_out_world',
    fallback=_GOLDSHIRE_THARYNN_TO_ROAD_FALLBACK,
)
GOLDSHIRE_ROAD_TO_MAILBOX = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['mailbox'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='waypoints_world',
    fallback=(),
)
GOLDSHIRE_MAILBOX_TO_ROAD = load_town_library_route_norm(
    GOLDSHIRE_TOWN_ROUTE_ASSETS['mailbox'],
    zone_hash=HASH_ZONE_ELWYNN_FOREST,
    field='walk_out_world',
    fallback=(),
)
MENETHIL_PLAZA_TO_INN_DOOR = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['inn_helbrek'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='outdoor_approach_world',
    fallback=_MENETHIL_PLAZA_TO_INN_DOOR_FALLBACK,
)
MENETHIL_INN_DOOR_TO_HELBREK = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['inn_helbrek'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='indoor_approach_world',
    fallback=_MENETHIL_INN_DOOR_TO_HELBREK_FALLBACK,
)
MENETHIL_INN_HELBREK_TO_PLAZA = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['inn_helbrek'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='walk_out_world',
    fallback=_MENETHIL_INN_HELBREK_TO_PLAZA_FALLBACK,
)
MENETHIL_PLAZA_TO_FLIGHT_MASTER = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['flight_master_shellei'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='waypoints_world',
    fallback=_MENETHIL_PLAZA_TO_FLIGHT_MASTER_FALLBACK,
)
MENETHIL_FLIGHT_MASTER_TO_PLAZA = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['flight_master_shellei'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='walk_out_world',
    fallback=_MENETHIL_FLIGHT_MASTER_TO_PLAZA_FALLBACK,
)
MENETHIL_FLIGHT_MASTER_TO_GREENBELT = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['fm_to_greenbelt'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='waypoints_world',
    fallback=_MENETHIL_FLIGHT_MASTER_TO_GREENBELT_FALLBACK,
)
MENETHIL_PLAZA_TO_WETLANDS_GREENBELT = load_town_library_route_norm(
    MENETHIL_TOWN_ROUTE_ASSETS['fm_to_greenbelt'],
    zone_hash=HASH_ZONE_WETLANDS,
    field='plaza_to_greenbelt_world',
    fallback=_MENETHIL_PLAZA_TO_WETLANDS_GREENBELT_FALLBACK,
)

# Gadgetzan (map 1, Tanaris, zone_hash=40151) HR-038 versioned 3D route-library loaders.
GADGETZAN_FM_TO_INN_DOOR = load_town_library_route_norm(
    GADGETZAN_TOWN_ROUTE_ASSETS['inn_fizzgrimble'],
    zone_hash=HASH_ZONE_TANARIS,
    field='outdoor_approach_world',
    fallback=(),
)
GADGETZAN_INN_DOOR_TO_FIZZGRIMBLE = load_town_library_route_norm(
    GADGETZAN_TOWN_ROUTE_ASSETS['inn_fizzgrimble'],
    zone_hash=HASH_ZONE_TANARIS,
    field='indoor_approach_world',
    fallback=(),
)
GADGETZAN_INN_FIZZGRIMBLE_TO_PLAZA = load_town_library_route_norm(
    GADGETZAN_TOWN_ROUTE_ASSETS['inn_fizzgrimble'],
    zone_hash=HASH_ZONE_TANARIS,
    field='walk_out_world',
    fallback=(),
)
GADGETZAN_FM_TO_KRINKLE = load_town_library_route_norm(
    GADGETZAN_TOWN_ROUTE_ASSETS['vendor_krinkle'],
    zone_hash=HASH_ZONE_TANARIS,
    field='waypoints_world',
    fallback=(),
)
GADGETZAN_FIZZGRIMBLE_NPC_XY = (0.52505, 0.27912)
GADGETZAN_KRINKLE_NPC_XY = (0.51465, 0.28814)

# Everlook (map 1, Winterspring, zone_hash=48305) HR-038 versioned 3D route-library loaders.
EVERLOOK_FM_TO_DALEOHM = load_town_library_route_norm(
    EVERLOOK_TOWN_ROUTE_ASSETS['vendor_daleohm'],
    zone_hash=HASH_ZONE_WINTERSPRING,
    field='waypoints_world',
    fallback=(),
)
EVERLOOK_DALEOHM_TO_FM = load_town_library_route_norm(
    EVERLOOK_TOWN_ROUTE_ASSETS['vendor_daleohm'],
    zone_hash=HASH_ZONE_WINTERSPRING,
    field='walk_out_world',
    fallback=(),
)
EVERLOOK_WIXXRAK_NPC_XY = (0.61724, 0.38027)

# Chillwind Camp (map 0, Western Plaguelands, zone_hash=1821) HR-038 versioned 3D route-library loaders.
CHILLWIND_FM_TO_LEONARD = load_town_library_route_norm(
    CHILLWIND_CAMP_TOWN_ROUTE_ASSETS['vendor_leonard'],
    zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
    field='waypoints_world',
    fallback=(),
)
CHILLWIND_LEONARD_TO_FM = load_town_library_route_norm(
    CHILLWIND_CAMP_TOWN_ROUTE_ASSETS['vendor_leonard'],
    zone_hash=HASH_ZONE_WESTERN_PLAGUELANDS,
    field='walk_out_world',
    fallback=(),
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
        zone_hash=HASH_ZONE_ELWYNN_FOREST,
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
        zone_hash=HASH_ZONE_WETLANDS,
    ),
    'theramore': InnkeeperSpec(
        key='theramore',
        npc_name='Innkeeper Janene',
        inn_name='Theramore Inn',
        zone='dustwallow',
        stand_xy=(0.66520, 0.45210),
        face_heading=None,
        scan_points=INNKEEPER_HELBREK_SCAN_POINTS,
        outdoor_approach=THERAMORE_FM_TO_INN_DOOR,
        indoor_approach=THERAMORE_INN_DOOR_TO_JANENE,
        walk_out=THERAMORE_INN_JANENE_TO_PLAZA,
        gossip_candidates=DEFAULT_INNKEEPER_GOSSIP_CANDIDATES,
        gossip_option_patterns=('make this inn your home', 'bind', 'hearthstone'),
        popup_candidates=DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES,
        escape_target_xy=(0.67476, 0.51301),
        zone_hash=HASH_ZONE_DUSTWALLOW,
    ),
    'gadgetzan': InnkeeperSpec(
        key='gadgetzan',
        npc_name='Innkeeper Fizzgrimble',
        inn_name='Gadgetzan Inn',
        zone='tanaris',
        stand_xy=GADGETZAN_FIZZGRIMBLE_NPC_XY,
        face_heading=None,
        scan_points=INNKEEPER_HELBREK_SCAN_POINTS,
        outdoor_approach=GADGETZAN_FM_TO_INN_DOOR,
        indoor_approach=GADGETZAN_INN_DOOR_TO_FIZZGRIMBLE,
        walk_out=GADGETZAN_INN_FIZZGRIMBLE_TO_PLAZA,
        gossip_candidates=DEFAULT_INNKEEPER_GOSSIP_CANDIDATES,
        gossip_option_patterns=('make this inn your home', 'bind', 'hearthstone'),
        popup_candidates=DEFAULT_STATIC_POPUP_ACCEPT_CANDIDATES,
        escape_target_xy=GADGETZAN_KRINKLE_NPC_XY,
        world_xyz=(-7158.96, -3841.61, 8.85),
        zone_hash=HASH_ZONE_TANARIS,
    ),
}


from .town_registry import (
    FlightMasterSpec,
    _FLIGHT_MASTER_ALIASES,
    build_default_flight_master_profiles,
    make_registry_helpers,
)

# Alliance Flight Master profiles verified directly against local `acore_world.creature`
# and `TaxiNodes.dbc` (WotLK 3.3.5a), including Winterspring Everlook (Maethrya).
FLIGHT_MASTER_PROFILES = build_default_flight_master_profiles(
    default_scan_points=DEFAULT_FLIGHT_MASTER_SCAN_POINTS,
    menethil_approach_route=MENETHIL_PLAZA_TO_FLIGHT_MASTER,
    menethil_walk_out=MENETHIL_FLIGHT_MASTER_TO_PLAZA,
    taxi_close_candidates=UIPARENT_TAXI_CLOSE_CANDIDATES,
    theramore_approach_route=THERAMORE_PIER_TO_BALDRUC,
)

(
    register_flight_master_profile,
    get_flight_master_profile,
    list_flight_master_profiles,
    resolve_flight_master_profile,
) = make_registry_helpers(FLIGHT_MASTER_PROFILES, _FLIGHT_MASTER_ALIASES)


def detect_nearest_flight_master(state, *, max_distance_yd=None):
    """Return `(spec, distance_yd)` for the closest registered Flight Master in `state`'s zone."""
    if not state:
        return None, None
    zh = state.get('zone_hash')
    px, py = state.get('pos_x'), state.get('pos_y')
    candidates = [spec for spec in FLIGHT_MASTER_PROFILES.values() if zh and spec.zone_hash == zh]
    if not candidates:
        return None, None
    if len(candidates) == 1 and (px is None or py is None):
        return candidates[0], None
    best_spec = None
    best_dist = None
    for spec in candidates:
        dist = None
        if zh in ZONE_WORLD_MAP_BOUNDS and spec.world_xyz and px is not None and py is not None:
            wx, wy = zone_norm_to_world(px, py, zh)
            dist = math.hypot(wx - float(spec.world_xyz[0]), wy - float(spec.world_xyz[1]))
        elif spec.npc_xy and px is not None and py is not None:
            ratio = zone_xy_ratio(zh)
            dist = math.hypot((px - spec.npc_xy[0]) / max(ratio, 1e-6), py - spec.npc_xy[1]) * 1000.0
        if dist is None:
            if best_spec is None:
                best_spec = spec
            continue
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_spec = spec
    if best_spec is None:
        return None, None
    if max_distance_yd is not None and best_dist is not None and best_dist > float(max_distance_yd):
        return None, round(best_dist, 2)
    return best_spec, (round(best_dist, 2) if best_dist is not None else None)


def _flight_master_world_dist_yd(state, spec):
    zh = state.get('zone_hash')
    px, py = state.get('pos_x'), state.get('pos_y')
    if zh and zh in ZONE_WORLD_MAP_BOUNDS and spec.world_xyz and px is not None and py is not None:
        if spec.zone_hash is None or zh == spec.zone_hash:
            wx, wy = zone_norm_to_world(px, py, zh)
            return math.hypot(wx - float(spec.world_xyz[0]), wy - float(spec.world_xyz[1]))
    return None


def _flight_master_dynamic_heading(state, spec):
    if spec is None:
        return None
    if spec.face_heading is not None:
        return spec.face_heading
    zh = state.get('zone_hash')
    px, py = state.get('pos_x'), state.get('pos_y')
    if px is None or py is None:
        return None
    npc_norm = spec.npc_xy
    if not npc_norm and zh in ZONE_WORLD_MAP_BOUNDS and spec.world_xyz and (spec.zone_hash is None or zh == spec.zone_hash):
        npc_norm = world_to_zone_norm(spec.world_xyz[0], spec.world_xyz[1], zh)
    if not npc_norm:
        return None
    return heading_to((px, py), npc_norm, zone_xy_ratio(zh))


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
                         close_after=True, audit_taxi=False,
                         close_budget=2.5,
                         lease_type=TimedKey):
    """Interact with a Flight Master to unlock the flight path node and cleanly close `TaxiFrame`.

    In WotLK 3.3.5a, right-clicking a Flight Master opens `TaxiFrame` and immediately unlocks
    their `TaxiNodes.dbc` node server-side (`characters.taximask`). Never presses `Esc`.
    Defaults to zero chat typing (`audit_taxi=False`); verifies `TaxiFrame` natively via
    Protocol v21 `taxi_frame_shown` when available, or via verified `TaxiCloseButton` click.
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
        taxi_node_count=0,
        taxi_verified_via=None,
        queries=[],
        close=None,
        close_attempts=[],
    )

    # Bearing from the live position to the NPC when the profile has no fixed heading, then a
    # +-0.4/0.8/1.2 rad sweep: a stale registry NPC point must not leave the hover scan staring
    # at empty ground (Rebel Camp 2026-12-29: fixed 4.65 pointed ~60 deg away from Nizzle).
    base_heading = eff_heading
    if base_heading is None and profile is not None:
        st_cur = getattr(runtime, 'latest', None) or _read_advancing(runtime)
        base_heading = _flight_master_dynamic_heading(st_cur, profile)
    sweep = [base_heading] if base_heading is None else [
        (base_heading + d) % (2 * math.pi) for d in (0.0, 0.4, -0.4, 0.8, -0.8, 1.2, -1.2)
    ]
    inter = None
    for hd in sweep:
        inter = rec['interact'] = interact_with_target_npc(
            runtime,
            eff_npc,
            face_heading=hd,
            scan_points=eff_scan,
            lease_type=lease_type,
        )
        if inter['ok'] or inter.get('reason') != 'npc_hover_not_found':
            break
    if not inter['ok']:
        rec['result'] = 'interact_' + inter['reason']
        rec['final'] = inter.get('state', runtime.latest)
        return rec

    runtime.sleep(0.55)
    runtime.io.capture(runtime.telemetry.capture, 'flight_master_taxi.png')

    # Zero-chat native v21 telemetry check for TaxiFrame / GossipFrame taxi button.
    st_open = _read_advancing(runtime)
    native_gossip_btn = None
    if st_open.get('taxi_frame_shown'):
        rec['taxi_frame_verified'] = True
        rec['taxi_node_count'] = int(st_open.get('taxi_node_count') or 0)
        rec['taxi_verified_via'] = 'native_v21'
    elif (st_open.get('taxi_gossip_shown')
          and int(st_open.get('gossip_taxi_index') or 0) > 0
          and int(st_open.get('gossip_taxi_x') or 0) > 0
          and int(st_open.get('gossip_taxi_y') or 0) > 0):
        native_gossip_btn = (
            int(st_open['gossip_taxi_index']),
            (int(st_open['gossip_taxi_x']), int(st_open['gossip_taxi_y'])),
        )

    if audit_taxi:
        st_audit = st_open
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
                if not rec['taxi_verified_via']:
                    rec['taxi_verified_via'] = 'close_button'
                break
        if rec['close'] is None and (not rec['taxi_frame_verified'] or native_gossip_btn is not None):
            # If the NPC opened GossipFrame instead of TaxiFrame directly (e.g. quest gossip),
            # prefer native v21 gossip button coordinates, else fall back to GossipTitleButton1.
            if native_gossip_btn is not None:
                g_idx, g_raw = native_gossip_btn
                g_res = click_named_button(
                    runtime, g_raw, f'GossipTitleButton{g_idx}', coord_space='raw', budget=2.5,
                )
            else:
                g_res = click_named_button(runtime, UIPARENT_GOSSIP_BTN_1, 'GossipTitleButton1', budget=2.5)
            rec['gossip_fallback'] = g_res
            if g_res['ok']:
                runtime.sleep(0.45)
                runtime.io.capture(runtime.telemetry.capture, 'flight_master_taxi_after_gossip.png')
                st_after_gossip = _read_advancing(runtime)
                if st_after_gossip.get('taxi_frame_shown'):
                    rec['taxi_frame_verified'] = True
                    rec['taxi_node_count'] = int(st_after_gossip.get('taxi_node_count') or 0)
                    rec['taxi_verified_via'] = 'native_v21_after_gossip'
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
                        if not rec['taxi_verified_via']:
                            rec['taxi_verified_via'] = 'close_button_after_gossip'
                        break
        runtime.sleep(0.25)

    rec['final'] = _read_advancing(runtime)
    rec['result'] = 'unlocked' if rec['taxi_frame_verified'] else 'unlocked_unverified_close'
    return rec


def discover_flight_path(
    runtime,
    profile,
    *,
    walk_to_npc=True,
    nav3d=None,
    approach_route=None,
    interact_distance_yd=5.5,
    arrival_yd=3.0,
    walk_timeout=60.0,
    close_after=True,
    audit_taxi=False,
    scan_points=None,
    close_candidates=None,
    lease_type=TimedKey,
):
    """Walk to a Flight Master (if not already within interact range) and open TaxiFrame to unlock the node.

    Adheres strictly to HR-005 & HR-017:
      - Zero blind `time.sleep`; aborts immediately if `combat` or `dead` appears.
      - Never sends `Esc` or any forbidden chord (closes `TaxiFrame` via verified `TaxiCloseButton`).
      - Reusable across all registered `FLIGHT_MASTER_PROFILES` by key, alias, `taxi_node_id`, or `FlightMasterSpec`.
    """
    spec = resolve_flight_master_profile(profile)
    st = _read_advancing(runtime)
    rec = dict(
        ok=False,
        result='init',
        profile_key=spec.key,
        taxi_node_id=spec.taxi_node_id,
        npc_name=spec.npc_name,
        node_name=spec.node_name,
        walked=False,
        walk_legs=[],
        unlock=None,
        final=st,
    )
    if st.get('dead') or st.get('combat'):
        rec['result'] = 'dead_or_combat'
        return rec

    dist_yd = _flight_master_world_dist_yd(st, spec)
    rec['start_distance_yd'] = round(dist_yd, 2) if dist_yd is not None else None

    if walk_to_npc:
        need_walk = False
        if dist_yd is not None:
            need_walk = dist_yd > float(interact_distance_yd)
        elif spec.npc_xy and st.get('pos_x') is not None and st.get('pos_y') is not None:
            zh = st.get('zone_hash')
            ratio = zone_xy_ratio(zh)
            norm_d = math.hypot((st['pos_x'] - spec.npc_xy[0]) / max(ratio, 1e-6), st['pos_y'] - spec.npc_xy[1])
            need_walk = norm_d > yards_to_norm_radius(interact_distance_yd, zh)

        if need_walk:
            zh = st.get('zone_hash')
            if spec.key == 'theramore' and zh == HASH_ZONE_DUSTWALLOW:
                inn_exit = maybe_exit_theramore_inn(
                    runtime,
                    state=st,
                    timeout=min(90.0, float(walk_timeout)),
                )
                if not inn_exit.get('ok'):
                    rec['inn_exit'] = inn_exit
                    rec['result'] = 'walk_failed_' + str(inn_exit.get('reason') or 'inn_exit_failed')
                    rec['final'] = inn_exit.get('final') or st
                    return rec
                if inn_exit.get('exited'):
                    rec['inn_exit'] = inn_exit
                    rec['walked'] = True
                    st = inn_exit.get('final') or _read_advancing(runtime)
                cit_exit = maybe_exit_theramore_citadel(
                    runtime,
                    state=st,
                    timeout=min(60.0, float(walk_timeout)),
                )
                if not cit_exit.get('ok'):
                    rec['citadel_exit'] = cit_exit
                    rec['result'] = 'walk_failed_' + str(cit_exit.get('reason') or 'citadel_exit_failed')
                    rec['final'] = cit_exit.get('final') or st
                    return rec
                if cit_exit.get('exited'):
                    rec['citadel_exit'] = cit_exit
                    rec['walked'] = True
                    st = cit_exit.get('final') or _read_advancing(runtime)

            eff_walk_nav3d = build_town_nav3d(zone_hash=zh, zone=spec.zone, nav3d=nav3d)
            if (
                spec.key == 'theramore'
                and zh == HASH_ZONE_DUSTWALLOW
                and approach_route is None
                and st.get('pos_x') is not None
                and st.get('pos_y') is not None
            ):
                wps = plan_theramore_approach_to_baldruc(
                    xy(st),
                    nav3d=eff_walk_nav3d,
                    arrival_yd=arrival_yd,
                )
            else:
                wps = list(approach_route or spec.approach_route or ())
                if len(wps) > 1 and st.get('pos_x') is not None and st.get('pos_y') is not None:
                    trimmed = trim_waypoints_from_position(
                        wps,
                        xy(st),
                        arrival_radius=yards_to_norm_radius(max(arrival_yd, 3.5), zh),
                        xy_ratio=zone_xy_ratio(zh),
                    )
                    if trimmed:
                        wps = list(trimmed)
                if not wps:
                    target_norm = spec.stand_xy or spec.npc_xy
                    if not target_norm and zh in ZONE_WORLD_MAP_BOUNDS and spec.world_xyz:
                        target_norm = world_to_zone_norm(spec.world_xyz[0], spec.world_xyz[1], zh)
                    if target_norm:
                        if eff_walk_nav3d is not None and zh in ZONE_WORLD_MAP_BOUNDS:
                            plan = eff_walk_nav3d.plan_path_norm(
                                xy(st),
                                target_norm,
                                zh,
                                max_slope_deg=44.0,
                                epsilon_yd=1.5,
                            )
                            if plan.get('ok') and plan.get('waypoints_norm'):
                                wps = list(plan['waypoints_norm'][1:]) or [target_norm]
                            else:
                                wps = [target_norm]
                        else:
                            wps = [target_norm]

            if wps:
                rec['walked'] = True
                runtime.phase('town_walk_to_flight_master')
                for idx, wp in enumerate(wps):
                    st = _read_advancing(runtime)
                    if st.get('dead') or st.get('combat'):
                        rec['result'] = 'walk_interrupted_combat_or_dead'
                        rec['final'] = st
                        return rec
                    is_last = (idx == len(wps) - 1)
                    hop_yd = 999.0
                    if not is_last and zh in ZONE_WORLD_MAP_BOUNDS and st.get('pos_x') is not None and st.get('pos_y') is not None:
                        hop_yd = math.dist(
                            zone_norm_to_world(float(st['pos_x']), float(st['pos_y']), zh),
                            zone_norm_to_world(float(wp[0]), float(wp[1]), zh),
                        )
                    inter_yd = min(float(arrival_yd), 2.0) if hop_yd < 8.0 else max(float(arrival_yd), 3.5)
                    arr_r = yards_to_norm_radius(arrival_yd if is_last else inter_yd, zh)
                    wres = walk_to_waypoint(
                        wp,
                        st,
                        read=runtime.read,
                        send=runtime.send_key,
                        allowed=lambda s: runtime.running and not s.get('dead') and not s.get('combat'),
                        arrival_radius=arr_r,
                        max_step_s=(0.55 if hop_yd < 12.0 else 2.0),
                        xy_ratio=zone_xy_ratio(zh),
                        timeout=walk_timeout,
                        detour_strafe=True,
                        nav3d=eff_walk_nav3d,
                        zone_hash=zh,
                    )
                    rec['walk_legs'].append(dict(idx=idx, reached=wres.reached, reason=wres.reason))
                    if not wres.reached:
                        rec['result'] = 'walk_failed_' + str(wres.reason)
                        rec['final'] = wres.state
                        return rec

    st = _read_advancing(runtime)
    if st.get('dead') or st.get('combat'):
        rec['result'] = 'dead_or_combat'
        rec['final'] = st
        return rec

    eff_heading = _flight_master_dynamic_heading(st, spec)
    unlock_res = unlock_flight_master(
        runtime,
        spec=spec,
        face_heading=eff_heading,
        scan_points=scan_points,
        close_candidates=close_candidates,
        close_after=close_after,
        audit_taxi=audit_taxi,
        lease_type=lease_type,
    )
    rec['unlock'] = unlock_res
    rec['final'] = unlock_res.get('final', st)
    rec['result'] = unlock_res.get('result', 'unlock_failed')
    rec['ok'] = rec['result'] == 'unlocked'
    return rec


def _has_native_taxi_telemetry(state):
    """True when the frame carries Protocol v21 read-only TaxiFrame/Gossip telemetry."""
    if not state:
        return False
    return bool(
        state.get('taxi_telemetry')
        or (state.get('protocol') or 0) >= 21
        or state.get('taxi_frame_shown')
        or state.get('taxi_gossip_shown')
    )


def _normalize_map_ui_candidates(points):
    """Normalize a single `(x, y)` pair or sequence of `(x, y)` candidates to a tuple of pairs."""
    if not points:
        return ()
    if (isinstance(points, (tuple, list)) and len(points) == 2
            and isinstance(points[0], (int, float))
            and isinstance(points[1], (int, float))):
        return ((float(points[0]), float(points[1])),)
    out = []
    for pt in points:
        if isinstance(pt, (tuple, list)) and len(pt) == 2:
            out.append((float(pt[0]), float(pt[1])))
    return tuple(out)


def _probe_taxi_control_native(runtime, dest_hash, *, origin_hash=None,
                               state_guard=None, timeout=2.5):
    """Locate target `TaxiButtonN` or `GossipTitleButtonN` purely from Protocol v21 pixels.

    Zero chat commands, zero protected calls. Polls advancing frames while the Lua probe's
    carousel cycles through `REACHABLE`/`CURRENT` taxi nodes (<0.5s full sweep).
    Returns `(kind, index, (raw_x, raw_y), meta)` where `kind`: 1=TaxiButton, 2=GossipButton, 0=none.
    """
    deadline = runtime.clock() + float(timeout)
    seen_slots = {}
    saw_taxi_frame = False
    origin_verified = False
    node_count = 0
    frames_seen = 0
    while runtime.running:
        st = _read_advancing(runtime)
        frames_seen += 1
        if state_guard is not None and not state_guard(st):
            return 0, 0, None, dict(
                method='native_v21',
                reason='state_guard_failed',
                frames=frames_seen,
                seen_slots=len(seen_slots),
            )
        if st.get('taxi_gossip_shown'):
            g_idx = int(st.get('gossip_taxi_index') or 0)
            gx = int(st.get('gossip_taxi_x') or 0)
            gy = int(st.get('gossip_taxi_y') or 0)
            if g_idx > 0 and gx > 0 and gy > 0:
                return 2, g_idx, (gx, gy), dict(
                    method='native_v21',
                    reason='gossip_taxi_found',
                    frames=frames_seen,
                )
        if st.get('taxi_frame_shown'):
            saw_taxi_frame = True
            node_count = max(node_count, int(st.get('taxi_node_count') or 0))
            slot_idx = int(st.get('taxi_slot_index') or 0)
            slot_kind = int(st.get('taxi_slot_kind') or 0)
            slot_hash = int(st.get('taxi_slot_name_hash') or 0)
            sx = int(st.get('taxi_slot_x') or 0)
            sy = int(st.get('taxi_slot_y') or 0)
            if slot_idx > 0:
                seen_slots[slot_idx] = (slot_kind, slot_hash, sx, sy)
                if origin_hash is not None and slot_kind == 2 and slot_hash == origin_hash:
                    origin_verified = True
                # Accept REACHABLE (kind==1) or unspecified minimal mock (kind==0);
                # explicitly reject CURRENT (kind==2) and DISTANT (kind==3).
                if slot_hash == dest_hash and sx > 0 and sy > 0 and slot_kind not in (2, 3):
                    return 1, slot_idx, (sx, sy), dict(
                        method='native_v21',
                        reason='destination_matched',
                        node_count=node_count,
                        seen_slots=len(seen_slots),
                        origin_verified=origin_verified,
                        frames=frames_seen,
                    )
        if runtime.clock() >= deadline:
            break
        runtime.sleep(0.035)
    return 0, 0, None, dict(
        method='native_v21',
        reason='destination_not_in_carousel' if saw_taxi_frame else 'taxi_frame_not_shown',
        node_count=node_count,
        seen_slots=len(seen_slots),
        origin_verified=origin_verified,
        frames=frames_seen,
    )


_TAXI_BUTTON_HASH_TO_INDEX = {
    name_hash(f'TaxiButton{idx}'): idx for idx in range(1, 65)
}


def _click_taxi_button_v20_fallback(runtime, candidates, *, coord_space='uiparent',
                                    state_guard=None, budget=4.0,
                                    expected_button_index=None):
    """Zero-chat v20 fallback: aim fixed `map_ui_xy` and click only when `mouse_focus_hash`
    matches `djb2_16(f'TaxiButton{idx}')`.
    """
    if expected_button_index is not None:
        idx = int(expected_button_index)
        allowed_hashes = {name_hash(f'TaxiButton{idx}'): idx}
    else:
        allowed_hashes = _TAXI_BUTTON_HASH_TO_INDEX

    cur_state = _read_advancing(runtime)
    attempts = []
    for pt in candidates:
        if coord_space == 'uiparent':
            raw_xy = uiparent_to_raw_ui(*pt, cur_state)
        elif coord_space == 'raw':
            raw_xy = (float(pt[0]), float(pt[1]))
        else:
            raw_xy = screen_to_raw_ui(*pt)
        res = aim_and_click(
            raw_xy,
            read=lambda: _read_advancing(runtime),
            move_rel=runtime.move_mouse_rel,
            click=lambda: runtime.click_mouse('left', hold_s=0.05),
            active=_active_ui(runtime),
            focus_check=lambda s: (
                s.get('mouse_focus_hash') in allowed_hashes
                and not s.get('combat')
                and not s.get('dead')
                and (state_guard is None or state_guard(s))
            ),
            tolerance=3.5,
            max_steps=38,
            budget=budget,
            strip_nudge=_strip_nudge(runtime),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        obs_hash = res.state.get('mouse_focus_hash') if res.state else None
        matched_idx = allowed_hashes.get(obs_hash)
        attempts.append(dict(
            point=list(pt),
            target_raw=list(raw_xy),
            ok=res.ok,
            reason=res.reason,
            observed_hash=obs_hash,
            button_index=matched_idx,
            steps=res.steps,
        ))
        if res.ok and matched_idx is not None:
            return dict(
                ok=True,
                reason=res.reason,
                button_name=f'TaxiButton{matched_idx}',
                button_index=matched_idx,
                expected_hash=obs_hash,
                observed_hash=obs_hash,
                target_raw=list(raw_xy),
                steps=res.steps,
                clicked=res.clicked,
                state=res.state,
                method='v20_map_ui_xy',
                attempts=attempts,
            )
    return dict(
        ok=False,
        reason='taxi_button_focus_not_matched',
        method='v20_map_ui_xy',
        attempts=attempts,
    )


def fly_to_taxi_node(
    runtime,
    dest_name_or_node_id=None,
    *,
    from_node=None,
    dest_name=None,
    wait_for_arrival=None,
    takeoff_timeout=8.0,
    arrival_timeout=360.0,
    already_open=False,
    walk_to_origin=False,
    nav3d=None,
    strict_dest_zone=False,
    allow_chat_probe=False,
    map_ui_xy=None,
    map_ui_coord_space='uiparent',
    taxi_probe_timeout=2.5,
):
    """Board from beside a Flight Master, select target taxi route, and safely wait for arrival.

    Supports both:
      - `fly_to_taxi_node(rt, 'gadgetzan')` / `fly_to_taxi_node(rt, 39)` / `fly_to_taxi_node(rt, 'Gadgetzan, Tanaris', from_node='theramore')`
      - Legacy `fly_to_taxi_node(rt, from_node='ironforge', dest_name='Menethil Harbor, Wetlands', wait_for_arrival=...)`

    Zero-chat by default (Scheme A):
      1. Primary: reads Protocol v21 native read-only pixel strip (`taxi_frame_shown` + carousel
         `taxi_slot_name_hash` / `gossip_taxi_*`) to locate exact `(taxi_slot_x, taxi_slot_y)` and
         clicks `TaxiButton{index}` with 0 chat typing.
      2. v20 fallback: when running against a v20 probe (before `/reload`), degrades to fixed
         `map_ui_xy` (from argument or `FLIGHT_MASTER_PROFILES`) gated strictly by
         `mouse_focus_hash == djb2_16(f'TaxiButton{idx}')` (still 0 chat typing).
      3. Legacy `_TaxiControlProbe(scanner_mode='chat_run')` is only used if the caller explicitly
         passes `allow_chat_probe=True`.

    Never uses blind sleep or forbidden chords; every takeoff/arrival poll verifies advancing
    telemetry frames, player GUID continuity, and non-combat/alive safety guards.
    """
    raw_dest = dest_name if dest_name is not None else dest_name_or_node_id
    if raw_dest is None:
        raise ValueError('destination must be provided via dest_name_or_node_id or dest_name')

    if wait_for_arrival is None:
        wait_for_arrival = (dest_name_or_node_id is not None and dest_name is None)

    dest_profile = None
    if isinstance(raw_dest, (FlightMasterSpec, int)) and not isinstance(raw_dest, bool):
        dest_profile = resolve_flight_master_profile(raw_dest)
        resolved_dest_name = dest_profile.node_name
    else:
        dest_str = str(raw_dest).strip()
        try:
            dest_profile = resolve_flight_master_profile(dest_str)
            resolved_dest_name = dest_profile.node_name
        except KeyError:
            resolved_dest_name = dest_str

    _taxi_lua_name(resolved_dest_name)  # Validate before any client interaction.

    start = _read_advancing(runtime)
    if from_node is not None:
        profile = resolve_flight_master_profile(from_node)
    else:
        profile, _det_dist = detect_nearest_flight_master(start)
        if profile is None:
            return dict(
                ok=False,
                result='origin_flight_master_unknown',
                from_node=None,
                dest_name=resolved_dest_name,
                dest_node_id=dest_profile.taxi_node_id if dest_profile else None,
                final=start,
            )

    rec = dict(
        ok=False,
        result='preflight_rejected',
        from_node=profile.key,
        from_node_id=profile.taxi_node_id,
        dest_name=resolved_dest_name,
        dest_node_id=dest_profile.taxi_node_id if dest_profile else None,
        probe_mode=None,
        final=start,
    )
    guid = start.get('player_guid')

    def safe(state):
        return (guid and state.get('player_guid') == guid
                and not state.get('combat') and not state.get('dead'))

    def stationary(state):
        return (safe(state) and state.get('speed') == 0
                and state.get('zone_hash') == start.get('zone_hash'))

    if not stationary(start) or not start.get('zone_hash'):
        return rec

    inter = None
    if not already_open:
        if walk_to_origin:
            eff_origin_nav3d = build_town_nav3d(
                zone_hash=start.get('zone_hash'),
                zone=profile.zone,
                nav3d=nav3d,
            )
            inter = rec['interact'] = discover_flight_path(
                runtime,
                profile,
                walk_to_npc=True,
                nav3d=eff_origin_nav3d,
                close_after=False,
                audit_taxi=False,
            )
        else:
            unlock_kw = dict(spec=profile, close_after=False, audit_taxi=False)
            if profile.face_heading is None:
                dyn_hdg = _flight_master_dynamic_heading(start, profile)
                if dyn_hdg is not None:
                    unlock_kw['face_heading'] = dyn_hdg
            inter = rec['interact'] = unlock_flight_master(runtime, **unlock_kw)
        if inter['result'] != 'unlocked':
            rec['result'] = inter['result']
            rec['final'] = inter.get('final', start)
            return rec

    probe_hint = (inter.get('final') if isinstance(inter, dict) and inter.get('final') else start)
    eff_map_ui_xy = _normalize_map_ui_candidates(
        map_ui_xy if map_ui_xy is not None else (dest_profile.map_ui_xy if dest_profile else ())
    )

    before = None
    clicked_ok = False
    kind, index, point = 0, 0, None

    # Mode 1 (Default): Protocol v21 native read-only pixel strip (0 chat typing).
    if _has_native_taxi_telemetry(probe_hint):
        rec['probe_mode'] = 'native_v21'
        dest_hash = name_hash(resolved_dest_name)
        origin_hash = name_hash(profile.node_name)
        kind, index, point, meta = _probe_taxi_control_native(
            runtime,
            dest_hash,
            origin_hash=origin_hash,
            state_guard=stationary,
            timeout=taxi_probe_timeout,
        )
        rec['taxi_probe'] = meta
        if kind == 2:
            rec['gossip'] = click_named_button(
                runtime, point, f'GossipTitleButton{index}',
                coord_space='raw', state_guard=stationary,
            )
            if not rec['gossip']['ok']:
                rec['result'] = 'taxi_gossip_click_failed'
                return rec
            runtime.sleep(0.45)
            kind, index, point, meta2 = _probe_taxi_control_native(
                runtime,
                dest_hash,
                origin_hash=origin_hash,
                state_guard=stationary,
                timeout=taxi_probe_timeout,
            )
            rec['taxi_probe'] = meta2
        if kind == 1:
            before = _read_advancing(runtime)
            if not stationary(before):
                return rec
            rec['click'] = click_named_button(
                runtime, point, f'TaxiButton{index}', coord_space='raw',
                state_guard=stationary,
            )
            if not rec['click']['ok']:
                rec['result'] = 'destination_click_failed'
                return rec
            clicked_ok = True

    # Mode 2 (v20 Zero-Chat Fallback): fixed UI coordinates + mouse_focus_hash == TaxiButton{idx}.
    if not clicked_ok and eff_map_ui_xy:
        rec['probe_mode'] = 'v20_map_ui_xy'
        before = _read_advancing(runtime)
        if not stationary(before):
            return rec
        rec['click'] = _click_taxi_button_v20_fallback(
            runtime,
            eff_map_ui_xy,
            coord_space=map_ui_coord_space,
            state_guard=stationary,
        )
        if rec['click']['ok']:
            clicked_ok = True
        elif not allow_chat_probe:
            rec['result'] = 'destination_click_failed'
            return rec

    # Mode 3 (Explicit Legacy Opt-in ONLY): chat_run _TaxiControlProbe.
    if not clicked_ok and allow_chat_probe:
        rec['probe_mode'] = 'chat_run_legacy'
        probe = _TaxiControlProbe(runtime, scanner_mode='chat_run')
        try:
            setup = probe.setup()
            if not setup['ok']:
                rec.update(result='taxi_probe_failed', reason=setup['reason'])
                return rec
            kind, index, point = probe.control(profile.node_name, resolved_dest_name)
            if kind == 2:
                rec['gossip'] = click_named_button(runtime, point, f'GossipTitleButton{index}',
                                                   coord_space='raw', state_guard=stationary)
                if not rec['gossip']['ok']:
                    rec['result'] = 'taxi_gossip_click_failed'
                    return rec
                runtime.sleep(0.45)
                kind, index, point = probe.control(profile.node_name, resolved_dest_name)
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
        clicked_ok = True

    if not clicked_ok:
        if rec['probe_mode'] is None:
            rec['probe_mode'] = 'v20_unavailable'
            rec['reason'] = 'v20_missing_map_ui_xy_and_chat_probe_disabled'
        rec['result'] = 'destination_not_verified'
        return rec

    t0 = runtime.clock()
    deadline = t0 + takeoff_timeout
    rec['result'] = 'takeoff_unconfirmed'
    while runtime.running and runtime.clock() < deadline:
        state = rec['final'] = _read_advancing(runtime)
        if not safe(state):
            rec['result'] = 'flight_guard_stopped'
            return rec
        paid = before.get('money') is not None and state.get('money') is not None and state['money'] < before['money']
        if paid or (state.get('speed') or 0) > 15:
            fare = (before['money'] - state['money']) if paid else 0
            rec.update(
                ok=(not wait_for_arrival),
                result='takeoff_confirmed',
                takeoff=state,
                takeoff_evidence='fare' if paid else 'speed',
                fare_copper=fare,
            )
            break
        runtime.sleep(0.15)
    if rec['result'] != 'takeoff_confirmed' or not wait_for_arrival:
        return rec

    same_zone_flight = bool(
        dest_profile is not None
        and dest_profile.zone_hash is not None
        and dest_profile.zone_hash == before.get('zone_hash')
    )
    deadline = runtime.clock() + arrival_timeout
    rec['result'] = 'arrival_unconfirmed'
    stopped = 0
    while runtime.running and runtime.clock() < deadline:
        state = rec['final'] = _read_advancing(runtime)
        if not safe(state):
            rec['result'] = 'flight_guard_stopped'
            break
        if same_zone_flight:
            px0, py0 = before.get('pos_x'), before.get('pos_y')
            px1, py1 = state.get('pos_x'), state.get('pos_y')
            arrived_loc = (
                px0 is not None and py0 is not None and px1 is not None and py1 is not None
                and math.hypot(px1 - px0, py1 - py0) >= 0.05
            )
        else:
            zh_now = state.get('zone_hash')
            arrived_loc = bool(zh_now and zh_now != before.get('zone_hash'))
            if arrived_loc and strict_dest_zone and dest_profile and dest_profile.zone_hash:
                arrived_loc = (zh_now == dest_profile.zone_hash)
        stopped = stopped + 1 if arrived_loc and state.get('speed') == 0 else 0
        if stopped == 3:
            rec['result'] = 'arrival_confirmed'
            rec['ok'] = True
            rec['flight_elapsed_s'] = round(runtime.clock() - t0, 2)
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


def is_sellable_junk_item(
    item,
    *,
    protected_item_ids=DEFAULT_PROTECTED_ITEM_IDS,
    max_quality=0,
    max_sell_quality=None,
    sell_profile=None,
):
    """Strict whitelist/protection check for vendor junk selling.

    Supports:
      - Default backward-compatible mode (`sell_profile=None, max_sell_quality=None`):
        sells Poor (`quality == 0`) by default, or unbound non-consumable Common (`quality <= 1`)
        when `max_quality >= 1` (strictly protecting green+ even if `max_quality >= 2`).
      - Explicit `max_sell_quality` (0..3): allows selling unequipped bag items up to
        Grey=0 / White=1 / Green=2 / Blue=3 (including replaced Soulbound Green/Blue gear
        for `quality in (2, 3)` while keeping Soulbound White items protected), and STILL
        hard-protects Epic/Legendary (`quality >= 4`), Hearthstone (`6948`), all Mana Gems &
        conjured water/food (`is_conjured` & `protected_item_ids`), quest items (`is_quest`),
        consumables/water/food (`is_consumable`), equipped items, locked/readable/zero-price items.
      - Named `sell_profile` (`conservative`, `aggressive_leveling`, `aggressive_leveling_full`,
        `sell_everything`).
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

    quality = item.get('quality')
    if not isinstance(quality, int) or isinstance(quality, bool) or quality < 0:
        return False, f'quality_{quality}_protected'

    if sell_profile is not None:
        if sell_profile not in SELL_PROFILES:
            raise ValueError(f'unknown sell_profile: {sell_profile!r}')
        prof = SELL_PROFILES[sell_profile]
        allowed_max = int(prof['max_quality'])
        allow_consumable = bool(prof['allow_consumable'])
        allow_bound = bool(prof.get('allow_bound', False))
        allow_locked = bool(prof.get('allow_locked', False))
    elif max_sell_quality is not None:
        allowed_max = min(3, max(0, int(max_sell_quality)))
        allow_consumable = False
        # For explicit `max_sell_quality >= 2`, allow unequipped replaced soulbound
        # green/blue gear (`quality in (2, 3)`) while keeping soulbound white items protected.
        allow_bound = quality in (2, 3)
        allow_locked = False
    else:
        allowed_max = 1 if int(max_quality) >= 1 else 0
        allow_consumable = False
        allow_bound = False
        allow_locked = False

    if quality > allowed_max:
        return False, f'quality_{quality}_protected'

    item_id = int(item.get('item_id', 0) or 0)
    if item_id <= 0 or item_id in protected_item_ids:
        return False, 'protected_item_id'

    if item.get('is_quest') or (flags & ITEM_FLAG_QUEST):
        return False, 'quest_item'

    if item.get('is_conjured'):
        return False, 'conjured_item'

    is_bound_item = bool(item.get('is_bound') or (flags & ITEM_FLAG_BOUND))
    if not allow_bound and is_bound_item:
        return False, 'bound_or_conjured_item'

    if not allow_consumable and (item.get('is_consumable') or (flags & ITEM_FLAG_CONSUMABLE)):
        return False, 'consumable_food_water'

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
    if quality == 2:
        return True, ('eligible_uncommon_bound_gear' if is_bound_item else 'eligible_uncommon_boe')
    return True, ('eligible_rare_bound_gear' if is_bound_item else 'eligible_rare_item')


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
                 scanner_mode=None, prefer_builtin=True, builtin_detect_timeout=1.5,
                 builtin_detect_kinds=None):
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
        self.builtin_detect_kinds = tuple(builtin_detect_kinds) if builtin_detect_kinds is not None else None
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

    def _detect_builtin_strip(self, accepted_kinds=None):
        """Passively detect if built-in `WowProbeTown.lua` is already emitting top micro-strip."""
        if accepted_kinds is None:
            accepted_kinds = self.builtin_detect_kinds or (
                RO_STRIP_KIND_MERCHANT_STATUS,
                RO_STRIP_KIND_BAG_BAR,
                RO_STRIP_KIND_BAG_PAGE,
            )
        deadline = self.runtime.clock() + self.builtin_detect_timeout
        while self.runtime.running and self.runtime.clock() < deadline:
            _read_advancing(self.runtime)
            img = self.runtime.last_image
            if img is not None:
                try:
                    kind, seq, _payload = self.decode_strip(img)
                    if kind in accepted_kinds:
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
                    is_lootable=bool(flags & ITEM_FLAG_LOOTABLE),
                    is_lockbox=bool(flags & ITEM_FLAG_LOCKBOX),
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
                    is_lootable=bool(flags & ITEM_FLAG_LOOTABLE),
                    is_lockbox=bool(flags & ITEM_FLAG_LOCKBOX),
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


def make_builtin_packet_reader(scanner):
    """Adapt a `ReadOnlyLuaMerchantScanner` to `town_probes_client` `packet_reader` signature."""
    def _read_packet(accepted_kinds, *, timeout_s=2.5):
        kind_set = set(int(k) for k in accepted_kinds)
        try:
            kind, _seq, payload = scanner._poll_builtin_strip(
                lambda k, _p: int(k) in kind_set,
                timeout=timeout_s,
                require_new_seq=True,
            )
            return int(kind), payload
        except RuntimeError:
            return None
    return _read_packet


def make_builtin_mailbox_probe(runtime, *, decode_strip=decode_town_strip_image, builtin_detect_timeout=1.5):
    """Create a zero-chat `BuiltinMailboxProbe` reading `WowProbeTown.lua` kinds 9..11."""
    from .town_probes_client import BuiltinMailboxProbe
    scanner = ReadOnlyLuaMerchantScanner(
        runtime,
        decode_strip=decode_strip,
        scanner_mode='builtin_addon',
        builtin_detect_timeout=builtin_detect_timeout,
    )
    return scanner, BuiltinMailboxProbe(make_builtin_packet_reader(scanner))


def make_builtin_equip_probe(runtime, *, decode_strip=decode_town_strip_image, builtin_detect_timeout=2.5):
    """Create a zero-chat `BuiltinEquipProbe` reading `WowProbeTown.lua` kinds 12..14 (and kind 3 bag bar)."""
    from .town_probes_client import BuiltinEquipProbe
    from .town_probes_codec import (
        RO_STRIP_KIND_EQUIP_BAG_PAGE,
        RO_STRIP_KIND_EQUIP_STATUS,
        RO_STRIP_KIND_PAPERDOLL_PAGE,
    )
    scanner = ReadOnlyLuaMerchantScanner(
        runtime,
        decode_strip=decode_strip,
        scanner_mode='builtin_addon',
        builtin_detect_timeout=builtin_detect_timeout,
        builtin_detect_kinds=(
            RO_STRIP_KIND_BAG_BAR,
            RO_STRIP_KIND_EQUIP_STATUS,
            RO_STRIP_KIND_PAPERDOLL_PAGE,
            RO_STRIP_KIND_EQUIP_BAG_PAGE,
        ),
    )
    return scanner, BuiltinEquipProbe(make_builtin_packet_reader(scanner))


class _TrainerControlProbe(ReadOnlyLuaMerchantScanner):
    """Inspect trainer rows, selection and spellbook without buying through Lua.

    Defaults to zero-chat `WowProbeTown.lua` kinds 6/7/8 via `BuiltinTrainerProbe`
    when `scanner_mode='builtin_addon'`; preserves legacy `/run` path for `'chat_run'`.
    """

    KIND = 5
    BUILTIN_KINDS = (6, 7, 8)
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

    def _detect_builtin_strip(self, accepted_kinds=None):
        return super()._detect_builtin_strip(accepted_kinds or self.BUILTIN_KINDS)

    def _get_builtin_client(self):
        client = getattr(self, '_builtin_trainer_client', None)
        if client is None:
            from .town_probes_client import BuiltinTrainerProbe
            client = BuiltinTrainerProbe(make_builtin_packet_reader(self))
            self._builtin_trainer_client = client
        return client

    def set_target(self, name, rank):
        if self._builtin:
            self._get_builtin_client().set_target(name, rank)
            return
        for var, text in (('_WNN', name), ('_WNR', rank or '')):
            # Escape bytes before interpolating into Lua; lower in the client to match its locale.
            literal = ''.join(f'\\{byte:03d}' for byte in text.encode('utf-8'))
            sent = send_chat_command(self.runtime, f'/run {var}=("{literal}"):lower()', wait_after_s=0.08)
            if not sent['ok']:
                raise RuntimeError('trainer_name_query_' + sent['reason'])

    def snapshot(self):
        if self._builtin:
            return self._get_builtin_client().snapshot()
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


def train_named_spell(runtime, spell_name, *, rank=None, max_scroll_steps=60,
                      scanner_mode='builtin_addon', allow_chat_probe=False):
    """Buy one exact skill in an open trainer window. Names and ranks use the client language.

    Defaults to zero-chat `scanner_mode='builtin_addon'` (WowProbeTown.lua kinds 6/7/8).
    """
    name = _trainer_term(spell_name)
    rank = _trainer_term(rank) if rank is not None else None
    rec = dict(result='not_started', spell_name=name, rank=rank, spent=0)
    eff_mode = 'chat_run' if (allow_chat_probe and scanner_mode == 'builtin_addon') else scanner_mode
    probe = _TrainerControlProbe(runtime, scanner_mode=eff_mode)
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


def _is_builtin_strip_timeout_error(exc) -> bool:
    """Return True when ``exc`` is a ``WowProbeTown.lua`` builtin strip-hide timeout."""
    return isinstance(exc, RuntimeError) and 'builtin_town_strip_timeout' in str(exc)


def _close_bag_frame(
    runtime,
    bag_idx,
    frame_idx,
    close_xy,
    bag_bar_coords,
    *,
    budget=4.0,
    open_bags_mask=None,
):
    res = None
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
    if res is None or not res.get('ok'):
        res = _toggle_bag_via_bar(runtime, bag_idx, bag_bar_coords, budget=budget)
    if isinstance(res, dict) and open_bags_mask is not None:
        rem_mask = int(open_bags_mask) & ~(1 << int(bag_idx))
        res = dict(
            res,
            remaining_open_bags_mask=rem_mask,
            strip_hidden_expected=bool(res.get('ok') and rem_mask == 0),
        )
    return res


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


def is_openable_loot_container(
    item,
    *,
    protected_item_ids=DEFAULT_PROTECTED_ITEM_IDS,
    openable_container_ids=DEFAULT_OPENABLE_CONTAINER_IDS,
    locked_box_ids=LOCKED_LOCKBOX_ITEM_IDS,
):
    """Strict safety-gated classifier for unlocked right-click loot containers (bags/clams).

    Uses two complementary positive signals:
      1. Live probe `ITEM_FLAG_LOOTABLE` (`is_lootable` / `lootable`) from WoW 3.3.5a
         `GetContainerItemInfo(b, s)` 6th return (priority).
      2. Verified unlocked 1-60/WotLK fallback ID table (`DEFAULT_OPENABLE_CONTAINER_IDS`,
         covering Oozing Bag 20768, Slimy/Scum Covered Bag 20766/20767, clams 5523/5524/
         7973/24476/36781).

    Hard-blocks (zero false positives):
      - Locked lockboxes / pickpocket junkboxes (`LOCKED_LOCKBOX_ITEM_IDS` or `ITEM_FLAG_LOCKBOX`
        from read-only tooltip `LOCKED` / `Lockpicking` scan)
      - Hearthstone (6948), Mana Gems, Conjured Water/Food (`protected_item_ids` / `is_conjured`)
      - Quest items (`is_quest` / `ITEM_FLAG_QUEST`), even if `lootable` is set
      - Consumables (`is_consumable` / `ITEM_FLAG_CONSUMABLE`)
      - Readable scrolls/books (`readable` / `ITEM_FLAG_READABLE`)
      - Transiently locked slots (`locked` / `ITEM_FLAG_LOCKED`)
      - Equipped or equippable gear/bags (`is_equipped` / `ITEM_FLAG_EQUIPPED` / `is_equippable` / `equip_loc`)
      - Epic/Legendary items (`quality >= 4`)
    """
    if not isinstance(item, dict):
        return False, 'invalid_item_record'
    bag = item.get('bag')
    slot = item.get('slot')
    if bag not in (0, 1, 2, 3, 4) or not isinstance(slot, int) or slot < 1:
        return False, 'invalid_bag_slot'

    count = int(item.get('count', 1) if item.get('count') is not None else 1)
    if count < 1:
        return False, 'empty_stack'

    item_id = int(item.get('item_id', 0) or 0)
    if item_id <= 0:
        return False, 'invalid_item_id'

    if item_id in protected_item_ids:
        return False, 'protected_item_id'

    flags = int(item.get('flags', 0) or 0)
    if item_id in locked_box_ids or item.get('is_lockbox') or (flags & ITEM_FLAG_LOCKBOX):
        return False, 'locked_lockbox'

    if item.get('is_equipped') or (flags & ITEM_FLAG_EQUIPPED):
        return False, 'equipped_item'

    if item.get('is_equippable') or bool(item.get('equip_loc')):
        return False, 'equippable_item'

    if item.get('is_quest') or (flags & ITEM_FLAG_QUEST):
        return False, 'quest_item'

    if item.get('is_conjured'):
        return False, 'conjured_item'

    if item.get('is_consumable') or (flags & ITEM_FLAG_CONSUMABLE):
        return False, 'consumable_item'

    if item.get('locked') or (flags & ITEM_FLAG_LOCKED):
        return False, 'locked_item'

    if item.get('readable') or (flags & ITEM_FLAG_READABLE):
        return False, 'readable_item'

    quality = item.get('quality')
    if isinstance(quality, int) and not isinstance(quality, bool) and quality >= 4:
        return False, 'epic_or_higher_protected'

    has_lootable_flag = bool(
        item.get('is_lootable') or item.get('lootable') or (flags & ITEM_FLAG_LOOTABLE)
    )
    in_known_ids = item_id in openable_container_ids
    if has_lootable_flag and in_known_ids:
        return True, 'probe_lootable_and_known_id'
    if has_lootable_flag:
        return True, 'probe_lootable_flag'
    if in_known_ids:
        return True, 'known_openable_container_id'
    return False, 'not_openable_container'


def _loot_open_loot_frame(runtime, *, budget=4.0, max_slots=4):
    """Drain an open `LootFrame` zero-chat by clicking `LootButton1..4` gated by `mouse_focus_hash`.

    Handles both default top-left `LootFrame` positioning (`UIPARENT_LOOT_BUTTONS`) and
    "Open Loot Window at Mouse" positioning (relative to current `ui_cursor_x/y`).
    If items remain (e.g. bags filled mid-loot), attempts to close `LootCloseButton`.
    """
    deadline = runtime.clock() + float(budget)
    looted_clicks = 0
    closed_by_btn = False
    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat'):
        return dict(
            looted_clicks=0,
            closed=False,
            loot_shown_after=bool(state.get('loot_shown')),
            combat_or_dead=True,
            closed_by_btn=False,
        )

    for _pass in range(2):
        if not state.get('loot_shown'):
            break
        clicked_this_pass = False
        for slot_idx in range(1, max(1, int(max_slots)) + 1):
            if not runtime.running or runtime.clock() >= deadline:
                break
            state = _read_advancing(runtime)
            if state.get('dead') or state.get('combat'):
                return dict(
                    looted_clicks=looted_clicks,
                    closed=False,
                    loot_shown_after=bool(state.get('loot_shown')),
                    combat_or_dead=True,
                    closed_by_btn=closed_by_btn,
                )
            if not state.get('loot_shown'):
                break
            btn_name = f'LootButton{slot_idx}'
            candidates = [('uiparent', UIPARENT_LOOT_BUTTONS[min(slot_idx - 1, len(UIPARENT_LOOT_BUTTONS) - 1)])]
            cur_x = state.get('ui_cursor_x')
            cur_y = state.get('ui_cursor_y')
            if isinstance(cur_x, (int, float)) and isinstance(cur_y, (int, float)):
                # "Open Loot Window at Mouse" places LootButton1 near the cursor center.
                dy = (slot_idx - 1) * 41.0
                candidates.append(('raw', (float(cur_x), float(cur_y) - dy)))
            hit = False
            for cspace, pt in candidates:
                rem = deadline - runtime.clock()
                if rem <= 0.25:
                    break
                res = click_named_button(
                    runtime,
                    pt,
                    btn_name,
                    button='left',
                    coord_space=cspace,
                    budget=min(1.2, rem),
                    tolerance=6.0,
                )
                if res.get('state') and (res['state'].get('dead') or res['state'].get('combat')):
                    return dict(
                        looted_clicks=looted_clicks,
                        closed=False,
                        loot_shown_after=bool(res['state'].get('loot_shown')),
                        combat_or_dead=True,
                        closed_by_btn=closed_by_btn,
                    )
                if res.get('ok'):
                    looted_clicks += 1
                    clicked_this_pass = True
                    hit = True
                    runtime.sleep(0.18)
                    state = _read_advancing(runtime)
                    break
            if not hit and slot_idx == 1:
                break
        if not clicked_this_pass:
            break

    state = _read_advancing(runtime)
    if state.get('loot_shown') and not state.get('dead') and not state.get('combat') and runtime.clock() < deadline:
        close_res = click_named_button(
            runtime,
            UIPARENT_LOOT_CLOSE,
            'LootCloseButton',
            button='left',
            coord_space='uiparent',
            budget=min(1.5, max(0.3, deadline - runtime.clock())),
            tolerance=6.0,
        )
        if close_res.get('ok'):
            closed_by_btn = True
            runtime.sleep(0.18)
            state = _read_advancing(runtime)

    still_shown = bool(state.get('loot_shown'))
    return dict(
        looted_clicks=looted_clicks,
        closed=not still_shown,
        loot_shown_after=still_shown,
        combat_or_dead=bool(state.get('dead') or state.get('combat')),
        closed_by_btn=closed_by_btn,
    )


def open_bag_loot_containers(
    runtime,
    *,
    scanner=None,
    scanner_mode='builtin_addon',
    auto_loot=False,
    max_open_containers=32,
    max_slot_retries=2,
    min_free_slots=1,
    budget_s=45.0,
    open_confirm_s=0.45,
    protected_item_ids=DEFAULT_PROTECTED_ITEM_IDS,
    openable_container_ids=DEFAULT_OPENABLE_CONTAINER_IDS,
    locked_box_ids=LOCKED_LOCKBOX_ITEM_IDS,
    close_bags_after=True,
    teardown_scanner=True,
):
    """Zero-chat auto-opener for unlocked loot bags/clams in bags 0..4 BEFORE merchant interaction.

    Invariants:
      - MUST only run while `MerchantFrame` is closed (otherwise right-clicking an item
        attempts to sell it to the merchant instead of opening it).
      - Requires OOC, alive, no game menu, and at least `min_free_slots` free bag slots.
      - Uses `Shift+Right-Click` (or plain `Right-Click` when `auto_loot=True`), draining
        `LootFrame` via `LootButton1..4` if it opens and auto-flipping shift polarity once
        so subsequent containers loot in 1 click regardless of client Auto-Loot CVar.
      - Verifies every opened container by re-scanning the bag slot (slot cleared, item_id
        changed, or stack count decremented) with bounded retries & cap (`max_open_containers`).
    """
    started = runtime.clock()
    deadline = started + float(budget_s)
    max_open = max(0, int(max_open_containers))
    rec = dict(
        result='init',
        enabled=(max_open > 0),
        status='init',
        stop_reason=None,
        containers_opened=[],
        container_open_attempts=0,
        container_open_skipped=[],
        free_slots_before=None,
        bag_items_before_open=0,
        bag_items_after_open=0,
        money_before_open=0,
        money_after_open=0,
        elapsed_s=0.0,
    )
    if max_open <= 0:
        rec['result'] = 'disabled'
        rec['status'] = 'disabled'
        rec['stop_reason'] = 'max_open_containers_zero'
        return rec

    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat'):
        rec['result'] = 'combat_or_dead'
        rec['status'] = 'aborted'
        rec['stop_reason'] = 'combat_or_dead'
        rec['final'] = state
        rec['elapsed_s'] = round(runtime.clock() - started, 2)
        return rec
    if state.get('game_menu'):
        rec['result'] = 'unsafe_state'
        rec['status'] = 'aborted'
        rec['stop_reason'] = 'game_menu_open'
        rec['final'] = state
        rec['elapsed_s'] = round(runtime.clock() - started, 2)
        return rec

    # If a stale LootFrame is already open (e.g. from a prior partial run), drain or close it
    # first so it cannot occlude ContainerFrame1 bag slots below it.
    if state.get('loot_shown') and runtime.running:
        pre_loot = _loot_open_loot_frame(
            runtime,
            budget=min(3.0, max(0.5, deadline - runtime.clock())),
        )
        if pre_loot.get('combat_or_dead'):
            rec['result'] = 'combat_or_dead'
            rec['status'] = 'aborted'
            rec['stop_reason'] = 'combat_or_dead'
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            return rec
        state = _read_advancing(runtime)
        if state.get('loot_shown') and not state.get('game_menu') and not state.get('combat'):
            _tap_key_unoccluded(runtime, VK_ESCAPE)
            runtime.sleep(0.25)
            state = _read_advancing(runtime)

    # Right after `--enter-first` world entry, WoW 3.3.5a can report `bag_items == 0` for ~1s
    # while initial container links sync from the server; wait briefly so bag scans aren't empty.
    if int(state.get('bag_items', 0) or 0) == 0 and runtime.running:
        bag_settle_deadline = min(deadline, runtime.clock() + 2.0)
        while runtime.running and runtime.clock() < bag_settle_deadline:
            runtime.sleep(0.20)
            state = _read_advancing(runtime)
            if state.get('dead') or state.get('combat') or state.get('game_menu'):
                break
            if int(state.get('bag_items', 0) or 0) > 0:
                break

    rec['bag_items_before_open'] = int(state.get('bag_items', 0) or 0)
    rec['money_before_open'] = int(state.get('money', 0) or 0)

    own_scanner = scanner is None
    sc = scanner or ReadOnlyLuaMerchantScanner(
        runtime,
        scanner_mode=scanner_mode,
        builtin_detect_timeout=2.5,
    )
    toggled_bag_for_probe = False
    bag_bar_coords = {}
    aborted_reason = None
    stop_reason = None
    expected_open_mask = 0
    closed_bag_this_pass = False

    def _read_status_after_bag_close(*, allow_strip_hide=False):
        nonlocal expected_open_mask
        if allow_strip_hide and expected_open_mask == 0:
            return dict(merchant_shown=False, open_bags_mask=0, strip_hidden_bags_closed=True)
        try:
            st_m = sc.read_merchant_status()
            expected_open_mask = int(st_m.get('open_bags_mask', 0) or 0)
            return st_m
        except RuntimeError as exc_m:
            if allow_strip_hide and _is_builtin_strip_timeout_error(exc_m):
                # HR-040: When MerchantFrame is closed and the last open bag closes,
                # WowProbeTown.lua:804 hides the top strip immediately (`bags_open == false`).
                # Strip disappearance after closing a bag confirms bags ARE closed cleanly.
                expected_open_mask = 0
                return dict(merchant_shown=False, open_bags_mask=0, strip_hidden_bags_closed=True)
            raise

    try:
        runtime.phase('town_open_containers_scan')
        setup_res = sc.setup()
        if not setup_res.get('ok') and scanner_mode in ('builtin_addon', 'auto'):
            # WowProbeTown.lua emits strip while any bag is open; tap 'B' (VK_B) zero-chat.
            _tap_key_unoccluded(runtime, VK_B)
            toggled_bag_for_probe = True
            runtime.sleep(0.65)
            setup_res = sc.setup()
        if not setup_res.get('ok'):
            try:
                runtime.io.capture(runtime.telemetry.capture, 'open_containers_setup_failed.png')
            except Exception:
                pass
            rec['result'] = 'scanner_' + setup_res.get('reason', 'setup_failed')
            rec['status'] = 'scanner_unavailable'
            rec['stop_reason'] = 'scanner_unavailable'
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            return rec

        mstatus = sc.read_merchant_status()
        expected_open_mask = int(mstatus.get('open_bags_mask', 0) or 0)
        if mstatus.get('merchant_shown'):
            rec['result'] = 'skipped_merchant_open'
            rec['status'] = 'skipped_merchant_open'
            rec['stop_reason'] = 'merchant_already_open'
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            return rec

        bag_bar_coords = sc.read_bag_bar_coords() or {}
        bag_slots = mstatus.get('bag_slots', [16, 0, 0, 0, 0]) or [16, 0, 0, 0, 0]
        total_slots = sum(max(0, int(n or 0)) for n in bag_slots[:5])

        bags_with_containers = []
        eligible_survey = []
        scanned_used = 0
        for bag_idx in range(5):
            if bag_idx >= len(bag_slots) or int(bag_slots[bag_idx] or 0) <= 0:
                continue
            if runtime.clock() >= deadline:
                stop_reason = 'budget_exhausted'
                break
            scan = sc.scan_bag(bag_idx)
            bag_items_list = scan.get('items', ()) or ()
            bag_non_empty = int(scan.get('total_non_empty', len(bag_items_list)) or 0)
            scanned_used += max(bag_non_empty, len(bag_items_list))
            eligible_in_bag = []
            for item in bag_items_list:
                ok, reason = is_openable_loot_container(
                    item,
                    protected_item_ids=protected_item_ids,
                    openable_container_ids=openable_container_ids,
                    locked_box_ids=locked_box_ids,
                )
                if ok:
                    eligible_in_bag.append((item, reason))
                    eligible_survey.append((bag_idx, item, reason))
                elif reason == 'locked_lockbox':
                    rec['container_open_skipped'].append(dict(
                        bag=bag_idx,
                        slot=item.get('slot'),
                        item_id=item.get('item_id'),
                        quality=item.get('quality'),
                        count=item.get('count'),
                        reason='locked_lockbox',
                    ))
            if eligible_in_bag:
                bags_with_containers.append(bag_idx)

        cur_st = _read_advancing(runtime)
        if cur_st.get('dead') or cur_st.get('combat'):
            aborted_reason = 'combat_or_dead'
        else:
            used_now = max(int(cur_st.get('bag_items', 0) or 0), scanned_used)
            free_slots_before = max(0, total_slots - used_now) if total_slots > 0 else 0
            rec['free_slots_before'] = free_slots_before
            if not bags_with_containers:
                stop_reason = stop_reason or 'no_containers_found'
            elif free_slots_before < int(min_free_slots):
                stop_reason = 'no_free_bag_slots'
                for b_idx, it, _match_reason in eligible_survey:
                    rec['container_open_skipped'].append(dict(
                        bag=b_idx,
                        slot=it.get('slot'),
                        item_id=it.get('item_id'),
                        quality=it.get('quality'),
                        count=it.get('count'),
                        reason='no_free_bag_slots',
                    ))

        if aborted_reason is None and stop_reason is None and bags_with_containers:
            runtime.phase('town_open_containers')
            open_mask = int(mstatus.get('open_bags_mask', 0) or 0)
            bags_with_containers.sort(key=lambda b: (0 if (open_mask & (1 << b)) else 1, b))

            effective_shift = not bool(auto_loot)
            shift_flipped = False
            failed_slots = set()
            consecutive_failures = 0
            max_consecutive_failures = 3

            for bag_idx in bags_with_containers:
                if aborted_reason is not None or stop_reason is not None:
                    break
                if not runtime.running:
                    aborted_reason = 'interrupted'
                    break
                if runtime.clock() >= deadline:
                    stop_reason = 'budget_exhausted'
                    break
                if len(rec['containers_opened']) >= max_open:
                    stop_reason = 'max_open_containers_reached'
                    break

                cur_status = _read_status_after_bag_close(allow_strip_hide=closed_bag_this_pass)
                if cur_status.get('merchant_shown'):
                    stop_reason = 'merchant_opened_mid_pass'
                    break

                cur_open = int(cur_status.get('open_bags_mask', 0) or 0)
                closed_any = False
                for other_b in range(5):
                    if other_b != bag_idx and (cur_open & (1 << other_b)):
                        if bag_bar_coords.get(other_b) and bag_bar_coords[other_b] != (0, 0):
                            toggle_close_res = _toggle_bag_via_bar(
                                runtime,
                                other_b,
                                bag_bar_coords,
                                budget=min(4.0, max(0.5, deadline - runtime.clock())),
                            )
                            closed_any = True
                            if toggle_close_res and toggle_close_res.get('ok'):
                                closed_bag_this_pass = True
                                expected_open_mask &= ~(1 << other_b)
                if closed_any:
                    cur_status = _read_status_after_bag_close(allow_strip_hide=True)
                    cur_open = int(cur_status.get('open_bags_mask', 0) or 0)

                opened_here = False
                if not (cur_open & (1 << bag_idx)):
                    if bag_bar_coords.get(bag_idx) and bag_bar_coords[bag_idx] != (0, 0):
                        open_res = _toggle_bag_via_bar(
                            runtime,
                            bag_idx,
                            bag_bar_coords,
                            budget=min(4.5, max(0.5, deadline - runtime.clock())),
                        )
                    elif bag_idx == 0:
                        _tap_key_unoccluded(runtime, VK_B)
                        runtime.sleep(0.28)
                        open_res = dict(ok=True, reason='vk_b_open')
                    else:
                        open_res = dict(ok=False, reason='bag_bar_coord_unavailable')
                    if not open_res.get('ok'):
                        rec['container_open_skipped'].append(dict(
                            bag=bag_idx,
                            slot=None,
                            item_id=0,
                            reason='bag_open_' + open_res.get('reason', 'failed'),
                        ))
                        continue
                    opened_here = True
                    expected_open_mask |= (1 << bag_idx)
                    closed_bag_this_pass = False

                bag_scan = sc.scan_bag(bag_idx)
                frame_idx = int(bag_scan.get('frame_idx', 0) or 0)
                close_xy = bag_scan.get('close_xy', (0, 0))
                if not frame_idx:
                    rec['container_open_skipped'].append(dict(
                        bag=bag_idx,
                        slot=None,
                        item_id=0,
                        reason='bag_frame_not_visible',
                    ))
                    continue

                while runtime.running and aborted_reason is None and stop_reason is None:
                    if runtime.clock() >= deadline:
                        stop_reason = 'budget_exhausted'
                        break
                    if len(rec['containers_opened']) >= max_open:
                        stop_reason = 'max_open_containers_reached'
                        break
                    if consecutive_failures >= max_consecutive_failures:
                        stop_reason = 'consecutive_open_failures'
                        break

                    target_item = None
                    match_reason = None
                    for cand in (bag_scan.get('items', ()) or ()):
                        c_slot = cand.get('slot')
                        if (bag_idx, c_slot) in failed_slots:
                            continue
                        ok, reason = is_openable_loot_container(
                            cand,
                            protected_item_ids=protected_item_ids,
                            openable_container_ids=openable_container_ids,
                            locked_box_ids=locked_box_ids,
                        )
                        if ok:
                            target_item = cand
                            match_reason = reason
                            break
                    if target_item is None:
                        break

                    pre_st = _read_advancing(runtime)
                    if pre_st.get('dead') or pre_st.get('combat'):
                        aborted_reason = 'combat_or_dead'
                        break
                    if total_slots > 0:
                        cur_free = total_slots - int(pre_st.get('bag_items', 0) or 0)
                        if cur_free < int(min_free_slots):
                            stop_reason = 'no_free_bag_slots'
                            rec['container_open_skipped'].append(dict(
                                bag=bag_idx,
                                slot=target_item.get('slot'),
                                item_id=target_item.get('item_id'),
                                quality=target_item.get('quality'),
                                count=target_item.get('count'),
                                reason='no_free_bag_slots',
                            ))
                            break

                    raw_xy = (target_item.get('raw_x', 0), target_item.get('raw_y', 0))
                    item_idx = int(target_item.get('item_idx', 0) or 0)
                    slot_num = target_item.get('slot')
                    old_item_id = int(target_item.get('item_id', 0) or 0)
                    old_count = int(target_item.get('count', 1) or 1)
                    if not item_idx or (raw_xy[0] == 0 and raw_xy[1] == 0):
                        failed_slots.add((bag_idx, slot_num))
                        rec['container_open_skipped'].append(dict(
                            bag=bag_idx,
                            slot=slot_num,
                            item_id=old_item_id,
                            reason='slot_coord_unavailable',
                        ))
                        continue

                    btn_name = f'ContainerFrame{frame_idx}Item{item_idx}'
                    opened_entry = None
                    last_fail_reason = 'slot_unchanged_after_click'

                    for attempt in range(1, max(1, int(max_slot_retries)) + 1):
                        rem = deadline - runtime.clock()
                        if rem <= 0.4:
                            stop_reason = 'budget_exhausted'
                            break
                        atk_st = _read_advancing(runtime)
                        if atk_st.get('dead') or atk_st.get('combat'):
                            aborted_reason = 'combat_or_dead'
                            break

                        rec['container_open_attempts'] += 1
                        used_shift = effective_shift
                        click_res = click_named_button(
                            runtime,
                            raw_xy,
                            btn_name,
                            button='right',
                            shift=used_shift,
                            coord_space='raw',
                            budget=min(4.5, rem),
                            tolerance=5.0,
                        )
                        if not click_res['ok']:
                            last_fail_reason = 'click_' + click_res['reason']
                            if click_res.get('state') and (
                                click_res['state'].get('dead') or click_res['state'].get('combat')
                            ):
                                aborted_reason = 'combat_or_dead'
                                break
                            continue

                        loot_frame_used = False
                        confirm_end = min(deadline, runtime.clock() + float(open_confirm_s))
                        while runtime.running and runtime.clock() < confirm_end:
                            runtime.sleep(0.08)
                            post_st = _read_advancing(runtime)
                            if post_st.get('dead') or post_st.get('combat'):
                                aborted_reason = 'combat_or_dead'
                                break
                            if post_st.get('loot_shown'):
                                # WoW 3.3.5a briefly shows LootFrame (~0.15-0.45s) even when
                                # Shift+Right-Click auto-loot is draining items on the server.
                                # Wait a short grace window before treating it as a stuck LootFrame
                                # so native auto-loot never triggers a false Shift polarity flip.
                                auto_grace_end = min(confirm_end, runtime.clock() + 0.55)
                                while (
                                    runtime.running
                                    and post_st.get('loot_shown')
                                    and runtime.clock() < auto_grace_end
                                ):
                                    runtime.sleep(0.08)
                                    post_st = _read_advancing(runtime)
                                    if post_st.get('dead') or post_st.get('combat'):
                                        aborted_reason = 'combat_or_dead'
                                        break
                                if aborted_reason is not None:
                                    break
                                if not post_st.get('loot_shown'):
                                    break
                                loot_frame_used = True
                                loot_res = _loot_open_loot_frame(
                                    runtime,
                                    budget=min(4.0, max(0.5, deadline - runtime.clock())),
                                )
                                if loot_res.get('combat_or_dead'):
                                    aborted_reason = 'combat_or_dead'
                                    break
                                if (
                                    loot_res.get('closed')
                                    and int(loot_res.get('looted_clicks', 0) or 0) > 0
                                    and not shift_flipped
                                ):
                                    effective_shift = not effective_shift
                                    shift_flipped = True
                                if loot_res.get('loot_shown_after'):
                                    stop_reason = 'loot_frame_stuck_or_bags_full'
                                    last_fail_reason = 'loot_frame_not_emptied'
                                break
                        if aborted_reason is not None:
                            break

                        verify_scan = sc.scan_bag(bag_idx)
                        bag_scan = verify_scan
                        frame_idx = int(bag_scan.get('frame_idx', frame_idx) or frame_idx)
                        close_xy = bag_scan.get('close_xy', close_xy)
                        after_item = next(
                            (it for it in (verify_scan.get('items', ()) or ()) if it.get('slot') == slot_num),
                            None,
                        )
                        new_item_id = int(after_item.get('item_id', 0) or 0) if after_item is not None else 0
                        new_count = int(after_item.get('count', 0) or 0) if after_item is not None else 0
                        opened_ok = (
                            (after_item is None)
                            or (new_item_id != old_item_id)
                            or (new_count < old_count)
                        )
                        if opened_ok:
                            opened_entry = dict(
                                bag=bag_idx,
                                slot=slot_num,
                                item_id=old_item_id,
                                quality=target_item.get('quality'),
                                count_before=old_count,
                                count_after=(new_count if new_item_id == old_item_id else 0),
                                match_reason=match_reason,
                                button_name=btn_name,
                                shift_used=used_shift,
                                loot_frame_used=loot_frame_used,
                                attempts=attempt,
                            )
                            rec['containers_opened'].append(opened_entry)
                            consecutive_failures = 0
                            break

                        if stop_reason is not None:
                            break
                        chk_ms = sc.read_merchant_status()
                        if chk_ms.get('merchant_shown'):
                            stop_reason = 'merchant_opened_mid_pass'
                            last_fail_reason = 'merchant_opened_mid_pass'
                            break

                    if aborted_reason is not None:
                        break
                    if opened_entry is None:
                        failed_slots.add((bag_idx, slot_num))
                        rec['container_open_skipped'].append(dict(
                            bag=bag_idx,
                            slot=slot_num,
                            item_id=old_item_id,
                            button_name=btn_name,
                            reason=last_fail_reason,
                        ))
                        consecutive_failures += 1

                if aborted_reason not in ('combat_or_dead', 'interrupted') and (
                    opened_here or len(bags_with_containers) > 1 or close_bags_after
                ):
                    if runtime.clock() < deadline and frame_idx:
                        close_res = _close_bag_frame(
                            runtime,
                            bag_idx,
                            frame_idx,
                            close_xy,
                            bag_bar_coords,
                            budget=min(4.0, max(0.5, deadline - runtime.clock())),
                            open_bags_mask=expected_open_mask,
                        )
                        if close_res and close_res.get('ok'):
                            closed_bag_this_pass = True
                            expected_open_mask &= ~(1 << bag_idx)

    except Exception as exc:
        if closed_bag_this_pass and _is_builtin_strip_timeout_error(exc):
            # HR-040: Strip disappeared immediately after closing the last open bag
            # while MerchantFrame was closed — bags are cleanly closed, not an error.
            expected_open_mask = 0
        else:
            stop_reason = f'container_open_error:{exc}'
    finally:
        if close_bags_after and aborted_reason not in ('combat_or_dead', 'interrupted'):
            try:
                if getattr(sc, '_installed', False):
                    if expected_open_mask != 0:
                        ms_end = _read_status_after_bag_close(allow_strip_hide=True)
                        rem_mask = int(ms_end.get('open_bags_mask', 0) or 0)
                        if rem_mask != 0 and not ms_end.get('merchant_shown'):
                            for b in range(5):
                                if rem_mask & (1 << b):
                                    if bag_bar_coords.get(b) and bag_bar_coords[b] != (0, 0):
                                        _toggle_bag_via_bar(runtime, b, bag_bar_coords, budget=2.5)
                                    elif b == 0:
                                        _tap_key_unoccluded(runtime, VK_B)
                                        runtime.sleep(0.20)
                elif toggled_bag_for_probe:
                    _tap_key_unoccluded(runtime, VK_B)
                    runtime.sleep(0.20)
            except Exception:
                pass
        if own_scanner and teardown_scanner:
            sc.teardown()

    try:
        end_st = _read_advancing(runtime)
    except (RuntimeError, ValueError):
        end_st = getattr(runtime, 'latest', None) or {}
    rec['bag_items_after_open'] = int(end_st.get('bag_items', rec['bag_items_before_open']) or 0)
    rec['money_after_open'] = int(end_st.get('money', rec['money_before_open']) or 0)
    rec['final'] = end_st
    rec['elapsed_s'] = round(runtime.clock() - started, 2)

    if aborted_reason in ('combat_or_dead', 'interrupted'):
        rec['result'] = aborted_reason
        rec['status'] = 'aborted'
        rec['stop_reason'] = aborted_reason
    elif rec['containers_opened']:
        rec['result'] = 'opened_containers' if stop_reason is None else 'partial_' + stop_reason
        rec['status'] = 'opened' if stop_reason is None else 'partial'
        rec['stop_reason'] = stop_reason
    elif stop_reason == 'no_free_bag_slots':
        rec['result'] = 'skipped_no_free_slots'
        rec['status'] = 'skipped'
        rec['stop_reason'] = stop_reason
    elif stop_reason == 'no_containers_found':
        rec['result'] = 'no_containers_found'
        rec['status'] = 'none_found'
        rec['stop_reason'] = None
    else:
        rec['result'] = stop_reason or 'no_containers_opened'
        rec['status'] = 'stopped'
        rec['stop_reason'] = stop_reason
    return rec


def _build_town_receipt(action: str, subchecks: list) -> dict:
    """Build a self-contained 3-state receipt matching the ``wowclient.receipts`` schema."""
    normalized = []
    any_required_failed = False
    any_optional_failed = False
    for sc in subchecks:
        entry = dict(
            name=str(sc['name']),
            required=bool(sc.get('required', True)),
            ok=bool(sc.get('ok', False)),
            detail=str(sc.get('detail', '')),
            metrics=dict(sc.get('metrics') or {}),
        )
        normalized.append(entry)
        if not entry['ok']:
            if entry['required']:
                any_required_failed = True
            else:
                any_optional_failed = True
    if any_required_failed:
        status = 'failed'
    elif any_optional_failed:
        status = 'degraded'
    else:
        status = 'ok'
    return dict(
        action=str(action),
        status=status,
        subchecks=normalized,
    )


def _build_vendor_sell_junk_receipt(rec: dict, *, do_repair: bool) -> dict:
    """Construct the 3-state receipt (``open_containers``, ``sell_junk``, ``repair``) for ``vendor_sell_junk``."""
    result = str(rec.get('result') or '')

    # 1. open_containers (required=False)
    summary = rec.get('container_open_summary')
    if not isinstance(summary, dict):
        open_ok = True
        open_detail = 'not_run'
        open_metrics = dict(opened_count=0, attempts=0, skipped_count=0)
    else:
        c_status = str(summary.get('status') or '')
        c_result = str(summary.get('result') or '')
        c_stop = str(summary.get('stop_reason') or '')
        has_container_error = ('container_open_error' in c_stop) or ('container_open_error' in c_result)
        has_loot_not_emptied = (
            ('loot_frame_not_emptied' in c_stop)
            or ('loot_frame_stuck' in c_stop)
            or ('loot_frame_not_emptied' in c_result)
            or any(
                isinstance(s, dict) and s.get('reason') == 'loot_frame_not_emptied'
                for s in (rec.get('container_open_skipped') or ())
            )
        )
        has_scanner_unavail = (
            c_status == 'scanner_unavailable'
            or c_stop == 'scanner_unavailable'
            or c_result.startswith('scanner_')
        )
        has_aborted = (c_status == 'aborted')
        has_hard_stop = (
            c_status in ('stopped', 'partial')
            and (
                has_container_error
                or has_loot_not_emptied
                or c_stop in ('consecutive_open_failures', 'merchant_opened_mid_pass', 'budget_exhausted')
            )
        )
        if has_container_error or has_loot_not_emptied or has_scanner_unavail or has_aborted or has_hard_stop:
            open_ok = False
        elif c_status in ('disabled', 'skipped_merchant_open', 'opened', 'none_found', 'skipped'):
            open_ok = True
        elif c_status == 'partial' and c_stop == 'max_open_containers_reached':
            open_ok = True
        else:
            open_ok = False
        open_detail = c_stop or c_status or c_result or 'unknown'
        open_metrics = dict(
            opened_count=int(summary.get('opened_count', 0) or 0),
            attempts=int(summary.get('attempts', 0) or 0),
            skipped_count=int(summary.get('skipped_count', 0) or 0),
        )

    # 2. sell_junk (required=True)
    sell_ok = result in ('sold_junk', 'no_junk_found')
    sell_metrics = dict(
        sold_count=len(rec.get('sold') or ()),
        failed_slots=len(rec.get('failed_slots') or ()),
        sell_money_delta=int(rec.get('sell_money_delta', 0) or 0),
        sell_bag_delta=int(rec.get('sell_bag_delta', 0) or 0),
    )

    # 3. repair (required=False so failed MerchantRepairAllButton surfaces as status='degraded')
    rep = rec.get('repair')
    mstatus = rec.get('merchant_status') if isinstance(rec.get('merchant_status'), dict) else {}
    if not do_repair:
        rep_ok = True
        rep_detail = 'disabled'
        rep_cost = 0
    elif isinstance(rep, dict):
        rep_cost = int(
            rep['repair_cost']
            if 'repair_cost' in rep and rep['repair_cost'] is not None
            else (mstatus.get('repair_cost', 0) or 0)
        )
        if rep_cost == 0 or rep.get('reason') in ('no_repair_needed', 'merchant_cannot_repair'):
            rep_ok = bool(rep.get('ok', True))
        else:
            rep_ok = bool(rep.get('ok', False))
        rep_detail = str(rep.get('reason') or ('ok' if rep_ok else 'repair_failed'))
    else:
        rep_cost = int(mstatus.get('repair_cost', 0) or 0)
        # If sell_junk itself failed/aborted before repair, repair wasn't reached (keep ok=False
        # unless repair wasn't needed; overall receipt is already 'failed' via sell_junk).
        rep_ok = bool(sell_ok and rep_cost == 0)
        rep_detail = 'not_run'
    rep_metrics = dict(
        repair_cost=rep_cost,
        repair_cost_delta=int(rec.get('repair_cost_delta', 0) or 0),
    )

    return _build_town_receipt(
        'vendor_sell_junk',
        [
            dict(name='open_containers', required=False, ok=open_ok, detail=open_detail, metrics=open_metrics),
            dict(name='sell_junk', required=True, ok=sell_ok, detail=result or 'unknown', metrics=sell_metrics),
            dict(name='repair', required=False, ok=rep_ok, detail=rep_detail, metrics=rep_metrics),
        ],
    )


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
    max_sell_quality=None,
    sell_profile=None,
    scanner=None,
    scanner_mode='builtin_addon',
    open_containers=True,
    max_open_containers=32,
    auto_loot=False,
    lease_type=TimedKey,
):
    """Sell Poor (quality == 0) junk items at a WotLK 3.3.5a merchant, then repair & audit.

    WotLK 3.3.5a has no native `MerchantSellAllJunkButton`, so selling proceeds by:
      0. Before opening the merchant (when `open_containers=True` and `not already_open`),
         auto-opening unlocked loot bags/clams (e.g. Oozing Bag 20768, clams 5523/5524/7973/
         24476) while `MerchantFrame` is closed so their loot is sold in this same pass.
      1. Opening the verified merchant window (unless `already_open=True`).
      2. Scanning bags 0..4 via read-only Lua (`GetItemInfo`, `GetContainerItemQuestInfo`,
         hidden read-only tooltip Soulbound/Quest/Conjured check) — never guessing by color.
      3. Enforcing Python-side `is_sellable_junk_item` protection (defaults to grey-only;
         explicit `max_sell_quality=3` sells unequipped grey/white/green/replaced-blue bag items
         while hard-protecting Hearthstone 6948, Mana Gems, conjured food/water, quest items,
         consumables, equipped items, and Epic+).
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
        sell_profile=(
            sell_profile
            or (
                f'max_sell_quality_{int(max_sell_quality)}'
                if max_sell_quality is not None
                else ('conservative' if int(max_quality) <= 0 else f'max_quality_{int(max_quality)}')
            )
        ),
        containers_opened=[],
        container_open_attempts=0,
        container_open_skipped=[],
        container_open_summary=None,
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
        rec['receipt'] = _build_vendor_sell_junk_receipt(rec, do_repair=do_repair)
        return rec

    sc = scanner or ReadOnlyLuaMerchantScanner(
        runtime,
        scanner_mode=scanner_mode,
        builtin_detect_timeout=2.5,
    )

    # Pre-merchant container-opening pass: MUST happen while MerchantFrame is closed
    # (otherwise right-clicking a bag/clam tries to sell it to the merchant instead of opening).
    if not open_containers:
        rec['container_open_summary'] = dict(
            enabled=False,
            status='disabled',
            opened_count=0,
            attempts=0,
            skipped_count=0,
            stop_reason='disabled',
        )
    elif already_open:
        rec['container_open_summary'] = dict(
            enabled=True,
            status='skipped_merchant_open',
            opened_count=0,
            attempts=0,
            skipped_count=0,
            stop_reason='merchant_already_open',
        )
    else:
        open_budget = min(45.0, max(5.0, (deadline - runtime.clock()) * 0.45))
        open_res = open_bag_loot_containers(
            runtime,
            scanner=sc,
            scanner_mode=scanner_mode,
            auto_loot=auto_loot,
            max_open_containers=max_open_containers,
            max_slot_retries=max_slot_retries,
            budget_s=open_budget,
            protected_item_ids=protected_item_ids,
            close_bags_after=True,
            teardown_scanner=False,
        )
        rec['containers_opened'] = list(open_res.get('containers_opened', ()))
        rec['container_open_attempts'] = int(open_res.get('container_open_attempts', 0) or 0)
        rec['container_open_skipped'] = list(open_res.get('container_open_skipped', ()))
        rec['container_open_summary'] = dict(
            enabled=True,
            result=open_res.get('result'),
            status=open_res.get('status'),
            opened_count=len(rec['containers_opened']),
            attempts=rec['container_open_attempts'],
            skipped_count=len(rec['container_open_skipped']),
            stop_reason=open_res.get('stop_reason'),
            free_slots_before=open_res.get('free_slots_before'),
            bag_items_before_open=open_res.get('bag_items_before_open'),
            bag_items_after_open=open_res.get('bag_items_after_open'),
            money_before_open=open_res.get('money_before_open'),
            money_after_open=open_res.get('money_after_open'),
            elapsed_s=open_res.get('elapsed_s'),
        )
        if open_res.get('result') in ('combat_or_dead', 'interrupted'):
            sc.teardown()
            rec['result'] = open_res['result']
            rec['final'] = open_res.get('final', _read_advancing(runtime))
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            rec['receipt'] = _build_vendor_sell_junk_receipt(rec, do_repair=do_repair)
            return rec
        state = open_res.get('final') or _read_advancing(runtime)

    if not already_open:
        inter = rec['interact'] = interact_with_target_npc(
            runtime,
            npc_name,
            face_heading=face_heading,
            scan_points=scan_points,
            lease_type=lease_type,
        )
        if not inter['ok']:
            sc.teardown()
            rec['result'] = 'interact_' + inter['reason']
            rec['final'] = inter.get('state', runtime.latest)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            rec['receipt'] = _build_vendor_sell_junk_receipt(rec, do_repair=do_repair)
            return rec
        state = inter['state']
        runtime.io.capture(runtime.telemetry.capture, 'sell_merchant_opened.png')

    rec['money_before'] = state.get('money', 0)
    rec['bag_items_before'] = state.get('bag_items', 0)

    aborted_reason = None
    toggled_bag_for_probe = False
    try:
        runtime.phase('town_sell_scan')
        setup_res = sc.setup()
        rec['scanner_mode'] = setup_res.get('mode', 'unknown')
        if not setup_res.get('ok'):
            rec['result'] = 'scanner_' + setup_res.get('reason', 'setup_failed')
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            rec['receipt'] = _build_vendor_sell_junk_receipt(rec, do_repair=do_repair)
            return rec

        mstatus = sc.read_merchant_status()
        rec['merchant_status'] = mstatus
        if not mstatus.get('merchant_shown'):
            rec['result'] = 'merchant_not_open'
            rec['final'] = _read_advancing(runtime)
            rec['elapsed_s'] = round(runtime.clock() - started, 2)
            rec['receipt'] = _build_vendor_sell_junk_receipt(rec, do_repair=do_repair)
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
                    max_sell_quality=max_sell_quality,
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
                    max_sell_quality=max_sell_quality,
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
                rec['repair'] = (
                    dict(rep, repair_cost=int(rep_status.get('repair_cost', 0) or 0))
                    if isinstance(rep, dict)
                    else dict(ok=False, reason='repair_no_response', repair_cost=int(rep_status.get('repair_cost', 0) or 0))
                )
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

    try:
        rec['final'] = _read_advancing(runtime)
    except (RuntimeError, ValueError) as exc:
        rec['final'] = runtime.latest
        rec['final_read_error'] = str(exc)
        aborted_reason = aborted_reason or 'interrupted'
    rec['elapsed_s'] = round(runtime.clock() - started, 2)
    if aborted_reason in ('combat_or_dead', 'interrupted', 'merchant_closed_mid_sell') or (
        isinstance(aborted_reason, str) and aborted_reason.startswith('scanner_error:')
    ):
        rec['result'] = aborted_reason
    elif aborted_reason in ('budget_exhausted', 'max_sales_reached'):
        rec['result'] = 'partial_' + aborted_reason if rec['sold'] else aborted_reason
    elif rec['failed_slots']:
        rec['result'] = 'partial_with_failures' if rec['sold'] else 'sell_failed'
    else:
        rec['result'] = 'sold_junk' if rec['sold'] else 'no_junk_found'
    rec['receipt'] = _build_vendor_sell_junk_receipt(rec, do_repair=do_repair)
    return rec


# ---------------------------------------------------------------------------
# Mailbox Interaction & Batch Gear Equipping Primitives (HR-013)
# ---------------------------------------------------------------------------
# Hard-won invariants from Lv26 Ironforge, Lv33 STV, and Lv40 Stormwind:
#   1. WoW GameObject interaction radius is 5.0 yd -> enforce dist <= 4.0 yd + face mailbox
#      before clicking (at 7.3 yd the envelope cursor turns grey and right-click does nothing).
#   2. Mailboxes are GameObjects (not Units): they NEVER populate UnitName("mouseover") or
#      `cursor_name_hash`. Always click via coordinate-gated `raw_cursor_near_point(raw_pt, tol)`
#      (NEVER `cursor_name_hash`, NEVER `focus_check=lambda _s: True` which skips moving the mouse).
#   3. Opening MailFrame automatically opens the bottom-right Backpack, whose top row physically
#      covers the rightmost `player_guid` pixels of WowProbeLive's telemetry strip -> immediately
#      tap `VK_B` (`require_fresh=False`) to close Backpack without closing MailFrame!
#   4. `select(8, GetInboxHeaderInfo(i))` returns `nil` (not `0`) once attachments are taken ->
#      Lua MUST check `if h and h>0`, never bare `h>0`.
#   5. Batch equipping uses compact helper functions `E()` / `Q(t,l)` + `chunk_size=64` so 16
#      items complete in ~10s (instead of >120s with 220-char `/run` + `chunk_size=10`), explicitly
#      handles dual ring slots (11/12) & dual trinket slots (13/14), confirms BoE popups via BOTH
#      `EquipPendingItem(0)` and `StaticPopup1Button1:Click()`, and verifies worn slots 1..19.

MAILBOX_INTERACT_MAX_YD = 4.0
MAILBOX_MAX_SCREEN_Y = 820
WOW_CHAT_MAX_BYTES = 255
DEFAULT_BATCH_EQUIP_CHUNK_SIZE = 64
VALID_PAPERDOLL_SLOTS = frozenset(range(1, 20))

DEFAULT_MAILBOX_SCAN_POINTS = (
    (960, 440),
    (960, 480),
    (920, 450),
    (1000, 450),
    (960, 400),
    (960, 520),
)


@dataclass(frozen=True)
class MailboxSpec:
    """Reusable specification for a town Mailbox GameObject."""
    key: str
    world_xy: tuple
    stand_world_xy: tuple
    zone_hash: int = 0
    scan_points: tuple = DEFAULT_MAILBOX_SCAN_POINTS
    max_interact_yd: float = MAILBOX_INTERACT_MAX_YD
    description: str = ''


MAILBOX_PROFILES = {
    'goldshire': MailboxSpec(
        key='goldshire',
        world_xy=(-9456.0, 45.8),
        stand_world_xy=(-9457.95, 46.46),
        zone_hash=HASH_ZONE_ELWYNN_FOREST,
        scan_points=((960, 480), (960, 440), (920, 460), (1000, 460), (960, 520), (880, 480), (1040, 480)),
        max_interact_yd=MAILBOX_INTERACT_MAX_YD,
        description="Goldshire Lion's Pride Inn front door mailbox",
    ),
    'stormwind_mage_quarter': MailboxSpec(
        key='stormwind_mage_quarter',
        world_xy=(-9003.50, 860.55),
        stand_world_xy=(-9001.20, 859.80),
        zone_hash=HASH_ZONE_STORMWIND,
        scan_points=((960, 440), (960, 480), (920, 450), (1000, 450), (960, 400)),
        max_interact_yd=MAILBOX_INTERACT_MAX_YD,
        description='Stormwind Mage Quarter courtyard mailbox below Wizard Sanctum ramp',
    ),
    'gadgetzan': MailboxSpec(
        key='gadgetzan',
        world_xy=(-7154.40, -3829.52),
        stand_world_xy=(-7156.00, -3829.50),
        zone_hash=HASH_ZONE_TANARIS,
        scan_points=DEFAULT_MAILBOX_SCAN_POINTS,
        max_interact_yd=MAILBOX_INTERACT_MAX_YD,
        description='Gadgetzan mailbox outside the inn door',
    ),
    'theramore': MailboxSpec(
        key='theramore',
        world_xy=(-3618.42, -4437.94),
        stand_world_xy=(-3616.0, -4437.5),
        zone_hash=HASH_ZONE_DUSTWALLOW,
        scan_points=(
            (1080, 680),
            (1070, 740),
            (1050, 630),
            (1020, 660),
            (960, 640),
            (960, 720),
            (960, 560),
            (960, 480),
            (960, 440),
            (920, 460),
            (1000, 460),
        ),
        max_interact_yd=MAILBOX_INTERACT_MAX_YD,
        description='Theramore Inn front-door mailbox (acore_world.gameobject guid=7555 entry=142095)',
    ),
    'ironforge': MailboxSpec(
        key='ironforge',
        world_xy=(-4913.89, -978.12),
        stand_world_xy=(-4913.89, -978.12),
        zone_hash=HASH_ZONE_IRONFORGE,
        scan_points=(
            (995, 430),
            (995, 400),
            (995, 460),
            (980, 420),
            (1010, 420),
            (990, 380),
            (1000, 440),
            (960, 440),
            (960, 480),
            (960, 540),
        ),
        max_interact_yd=6.0,
        description='Ironforge Great Forge / Bank entrance mailbox (live registered 2027-01-02)',
    ),
}


def register_mailbox_profile(spec):
    """Register or override a named `MailboxSpec`."""
    if not isinstance(spec, MailboxSpec):
        raise TypeError('spec must be a MailboxSpec')
    MAILBOX_PROFILES[spec.key.lower()] = spec
    return spec


def get_mailbox_profile(key):
    """Lookup a registered `MailboxSpec` by key (case-insensitive)."""
    k = str(key or '').strip().lower()
    if k not in MAILBOX_PROFILES:
        raise KeyError(f'unknown mailbox profile: {key!r} (available: {sorted(MAILBOX_PROFILES)})')
    return MAILBOX_PROFILES[k]


def list_mailbox_profiles():
    """Return sorted keys of all registered mailbox profiles."""
    return sorted(MAILBOX_PROFILES)


def _tap_key_unoccluded(runtime, vk, hold_s=0.06):
    """Press & release `vk` even when an open UI panel (e.g. Backpack) occludes the telemetry strip."""
    if hasattr(runtime, 'tap_key'):
        try:
            runtime.tap_key(vk, duration=hold_s, require_fresh=False)
            return
        except TypeError:
            try:
                runtime.tap_key(vk, require_fresh=False)
                return
            except TypeError:
                pass
    try:
        runtime.send_key(vk, True, require_fresh=False)
        runtime.sleep(hold_s)
        runtime.send_key(vk, False, require_fresh=False)
    except TypeError:
        runtime.send_key(vk, True)
        runtime.sleep(hold_s)
        runtime.send_key(vk, False)


def _is_strip_occlusion_error(exc):
    msg = str(exc or '').lower()
    if any(k in msg for k in ('unexpected player identity', 'capture interrupted', 'telemetry')):
        return True
    cause = getattr(exc, '__cause__', None)
    if cause is not None and cause is not exc:
        return _is_strip_occlusion_error(cause)
    return False


def ensure_telemetry_unoccluded_after_mailbox(runtime, *, max_b_taps=2, settle_s=0.30):
    """Close auto-opened Backpack via `VK_B` (keeping `MailFrame` open) so `player_guid` stays readable.

    Opening a WoW 3.3.5a mailbox automatically opens Backpack in the lower-right corner,
    covering the rightmost pixels of the telemetry strip (`player_guid`). Pressing `VK_B`
    closes Backpack without closing `MailFrame`. If the mailbox did not actually open,
    the first `VK_B` tap opens Backpack and triggers a strip read error; tapping `VK_B`
    a second time closes it again and restores telemetry.
    """
    taps = 0
    last_err = None
    for attempt in range(max(1, int(max_b_taps))):
        _tap_key_unoccluded(runtime, VK_B)
        taps += 1
        runtime.sleep(settle_s)
        try:
            st = _read_advancing(runtime)
            return dict(ok=True, taps=taps, recovered=(attempt > 0), state=st, error=None)
        except RuntimeError as exc:
            last_err = str(exc)
            if not _is_strip_occlusion_error(exc):
                raise
    return dict(ok=False, taps=taps, recovered=False, state=None, error=last_err)


def _escape_lua_single_quoted(text):
    return str(text).replace('\\', '\\\\').replace("'", "\\'")


def build_mailbox_loot_lua(*, subject_filter=None):
    """Build a nil-safe WoW 3.3.5a `/run` command that loots 1 matching mail attachment.

    Guards:
      - Prefixes `CloseAllBags()` so Backpack never re-occludes the telemetry strip.
      - Uses `if h and h>0` (NEVER bare `h>0`, since `select(8, GetInboxHeaderInfo(i))`
        returns `nil` after an attachment is looted).
      - Uses plain substring matching `s:find('...',1,true)` when `subject_filter` is set.
      - Strictly enforces WoW 3.3.5a's 255-byte chat command limit.
    """
    filter_clause = ''
    if subject_filter is not None:
        if isinstance(subject_filter, str):
            terms = [subject_filter] if subject_filter else []
        else:
            terms = [str(t) for t in subject_filter if t]
        if terms:
            checks = [f"s:find('{_escape_lua_single_quoted(t)}',1,true)" for t in terms]
            if len(checks) == 1:
                filter_clause = f' and s and {checks[0]}'
            else:
                filter_clause = f" and s and ({' or '.join(checks)})"

    cmd = (
        "/run CloseAllBags()if MailFrame and MailFrame:IsShown()then "
        "for i=1,GetInboxNumItems()do "
        "local _,_,_,s,_,_,_,h=GetInboxHeaderInfo(i)"
        f"if h and h>0{filter_clause} then AutoLootMailItem(i)break end "
        "end end"
    )
    if len(cmd.encode('utf-8')) > WOW_CHAT_MAX_BYTES:
        raise ValueError(f'mailbox loot Lua exceeds {WOW_CHAT_MAX_BYTES} bytes ({len(cmd)})')
    return cmd


def normalize_equip_plan(items, *, explicit_slots=None):
    """Normalize equip item specs into `[(item_id, slot_or_None), ...]` with slot validation.

    Accepts:
      - `items`: iterable of `int` item_id, `(item_id, slot_id)` pairs, or dicts
        `{'item_id': ..., 'slot': ...}`.
      - `explicit_slots`: optional `dict[int, int]` or iterable of `(item_id, slot_id)`
        pairs (useful for dual ring slots `11/12`, dual trinket slots `13/14`, or
        explicit weapon slots `16/17/18`).

    Rejects invalid paperdoll slot IDs (outside `1..19`) and duplicate explicit slot
    assignments so two rings/trinkets can never overwrite the same slot.
    """
    slot_map = {}
    if explicit_slots is not None:
        pairs = explicit_slots.items() if isinstance(explicit_slots, dict) else explicit_slots
        for raw_iid, raw_slot in pairs:
            iid = int(raw_iid)
            slot = int(raw_slot)
            if iid <= 0:
                raise ValueError(f'invalid item_id: {raw_iid!r}')
            if slot not in VALID_PAPERDOLL_SLOTS:
                raise ValueError(f'invalid WoW 3.3.5a paperdoll slot {slot!r} (must be in 1..19)')
            slot_map[iid] = slot

    plan = []
    seen_ids = set()
    used_slots = {}
    for entry in (items or ()):
        if isinstance(entry, dict):
            iid = int(entry['item_id'])
            slot = entry.get('slot')
            slot = int(slot) if slot is not None else slot_map.get(iid)
        elif isinstance(entry, (tuple, list)):
            if len(entry) != 2:
                raise ValueError(f'equip tuple must be (item_id, slot): {entry!r}')
            iid = int(entry[0])
            slot = int(entry[1]) if entry[1] is not None else slot_map.get(iid)
        else:
            iid = int(entry)
            slot = slot_map.get(iid)
        if iid <= 0:
            raise ValueError(f'invalid item_id: {entry!r}')
        if slot is not None:
            if slot not in VALID_PAPERDOLL_SLOTS:
                raise ValueError(f'invalid WoW 3.3.5a paperdoll slot {slot!r} (must be in 1..19)')
            if slot in used_slots and used_slots[slot] != iid:
                raise ValueError(
                    f'duplicate explicit paperdoll slot {slot}: items {used_slots[slot]} and {iid}'
                )
            used_slots[slot] = iid
        plan.append((iid, slot))
        seen_ids.add(iid)

    for iid, slot in slot_map.items():
        if iid not in seen_ids:
            if slot in used_slots and used_slots[slot] != iid:
                raise ValueError(
                    f'duplicate explicit paperdoll slot {slot}: items {used_slots[slot]} and {iid}'
                )
            used_slots[slot] = iid
            plan.append((iid, slot))
            seen_ids.add(iid)

    return plan


def build_batch_equip_commands(items, *, explicit_slots=None, include_verify=True, close_ui_first=True):
    """Build compact WoW 3.3.5a `/run` commands for fast, BoE-safe batch equipping.

    Defines two short session helpers (`E()` for BoE confirmation via both
    `EquipPendingItem(0)` and `StaticPopup1Button1:Click()`, and `Q(t,l)` for bag
    lookup + `EquipCursorItem(l)` / `AutoEquipCursorItem()`), then emits ultra-short
    12–16 char `/run Q(...)` invocations so 16 items finish in ~10s at `chunk_size=64`.
    Every emitted command is verified to be strictly `<= 255` UTF-8 bytes.
    """
    plan = normalize_equip_plan(items, explicit_slots=explicit_slots)
    if not plan:
        return []

    cmds = []
    if close_ui_first:
        cmds.append('/run CloseMail()CloseAllBags()')
    cmds.append(
        '/run function E()EquipPendingItem(0)local p=StaticPopup1Button1 '
        'if p and p:IsVisible()then p:Click()end end'
    )
    cmds.append(
        '/run function Q(t,l)for b=0,4 do for s=1,GetContainerNumSlots(b)do '
        'if GetContainerItemID(b,s)==t then PickupContainerItem(b,s)'
        'if l then EquipCursorItem(l)else AutoEquipCursorItem()end E()return end end end end'
    )
    for iid, slot in plan:
        if slot is None:
            cmds.append(f'/run Q({iid})')
        else:
            cmds.append(f'/run Q({iid},{slot})')
    cmds.append('/run E()CloseAllBags()')

    if include_verify:
        all_ids = [str(iid) for iid, _ in plan]
        # Chunk verification lists so each `/run` stays safely below 255 bytes.
        chunk = []
        prefix = '/run local s,n={'
        suffix = '},0 for i=1,19 do local x=GetInventoryItemID("player",i)for _,v in ipairs(s)do if x==v then n=n+1 end end end print("EQUIPPED="..n.."/"..#s)'
        max_body = WOW_CHAT_MAX_BYTES - len(prefix) - len(suffix)
        for id_str in all_ids:
            candidate = ','.join(chunk + [id_str])
            if chunk and len(candidate) > max_body:
                cmds.append(prefix + ','.join(chunk) + suffix)
                chunk = [id_str]
            else:
                chunk.append(id_str)
        if chunk:
            cmds.append(prefix + ','.join(chunk) + suffix)

    for cmd in cmds:
        if len(cmd.encode('utf-8')) > WOW_CHAT_MAX_BYTES:
            raise ValueError(f'equip command exceeds {WOW_CHAT_MAX_BYTES} bytes: {len(cmd)}')
    return cmds


def interact_with_mailbox(
    runtime,
    *,
    mailbox=None,
    spec=None,
    mailbox_world_xy=None,
    world_xy_fn=None,
    stand_norm_xy=None,
    xy_ratio=1.0,
    zone_hash=None,
    max_interact_yd=MAILBOX_INTERACT_MAX_YD,
    face_tolerance=0.12,
    scan_points=None,
    cursor_tolerance=12.0,
    click_settle_s=0.80,
    close_backpack_after_click=True,
    verify_open_fn=None,
    walk_fn=None,
    turn_fn=None,
    nav3d=None,
    budget_s=25.0,
    lease_type=TimedKey,
):
    """Safely approach, face, coordinate-click, and de-occlude a Mailbox GameObject.

    Built-in guards:
      a) Distance guard: enforces `dist <= max_interact_yd` (default 4.0 yd, inside WoW's
         5.0 yd GameObject interaction radius). Approaches via `walk_fn` / `stand_norm_xy`
         if too far, and hard-rejects (`mailbox_out_of_range`) if still out of range.
      b) Facing guard: faces `mailbox_world_xy` before clicking when world coordinates are known.
      c) GameObject coordinate-gated click: NEVER uses `cursor_name_hash` (GameObjects do not
         populate `UnitName("mouseover")`) and NEVER uses `focus_check=lambda _s: True`
         (which short-circuits mouse movement). Uses `raw_cursor_near_point(raw_pt, tol)` and
         rejects scan points in the telemetry strip band (`sy > 600`).
      d) Anti-occlusion guard: immediately taps `VK_B` (`require_fresh=False`) after clicking
         to close the auto-opened Backpack without closing `MailFrame`, verifying `player_guid`
         stays readable on an advancing frame.
    """
    runtime.phase('town_mailbox')
    started = runtime.clock()
    deadline = started + float(budget_s)

    if spec is None and mailbox is not None:
        spec = get_mailbox_profile(mailbox)
    if spec is not None:
        if mailbox_world_xy is None:
            mailbox_world_xy = spec.world_xy
        if zone_hash is None and spec.zone_hash:
            zone_hash = spec.zone_hash
        if scan_points is None:
            scan_points = spec.scan_points
        if max_interact_yd == MAILBOX_INTERACT_MAX_YD:
            max_interact_yd = spec.max_interact_yd
    if scan_points is None:
        scan_points = DEFAULT_MAILBOX_SCAN_POINTS

    safe_points = [(int(sx), int(sy)) for sx, sy in scan_points if int(sy) <= MAILBOX_MAX_SCREEN_Y]
    if not safe_points:
        return dict(ok=False, reason='no_safe_scan_points', attempts=[])

    # Recover from any pre-existing strip occlusion or open chat/menu before starting.
    try:
        state = _read_advancing(runtime)
    except RuntimeError as exc:
        if _is_strip_occlusion_error(exc):
            rec_pre = ensure_telemetry_unoccluded_after_mailbox(runtime, max_b_taps=2)
            if not rec_pre['ok']:
                return dict(ok=False, reason='telemetry_occluded_before_mailbox', error=rec_pre['error'], attempts=[])
            state = rec_pre['state']
        else:
            raise

    if state.get('dead') or state.get('combat') or state.get('game_menu'):
        return dict(ok=False, reason='unsafe_state', state=state, attempts=[])
    if state.get('chat_open'):
        _tap_key_unoccluded(runtime, VK_ESCAPE)
        runtime.sleep(0.25)
        state = _read_advancing(runtime)

    def _safe_move(s):
        if not (runtime.running and runtime.clock() < deadline):
            return False
        if zone_hash and s.get('zone_hash') != zone_hash:
            return False
        return not any(s.get(k) for k in ('combat', 'dead', 'chat_open', 'game_menu'))

    dist_yd = None
    walk_report = None
    facing_report = None
    if mailbox_world_xy is not None and world_xy_fn is not None:
        cur_w = world_xy_fn(state)
        dist_yd = math.dist(cur_w, mailbox_world_xy)
        if dist_yd > float(max_interact_yd):
            if walk_fn is not None:
                walk_report = walk_fn(runtime, state)
                state = _read_advancing(runtime)
                cur_w = world_xy_fn(state)
                dist_yd = math.dist(cur_w, mailbox_world_xy)
            elif stand_norm_xy is not None:
                eff_mb_zh = zone_hash or state.get('zone_hash')
                eff_mb_nav3d = build_town_nav3d(zone_hash=eff_mb_zh, nav3d=nav3d)
                wres = walk_to_waypoint(
                    stand_norm_xy,
                    state,
                    read=lambda: _read_advancing(runtime),
                    send=runtime.send_key,
                    allowed=_safe_move,
                    xy_ratio=xy_ratio,
                    detour_strafe=False,
                    nav3d=eff_mb_nav3d,
                    zone_hash=eff_mb_zh,
                    max_step_s=0.35,
                    arrival_radius=0.0007,
                    timeout=min(12.0, max(2.0, deadline - runtime.clock())),
                    lease_type=lease_type,
                    clock=runtime.clock,
                    sleep=runtime.sleep,
                )
                walk_report = dict(reached=wres.reached, reason=wres.reason)
                state = _read_advancing(runtime)
                cur_w = world_xy_fn(state)
                dist_yd = math.dist(cur_w, mailbox_world_xy)

        if dist_yd > float(max_interact_yd):
            return dict(
                ok=False,
                reason='mailbox_out_of_range',
                dist_yd=round(dist_yd, 2),
                max_interact_yd=float(max_interact_yd),
                walk=walk_report,
                state=state,
                attempts=[],
            )

        target_heading = math.atan2(
            mailbox_world_xy[1] - cur_w[1],
            mailbox_world_xy[0] - cur_w[0],
        ) % math.tau
        cur_facing = float(state.get('facing', 0.0))
        if abs(math.remainder(cur_facing - target_heading, math.tau)) > float(face_tolerance):
            if turn_fn is not None:
                turn_fn(target_heading, state)
            else:
                turn_to(
                    target_heading,
                    state,
                    read=lambda: _read_advancing(runtime),
                    send=runtime.send_key,
                    allowed=_safe_move,
                    tolerance=min(0.06, float(face_tolerance)),
                    lease_type=lease_type,
                    clock=runtime.clock,
                )
            state = _read_advancing(runtime)
        facing_report = dict(
            target_heading=round(target_heading, 4),
            facing=round(float(state.get('facing', 0.0)), 4),
        )

    attempts = []
    for sx, sy in safe_points:
        if not runtime.running or runtime.clock() >= deadline:
            break
        raw_pt = screen_to_raw_ui(sx, sy)
        click_res = aim_and_click(
            raw_pt,
            read=lambda: _read_advancing(runtime),
            move_rel=runtime.move_mouse_rel,
            click=lambda: runtime.click_mouse('right', hold_s=0.08),
            active=_active_ui(runtime),
            focus_check=raw_cursor_near_point(raw_pt, cursor_tolerance),
            tolerance=min(float(cursor_tolerance), 10.0),
            max_steps=40,
            budget=min(4.0, max(1.0, deadline - runtime.clock())),
            strip_nudge=_strip_nudge(runtime),
            clock=runtime.clock,
            sleep=runtime.sleep,
        )
        attempt_rec = dict(
            screen_pt=[sx, sy],
            raw_pt=list(raw_pt),
            click_ok=bool(click_res.ok),
            click_reason=click_res.reason,
            steps=click_res.steps,
        )
        if not click_res.ok:
            attempts.append(attempt_rec)
            continue

        runtime.sleep(click_settle_s)
        if close_backpack_after_click:
            unocc = ensure_telemetry_unoccluded_after_mailbox(runtime, max_b_taps=2)
            attempt_rec['unoccluded'] = unocc['ok']
            attempt_rec['b_taps'] = unocc['taps']
            if not unocc['ok']:
                attempt_rec['error'] = unocc['error']
                attempts.append(attempt_rec)
                return dict(
                    ok=False,
                    reason='telemetry_occluded_after_mailbox_click',
                    dist_yd=round(dist_yd, 2) if dist_yd is not None else None,
                    walk=walk_report,
                    facing=facing_report,
                    attempts=attempts,
                )
            state = unocc['state']
        else:
            state = _read_advancing(runtime)

        if verify_open_fn is None:
            attempts.append(attempt_rec)
            return dict(
                ok=True,
                reason='mailbox_clicked',
                dist_yd=round(dist_yd, 2) if dist_yd is not None else None,
                walk=walk_report,
                facing=facing_report,
                clicked_point=[sx, sy],
                attempts=attempts,
                state=state,
            )

        v_res = verify_open_fn(state)
        v_ok = bool(v_res.get('ok')) if isinstance(v_res, dict) else bool(v_res)
        attempt_rec['verify_ok'] = v_ok
        if isinstance(v_res, dict):
            attempt_rec['verify'] = v_res
        attempts.append(attempt_rec)
        if v_ok:
            return dict(
                ok=True,
                reason='mailbox_opened_and_verified',
                dist_yd=round(dist_yd, 2) if dist_yd is not None else None,
                walk=walk_report,
                facing=facing_report,
                clicked_point=[sx, sy],
                verify_result=v_res,
                attempts=attempts,
                state=v_res.get('state', state) if isinstance(v_res, dict) else state,
            )

    return dict(
        ok=False,
        reason='mailbox_not_opened',
        dist_yd=round(dist_yd, 2) if dist_yd is not None else None,
        walk=walk_report,
        facing=facing_report,
        attempts=attempts,
        state=state,
    )


def loot_mailbox_attachments(
    runtime,
    *,
    subject_filter=None,
    max_passes=6,
    expected_item_count=None,
    chunk_size=DEFAULT_BATCH_EQUIP_CHUNK_SIZE,
    settle_s=2.0,
    close_mail_after=True,
    budget_s=35.0,
):
    """Loot attachments across one or more inbox mails using nil-safe Lua (`h and h>0`).

    Stops early once `expected_item_count` items have entered bags, or when a pass yields
    zero additional `bag_items` after looting. Always prefixes `CloseAllBags()` inside the
    Lua command and optionally closes `MailFrame` afterward.
    """
    runtime.phase('town_mail_loot')
    started = runtime.clock()
    deadline = started + float(budget_s)

    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat') or state.get('game_menu'):
        return dict(ok=False, reason='unsafe_state', items_looted=0, passes=[], state=state)

    bags_before = int(state.get('bag_items', 0) or 0)
    prev_bags = bags_before
    loot_cmd = build_mailbox_loot_lua(subject_filter=subject_filter)
    passes = []

    for pass_idx in range(1, max(1, int(max_passes)) + 1):
        if not runtime.running or runtime.clock() >= deadline:
            break
        send_res = send_chat_command(
            runtime,
            loot_cmd,
            wait_after_s=0.40,
            chunk_size=max(10, int(chunk_size)),
        )
        if not send_res.get('ok'):
            passes.append(dict(pass_idx=pass_idx, send_ok=False, reason=send_res.get('reason'), gained=0))
            return dict(
                ok=False,
                reason='mail_loot_chat_failed',
                bags_before=bags_before,
                bags_after=prev_bags,
                items_looted=max(0, prev_bags - bags_before),
                passes=passes,
                loot_command=loot_cmd,
                state=send_res.get('state', state),
            )
        runtime.sleep(settle_s)
        state = _read_advancing(runtime)
        bags_now = int(state.get('bag_items', prev_bags) or 0)
        gained = bags_now - prev_bags
        passes.append(dict(pass_idx=pass_idx, send_ok=True, bags_now=bags_now, gained=gained))
        prev_bags = bags_now
        total_looted = max(0, prev_bags - bags_before)
        if expected_item_count is not None and total_looted >= int(expected_item_count):
            break
        if gained <= 0:
            break

    if close_mail_after and runtime.running and runtime.clock() < deadline:
        send_chat_command(
            runtime,
            '/run CloseMail()CloseAllBags()',
            wait_after_s=0.25,
            chunk_size=max(10, int(chunk_size)),
        )
        state = _read_advancing(runtime)

    total_looted = max(0, prev_bags - bags_before)
    if expected_item_count is not None:
        ok = total_looted >= int(expected_item_count)
        reason = 'looted_expected_items' if ok else ('looted_partial' if total_looted > 0 else 'no_mail_items_looted')
    else:
        ok = total_looted > 0
        reason = 'looted_mail_items' if ok else 'no_mail_items_looted'

    return dict(
        ok=ok,
        reason=reason,
        bags_before=bags_before,
        bags_after=prev_bags,
        items_looted=total_looted,
        passes=passes,
        loot_command=loot_cmd,
        elapsed_s=round(runtime.clock() - started, 2),
        state=state,
    )


def batch_equip_items(
    runtime,
    items,
    *,
    explicit_slots=None,
    chunk_size=DEFAULT_BATCH_EQUIP_CHUNK_SIZE,
    wait_per_item_s=0.22,
    settle_s=0.55,
    verify_equipped=True,
    close_ui_first=True,
    budget_s=45.0,
):
    """Equip a batch of gear items rapidly using short Lua helpers (`Q`/`E`) + `chunk_size=64`.

    Explicitly supports dual ring slots (`11`/`12`), dual trinket slots (`13`/`14`),
    BoE confirmation (`EquipPendingItem(0)` + `StaticPopup1Button1:Click()`), and
    post-equip worn-slot verification across paperdoll slots `1..19`.
    """
    runtime.phase('town_batch_equip')
    started = runtime.clock()
    deadline = started + float(budget_s)

    plan = normalize_equip_plan(items, explicit_slots=explicit_slots)
    if not plan:
        return dict(ok=True, reason='no_items_requested', total_items=0, commands_sent=0)

    state = _read_advancing(runtime)
    if state.get('dead') or state.get('combat') or state.get('game_menu'):
        return dict(ok=False, reason='unsafe_state', total_items=len(plan), commands_sent=0, state=state)

    before = dict(
        hp=state.get('health'),
        max_hp=state.get('max_health'),
        mp=state.get('power'),
        bags=state.get('bag_items'),
        level=state.get('level'),
    )
    cmds = build_batch_equip_commands(
        plan,
        include_verify=verify_equipped,
        close_ui_first=close_ui_first,
    )
    sent = 0
    failed = []
    eff_chunk = max(10, int(chunk_size))
    for cmd in cmds:
        if not runtime.running or runtime.clock() >= deadline:
            failed.append(dict(cmd=cmd, reason='budget_or_stopped'))
            break
        res = send_chat_command(
            runtime,
            cmd,
            wait_after_s=wait_per_item_s,
            chunk_size=eff_chunk,
        )
        if not res.get('ok'):
            failed.append(dict(cmd=cmd, reason=res.get('reason')))
            if res.get('reason') in ('unsafe_for_chat', 'interrupted_by_combat', 'interrupted'):
                break
        else:
            sent += 1

    if settle_s > 0 and runtime.running:
        runtime.sleep(settle_s)
    after_state = _read_advancing(runtime)
    after = dict(
        hp=after_state.get('health'),
        max_hp=after_state.get('max_health'),
        mp=after_state.get('power'),
        bags=after_state.get('bag_items'),
        level=after_state.get('level'),
    )
    ok = len(failed) == 0 and sent == len(cmds)
    return dict(
        ok=ok,
        reason='batch_equipped' if ok else 'batch_equip_incomplete',
        total_items=len(plan),
        auto_equip_ids=[iid for iid, slot in plan if slot is None],
        explicit_slot_items=[(iid, slot) for iid, slot in plan if slot is not None],
        commands_planned=len(cmds),
        commands_sent=sent,
        failed_commands=failed,
        chunk_size=eff_chunk,
        before=before,
        after=after,
        elapsed_s=round(runtime.clock() - started, 2),
        state=after_state,
    )


def loot_mail_and_equip_items(
    runtime,
    items,
    *,
    explicit_slots=None,
    mailbox=None,
    spec=None,
    mailbox_world_xy=None,
    world_xy_fn=None,
    stand_norm_xy=None,
    xy_ratio=1.0,
    zone_hash=None,
    max_interact_yd=MAILBOX_INTERACT_MAX_YD,
    scan_points=None,
    subject_filter=None,
    expected_mail_items=None,
    max_mail_passes=6,
    chunk_size=DEFAULT_BATCH_EQUIP_CHUNK_SIZE,
    verify_equipped=True,
    walk_fn=None,
    turn_fn=None,
    budget_s=65.0,
    lease_type=TimedKey,
):
    """One-call reusable workflow: approach/open mailbox (de-occluded) -> loot all matching mail -> batch equip.

    Combines `interact_with_mailbox`, `loot_mailbox_attachments`, and `batch_equip_items`.
    If a scan point misses the mailbox (`items_looted == 0`), automatically advances to the
    next candidate scan point until attachments enter bags, then closes mail/bags and equips
    all items rapidly with BoE confirmation and explicit dual-slot handling.
    """
    started = runtime.clock()
    deadline = started + float(budget_s)
    loot_holder = {}

    def _verify_and_loot(_st):
        lres = loot_mailbox_attachments(
            runtime,
            subject_filter=subject_filter,
            max_passes=max_mail_passes,
            expected_item_count=expected_mail_items,
            chunk_size=chunk_size,
            close_mail_after=False,
            budget_s=max(6.0, min(25.0, deadline - runtime.clock())),
        )
        loot_holder['last'] = lres
        return lres

    mb_res = interact_with_mailbox(
        runtime,
        mailbox=mailbox,
        spec=spec,
        mailbox_world_xy=mailbox_world_xy,
        world_xy_fn=world_xy_fn,
        stand_norm_xy=stand_norm_xy,
        xy_ratio=xy_ratio,
        zone_hash=zone_hash,
        max_interact_yd=max_interact_yd,
        scan_points=scan_points,
        close_backpack_after_click=True,
        verify_open_fn=_verify_and_loot,
        walk_fn=walk_fn,
        turn_fn=turn_fn,
        budget_s=max(10.0, min(30.0, deadline - runtime.clock())),
        lease_type=lease_type,
    )
    loot_res = loot_holder.get('last')
    if not mb_res.get('ok'):
        return dict(
            ok=False,
            reason=mb_res.get('reason', 'mailbox_failed'),
            mailbox=mb_res,
            loot=loot_res,
            equip=None,
            elapsed_s=round(runtime.clock() - started, 2),
        )

    equip_res = batch_equip_items(
        runtime,
        items,
        explicit_slots=explicit_slots,
        chunk_size=chunk_size,
        verify_equipped=verify_equipped,
        close_ui_first=True,
        budget_s=max(10.0, deadline - runtime.clock()),
    )
    ok = bool(mb_res.get('ok')) and bool(equip_res.get('ok'))
    return dict(
        ok=ok,
        reason='looted_and_equipped' if ok else equip_res.get('reason', 'equip_failed'),
        mailbox=mb_res,
        loot=loot_res,
        equip=equip_res,
        elapsed_s=round(runtime.clock() - started, 2),
    )


def _click_raw_ui_widget_zero_chat(runtime, raw_xy, widget_name, *, button='left', budget=4.0):
    """Click a `WowProbeTown.lua` raw UI coordinate zero-chat via relative cursor servo.

    Tries `click_named_button(..., coord_space='raw')` when `widget_name` looks like a
    real WoW frame name; falls back to coordinate-gated `aim_and_click` with
    `raw_cursor_near_point` when clicking bag slots (right-click) or child textures.
    """
    rx, ry = float(raw_xy[0]), float(raw_xy[1])
    if rx <= 0.0 and ry <= 0.0:
        return dict(ok=False, reason='invalid_raw_xy')
    wname = str(widget_name or '')
    is_real_widget = bool(
        wname
        and not wname.startswith('Bag')
        and not wname.startswith('PaperDollSlot')
    )
    if button == 'left' and is_real_widget:
        res = click_named_button(
            runtime,
            (rx, ry),
            wname,
            button='left',
            coord_space='raw',
            budget=min(float(budget), 3.2),
            tolerance=5.0,
        )
        if res.get('ok'):
            return res
        st = res.get('state') or {}
        if st.get('dead') or st.get('combat'):
            return res
    click_res = aim_and_click(
        (rx, ry),
        read=lambda: _read_advancing(runtime),
        move_rel=runtime.move_mouse_rel,
        click=lambda: runtime.click_mouse(button, hold_s=0.06),
        active=_active_ui(runtime),
        focus_check=raw_cursor_near_point((rx, ry), 6.0),
        tolerance=6.0,
        max_steps=36,
        budget=float(budget),
        strip_nudge=_strip_nudge(runtime),
        clock=runtime.clock,
        sleep=runtime.sleep,
    )
    return dict(
        ok=bool(click_res.ok),
        reason=click_res.reason,
        widget_name=wname,
        target_raw=[rx, ry],
        steps=click_res.steps,
        clicked=click_res.clicked,
        state=click_res.state,
    )


def _make_zero_chat_bag_toggler(runtime, eq_scanner, *, equip_probe=None, deadline_fn=None):
    """Create a reusable zero-chat `toggle_bag_fn(bag_idx)` for bags 0..4.

    Strategy (100% compatible with `WOWCLIENT_NO_CHAT_TYPING=1`):
      1. Lazily populates `bag_bar_cache` via `eq_scanner.setup()` + `read_bag_bar_coords()`
         (which passively reads `WowProbeTown.lua` `KIND_BAG_BAR (3)` without chat commands).
      2. If `bag_bar_cache` has a valid coordinate for `bag_idx` and we are not closing a
         `Shift+B` all-bags session, toggles that exact bag via `_toggle_bag_via_bar`.
      3. When `bag_bar_cache` is unavailable or bar-click fails:
         - For `bag_idx == 0`: falls back to tapping `VK_B` (Backpack toggle).
         - For `bag_idx in 1..4` (or closing an active `Shift+B` session): falls back to
           `CHORD_OPEN_ALL_BAGS` (`Shift+B`, WoW 3.3.5a default `OPENALLBAGS` binding),
           checking `open_bags_mask` via `equip_probe` when available so a pre-opened bag
           never inverts open/close polarity and cleanup leaves zero bags open on screen.
    """
    bag_bar_cache = {}
    state = {'shift_b_open_active': False}

    def _rem_budget(default_s=4.0):
        if callable(deadline_fn):
            return min(float(default_s), max(0.8, float(deadline_fn()) - runtime.clock()))
        return float(default_s)

    def _read_open_mask():
        if equip_probe is None:
            return None
        try:
            st = equip_probe.read_status(timeout_s=1.2)
            if isinstance(st, dict) and 'open_bags_mask' in st:
                return int(st.get('open_bags_mask', 0) or 0)
        except Exception:
            pass
        return None

    def _toggle_bag(bag_idx):
        b = int(bag_idx)
        # If an earlier call opened all bags via Shift+B fallback, close all bags cleanly via Shift+B.
        if state['shift_b_open_active']:
            _tap_key_unoccluded(runtime, CHORD_OPEN_ALL_BAGS)
            runtime.sleep(0.30)
            mask = _read_open_mask()
            if mask is not None and mask != 0:
                _tap_key_unoccluded(runtime, CHORD_OPEN_ALL_BAGS)
                runtime.sleep(0.28)
                mask = _read_open_mask()
            state['shift_b_open_active'] = False
            return dict(
                ok=True,
                reason='shift_b_all_bags_closed',
                bag=b,
                opened_all_bags=False,
                open_bags_mask=(0 if mask is None else mask),
            )

        if not bag_bar_cache and eq_scanner is not None:
            try:
                setup_res = eq_scanner.setup()
                if setup_res.get('ok'):
                    coords = eq_scanner.read_bag_bar_coords()
                    if isinstance(coords, dict):
                        bag_bar_cache.update(coords)
            except Exception:
                pass
        if b in bag_bar_cache and bag_bar_cache[b] != (0, 0):
            res = _toggle_bag_via_bar(
                runtime,
                b,
                bag_bar_cache,
                budget=_rem_budget(4.0),
            )
            if res.get('ok'):
                return res
        if b == 0:
            _tap_key_unoccluded(runtime, VK_B)
            runtime.sleep(0.28)
            return dict(ok=True, reason='vk_b_fallback', bag=0)
        if 1 <= b <= 4:
            _tap_key_unoccluded(runtime, CHORD_OPEN_ALL_BAGS)
            runtime.sleep(0.30)
            mask = _read_open_mask()
            # If another bag (e.g. Backpack) was already open, the first Shift+B closes all bags;
            # tap Shift+B once more so bags 0..4 open cleanly.
            if mask is not None and mask == 0:
                _tap_key_unoccluded(runtime, CHORD_OPEN_ALL_BAGS)
                runtime.sleep(0.30)
                mask = _read_open_mask()
            state['shift_b_open_active'] = True
            return dict(
                ok=True,
                reason='shift_b_all_bags_fallback',
                bag=b,
                opened_all_bags=True,
                open_bags_mask=(0b11111 if mask is None else mask),
            )
        return dict(ok=False, reason='invalid_bag_index', bag=b)

    return _toggle_bag


def run_mailbox_equip_zero_chat(
    runtime,
    *,
    mailbox='goldshire',
    spec=None,
    level=None,
    subject_filter=None,
    dry_run_audit=False,
    item_slot_map=None,
    skip_item_ids=None,
    max_mail_passes=5,
    budget_s=75.0,
    baseline_store_path=None,
    persist_mail_level=True,
    lease_type=TimedKey,
):
    """Canonical zero-chat milestone mailbox loot + incremental auto-equip workflow (HR-035).

    Strictly zero chat typing (100% compatible with `WOWCLIENT_NO_CHAT_TYPING=1`):
    reuses `interact_with_mailbox`, `BuiltinMailboxProbe`, `loot_mailbox_attachments_builtin`,
    `BuiltinEquipProbe`, `batch_equip_items_builtin`, and `mail_equip_milestone_builtin`.
    On live success (non-dry-run with `level` specified), persists `last_mail_level` to
    `.cache/wowclient/char_baselines.json` keyed by normalized `player_guid`.
    """
    from .field_session import DEFAULT_CHAR_BASELINES_PATH, save_char_mail_level
    from .town_zero_chat_ops import mail_equip_milestone_builtin

    runtime.phase('town_mail_equip')
    started = runtime.clock()
    deadline = started + float(budget_s)

    if spec is None:
        spec = get_mailbox_profile(mailbox)

    mb_scanner, mailbox_probe = make_builtin_mailbox_probe(runtime)
    eq_scanner, equip_probe = make_builtin_equip_probe(runtime)

    def _read_state():
        return _read_advancing(runtime)

    def _toggle_char():
        _tap_key_unoccluded(runtime, VK_C)
        runtime.sleep(0.35)

    _toggle_bag = _make_zero_chat_bag_toggler(
        runtime,
        eq_scanner,
        equip_probe=equip_probe,
        deadline_fn=lambda: deadline,
    )

    def _click_raw(raw_xy, widget_name):
        return _click_raw_ui_widget_zero_chat(
            runtime,
            raw_xy,
            widget_name,
            button='left',
            budget=min(4.0, max(0.8, deadline - runtime.clock())),
        )

    def _right_click_raw(raw_xy, _item_id):
        return _click_raw_ui_widget_zero_chat(
            runtime,
            raw_xy,
            '',
            button='right',
            budget=min(4.0, max(0.8, deadline - runtime.clock())),
        )

    def _escape():
        _tap_key_unoccluded(runtime, VK_ESCAPE)
        runtime.sleep(0.25)

    zone_hash = spec.zone_hash or None
    world_xy_fn = None
    stand_norm_xy = None
    xy_ratio = 1.0
    if zone_hash and zone_hash in ZONE_WORLD_MAP_BOUNDS:
        world_xy_fn = lambda s, _zh=zone_hash: zone_norm_to_world(*xy(s), _zh)
        stand_norm_xy = world_to_zone_norm(spec.stand_world_xy[0], spec.stand_world_xy[1], zone_hash)
        xy_ratio = zone_xy_ratio(zone_hash)

    def _verify_mail_open(_state):
        try:
            mb_scanner.setup()
        except Exception:
            pass
        st = mailbox_probe.read_status(timeout_s=2.0)
        if st is not None and st.get('mail_open'):
            return dict(ok=True, reason='mail_open_verified', mail_status=st)
        return dict(ok=False, reason='mail_not_open', mail_status=st)

    def _open_mailbox():
        try:
            mb_scanner.setup()
        except Exception:
            pass
        pre = mailbox_probe.read_status(timeout_s=0.6)
        if pre is not None and pre.get('mail_open'):
            return dict(ok=True, reason='mail_already_open', mail_status=pre)
        return interact_with_mailbox(
            runtime,
            spec=spec,
            world_xy_fn=world_xy_fn,
            stand_norm_xy=stand_norm_xy,
            xy_ratio=xy_ratio,
            zone_hash=zone_hash,
            close_backpack_after_click=True,
            verify_open_fn=_verify_mail_open,
            budget_s=min(28.0, max(8.0, deadline - runtime.clock())),
            lease_type=lease_type,
        )

    res = mail_equip_milestone_builtin(
        mailbox_probe,
        equip_probe,
        open_mailbox_fn=_open_mailbox,
        click_raw_fn=_click_raw,
        right_click_raw_fn=_right_click_raw,
        read_state_fn=_read_state,
        toggle_char_fn=_toggle_char,
        toggle_bag_fn=_toggle_bag,
        level=level,
        subject_filter=subject_filter,
        dry_run_audit=bool(dry_run_audit),
        escape_fn=_escape,
        sleep_fn=runtime.sleep,
        max_mail_passes=max_mail_passes,
        item_slot_map=item_slot_map,
        skip_item_ids=skip_item_ids,
    )

    final_state = _read_advancing(runtime)
    eff_store = (
        baseline_store_path
        if baseline_store_path is not None
        else (
            DEFAULT_CHAR_BASELINES_PATH
            if getattr(runtime, 'allow_live_window_ops', False) is True
            else None
        )
    )
    persisted = False
    if (
        persist_mail_level
        and not dry_run_audit
        and res.get('ok')
        and level is not None
        and eff_store is not None
    ):
        eff_guid = final_state.get('player_guid') or getattr(runtime, 'expected_player_guid', None)
        persisted = bool(save_char_mail_level(eff_guid, int(level), baseline_store_path=eff_store))

    res['mailbox'] = spec.key
    res['last_mail_level_saved'] = persisted
    res['elapsed_s'] = round(runtime.clock() - started, 2)
    res['final'] = final_state
    return res


def run_equip_bags_zero_chat(
    runtime,
    *,
    item_ids=None,
    auto_all=False,
    dry_run=False,
    item_slot_map=None,
    skip_item_ids=None,
    budget_s=60.0,
):
    """Canonical zero-chat in-place bag gear equip workflow (`wow_cli.py equip-bags`).

    Strictly zero chat typing (`WOWCLIENT_NO_CHAT_TYPING=1`): reuses
    `make_builtin_equip_probe`, `_make_zero_chat_bag_toggler` (supporting bags 0..4
    with `Shift+B` all-bags fallback and clean close), `_click_raw_ui_widget_zero_chat`,
    and `equip_bags_builtin`.
    """
    from .town_zero_chat_ops import equip_bags_builtin

    runtime.phase('equip_bags')
    started = runtime.clock()
    deadline = started + float(budget_s)

    initial_state = _read_advancing(runtime)
    if initial_state.get('dead') or initial_state.get('combat') or initial_state.get('game_menu'):
        return dict(
            ok=False,
            reason='unsafe_state',
            dry_run=bool(dry_run),
            auto_all=bool(auto_all),
            requested_item_ids=[int(i) for i in (item_ids or ()) if int(i) > 0],
            candidate_item_ids=[],
            empty_slots=[],
            bag_equippable_items=[],
            equipped_items=[],
            skipped_items=[],
            paperdoll_before={},
            paperdoll_after={},
            before_max_hp=initial_state.get('max_health'),
            after_max_hp=initial_state.get('max_health'),
            max_hp_delta=0,
            elapsed_s=round(runtime.clock() - started, 2),
            final=initial_state,
            mode='builtin_addon',
        )

    eq_scanner, equip_probe = make_builtin_equip_probe(runtime)

    def _read_state():
        return _read_advancing(runtime)

    def _toggle_char():
        _tap_key_unoccluded(runtime, VK_C)
        runtime.sleep(0.35)

    _toggle_bag = _make_zero_chat_bag_toggler(
        runtime,
        eq_scanner,
        equip_probe=equip_probe,
        deadline_fn=lambda: deadline,
    )

    def _click_raw(raw_xy, widget_name):
        return _click_raw_ui_widget_zero_chat(
            runtime,
            raw_xy,
            widget_name,
            button='left',
            budget=min(4.0, max(0.8, deadline - runtime.clock())),
        )

    def _right_click_raw(raw_xy, _item_id):
        return _click_raw_ui_widget_zero_chat(
            runtime,
            raw_xy,
            '',
            button='right',
            budget=min(4.0, max(0.8, deadline - runtime.clock())),
        )

    def _confirm_popup(popup_xy):
        rem = min(3.0, max(0.8, deadline - runtime.clock()))
        if popup_xy and (float(popup_xy[0]) > 0.0 or float(popup_xy[1]) > 0.0):
            res = _click_raw_ui_widget_zero_chat(
                runtime,
                popup_xy,
                'StaticPopup1Button1',
                button='left',
                budget=rem,
            )
            if res.get('ok'):
                return res
        # Reuse verified StaticPopup1Button1 focus-gated clicker (same as innkeeper bind & HR-001 destroy).
        popup_res, _attempts = _click_static_popup_accept(runtime, budget=rem)
        return popup_res or dict(ok=False, reason='popup_accept_failed')

    def _escape():
        _tap_key_unoccluded(runtime, VK_ESCAPE)
        runtime.sleep(0.25)

    res = equip_bags_builtin(
        equip_probe,
        click_raw_fn=_click_raw,
        right_click_raw_fn=_right_click_raw,
        read_state_fn=_read_state,
        toggle_char_fn=_toggle_char,
        toggle_bag_fn=_toggle_bag,
        item_ids=item_ids,
        auto_all=bool(auto_all),
        dry_run=bool(dry_run),
        confirm_popup_fn=_confirm_popup,
        escape_fn=_escape,
        sleep_fn=runtime.sleep,
        item_slot_map=item_slot_map,
        skip_item_ids=skip_item_ids,
    )

    final_state = _read_advancing(runtime)
    res['elapsed_s'] = round(runtime.clock() - started, 2)
    res['final'] = final_state
    return res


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

    sc = scanner or ReadOnlyLuaMerchantScanner(
        runtime,
        scanner_mode=scanner_mode,
        builtin_detect_timeout=2.5,
    )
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
                focus_check=raw_cursor_near_point(drop_raw, 45.0),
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
