"""Offline regression tests for auto-opening loot containers in `sell-junk` / `town.py`.

Covers (strictly offline mocks; never touches Wow.exe or live windows):
  1. `is_openable_loot_container`: Oozing Bag (20768), Slimy/Scum Covered Bags (20766/20767),
     clams (5523/5524/7973/24476/36781), generic `ITEM_FLAG_LOOTABLE` probe flag priority,
     and strict zero-false-positive blocking of Locked Lockboxes, Hearthstone (6948),
     Mana Gems, Conjured Water/Food, Consumables, Quest items, Readable items, Equipped/
     Equippable gear, and Epic+ items.
  2. `vendor_sell_junk` + `open_bag_loot_containers` end-to-end:
     - Opens containers strictly BEFORE `interact_with_target_npc` (`MerchantFrame` closed),
       then opens merchant and sells freshly popped grey/white/green loot in the same run.
     - Handles `LootFrame` fallback (`LootButton1..4`) and auto-flips Shift polarity once.
     - Handles stacked containers (e.g. Small Barnacled Clam stack count 2 -> 1 -> 0).
     - Enforces zero-chat `VK_B` wake-up when `WowProbeTown` strip is initially hidden.
  3. Boundary safety:
     - Full bags (0 free slots) skips container opening cleanly AND still sells existing junk.
     - Combat/death mid-open aborts immediately (`combat_or_dead`) and never interacts with NPC.
     - `max_open_containers` cap and stuck-slot bounded retries (`max_slot_retries`).
     - `already_open=True` / `open_containers=False` never click containers before selling.
  4. `WowProbeTown.lua` <-> Python protocol consistency:
     - Binary `KIND_BAG_PAGE` decode for `ITEM_FLAG_LOOTABLE (64)` and `ITEM_FLAG_LOCKBOX (128)`.
     - Lua `KNOWN_OPENABLE_CONTAINER_IDS` 1:1 sync with Python `DEFAULT_OPENABLE_CONTAINER_IDS`
       and read-only static safety.
     - CLI `sell-junk` flag defaults and `cmd_sell_junk` forwarding.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from client_live_state import name_hash
from wowclient import cli
from wowclient.constants import VK_B
from wowclient.town import (
    DEFAULT_OPENABLE_CONTAINER_IDS,
    DEFAULT_PROTECTED_ITEM_IDS,
    ITEM_FLAG_BOUND,
    ITEM_FLAG_CONSUMABLE,
    ITEM_FLAG_EQUIPPED,
    ITEM_FLAG_LOCKBOX,
    ITEM_FLAG_LOCKED,
    ITEM_FLAG_LOOTABLE,
    ITEM_FLAG_QUEST,
    ITEM_FLAG_READABLE,
    LOCKED_LOCKBOX_ITEM_IDS,
    RO_STRIP_KIND_BAG_BAR,
    RO_STRIP_KIND_BAG_PAGE,
    RO_STRIP_KIND_MERCHANT_STATUS,
    ReadOnlyLuaMerchantScanner,
    is_openable_loot_container,
    open_bag_loot_containers,
    vendor_sell_junk,
)


class _DummyLease:
    def __init__(self, *_a, **_kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _make_stateful_town_harness(
    *,
    bags_by_idx,
    bag_slots=(16, 16, 0, 0, 0),
    money_start=5000,
    bag_items_start=None,
    merchant_shown_start=False,
    open_bags_mask_start=1,
    open_loot_drops=None,
    trigger_loot_frame_on_shift=None,
    stuck_slots=(),
    combat_after_opens=None,
    require_vk_b_to_wake=False,
    repair_cost=0,
):
    """Build an offline stateful runtime + scanner harness for container-open + sell tests."""
    bags = {b: [dict(it) for it in items] for b, items in bags_by_idx.items()}
    drops_map = {k: [dict(d) for d in v] for k, v in (open_loot_drops or {}).items()}
    stuck_set = set(stuck_slots)
    now = [100.0]
    money = [int(money_start)]
    if bag_items_start is None:
        bag_items_val = sum(len(v) for v in bags.values())
    else:
        bag_items_val = int(bag_items_start)
    bag_items = [bag_items_val]
    merchant_shown = [bool(merchant_shown_start)]
    open_mask = [0 if require_vk_b_to_wake else int(open_bags_mask_start)]
    loot_shown = [False]
    pending_loot_slot = [None]
    combat_flag = [False]
    dead_flag = [False]
    opens_done = [0]
    events = []
    tapped_keys = []
    teardown_count = [0]

    bag_bar_coords = {
        0: (1320, 40),
        1: (1285, 40),
        2: (1250, 40),
        3: (1215, 40),
        4: (1180, 40),
    }

    def _next_free_slot(bag_idx):
        used = {it['slot'] for it in bags.get(bag_idx, [])}
        cap = bag_slots[bag_idx] if bag_idx < len(bag_slots) else 0
        for s in range(1, cap + 1):
            if s not in used:
                return s
        return None

    def _apply_container_open(bag_idx, slot_num):
        items = bags.get(bag_idx, [])
        idx = next((i for i, it in enumerate(items) if it['slot'] == slot_num), None)
        if idx is None:
            return
        it = items[idx]
        if int(it.get('count', 1)) > 1:
            it['count'] = int(it['count']) - 1
        else:
            items.pop(idx)
            bag_items[0] = max(0, bag_items[0] - 1)
        drop_key = (bag_idx, slot_num)
        if drop_key in drops_map and drops_map[drop_key]:
            drop = drops_map[drop_key].pop(0)
            target_b = drop.get('bag', bag_idx)
            target_s = drop.get('slot') or _next_free_slot(target_b)
            if target_s is not None:
                cap = bag_slots[target_b]
                drop_rec = dict(
                    drop,
                    bag=target_b,
                    slot=target_s,
                    item_idx=cap + 1 - target_s,
                    raw_x=drop.get('raw_x', 1220 + target_s * 10),
                    raw_y=drop.get('raw_y', 200),
                )
                bags.setdefault(target_b, []).append(drop_rec)
                bag_items[0] += 1
        opens_done[0] += 1
        if combat_after_opens is not None and opens_done[0] >= combat_after_opens:
            combat_flag[0] = True

    def _apply_vendor_sell(bag_idx, slot_num):
        items = bags.get(bag_idx, [])
        idx = next((i for i, it in enumerate(items) if it['slot'] == slot_num), None)
        if idx is None:
            return
        it = items.pop(idx)
        money[0] += int(it.get('unit_sell_price', 0)) * int(it.get('count', 1))
        bag_items[0] = max(0, bag_items[0] - 1)

    class _FakeScanner:
        def __init__(self):
            self._installed = False
            self._builtin = True

        def setup(self):
            if require_vk_b_to_wake and open_mask[0] == 0 and not merchant_shown[0]:
                return dict(ok=False, mode='builtin_addon', reason='builtin_addon_strip_not_detected')
            self._installed = True
            return dict(ok=True, mode='builtin_addon', commands=0)

        def read_merchant_status(self):
            return dict(
                merchant_shown=merchant_shown[0],
                can_repair=True,
                repair_cost=repair_cost,
                open_bags_mask=open_mask[0],
                bag_slots=list(bag_slots),
            )

        def read_bag_bar_coords(self):
            return dict(bag_bar_coords)

        def scan_bag(self, bag_idx):
            is_open = bool(open_mask[0] & (1 << bag_idx))
            frame_idx = 1 if is_open else 0
            out = []
            for it in bags.get(bag_idx, []):
                entry = dict(it)
                entry['frame_idx'] = frame_idx
                if not is_open:
                    entry['raw_x'] = 0
                    entry['raw_y'] = 0
                out.append(entry)
            return dict(
                bag=bag_idx,
                frame_idx=frame_idx,
                close_xy=(1340, 260) if is_open else (0, 0),
                total_non_empty=len(out),
                non_grey_count=sum(1 for x in out if x.get('quality', 0) != 0),
                items=out,
            )

        def teardown(self):
            teardown_count[0] += 1

    class _FakeRT:
        running = True
        io = SimpleNamespace(capture=lambda *_a, **_kw: None)
        telemetry = SimpleNamespace(capture=lambda *_a, **_kw: None)
        latest = {}

        def clock(self):
            return now[0]

        def sleep(self, dt):
            now[0] += float(dt)

        def phase(self, _name):
            pass

        def can_send_input(self, **_kw):
            return True

        def move_mouse_rel(self, _dx, _dy, **_kw):
            pass

        def tap_key(self, vk, **_kw):
            tapped_keys.append(vk)
            if vk == VK_B:
                open_mask[0] ^= 1

        def send_key(self, vk, down, **_kw):
            if not down and vk == VK_B:
                tapped_keys.append(vk)
                open_mask[0] ^= 1

        def read(self, **_kw):
            st = dict(
                dead=dead_flag[0],
                combat=combat_flag[0],
                game_menu=False,
                chat_open=False,
                money=money[0],
                bag_items=bag_items[0],
                loot_shown=loot_shown[0],
                mouse_focus_hash=0,
                ui_cursor_x=1200.0,
                ui_cursor_y=200.0,
                ui_height=843.0,
            )
            self.latest = st
            return st

    rt = _FakeRT()
    scanner = _FakeScanner()

    def fake_click_named_button(runtime, target_xy, button_name, *, button='left', shift=False, **_kw):
        st = runtime.read()
        if st.get('dead') or st.get('combat'):
            return dict(ok=False, reason='combat_or_dead', button_name=button_name, state=st)

        events.append(dict(
            kind='click',
            button=button,
            shift=shift,
            button_name=button_name,
            merchant_shown=merchant_shown[0],
        ))

        if button_name == 'MainMenuBarBackpackButton':
            open_mask[0] ^= 1
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())
        if button_name.startswith('CharacterBag') and button_name.endswith('Slot'):
            b_i = int(button_name[len('CharacterBag'):-len('Slot')]) + 1
            open_mask[0] ^= (1 << b_i)
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())
        if button_name.startswith('ContainerFrame') and button_name.endswith('CloseButton'):
            # Close the single currently open bag.
            for b_i in range(5):
                if open_mask[0] & (1 << b_i):
                    open_mask[0] &= ~(1 << b_i)
                    break
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())
        if button_name == 'MerchantRepairAllButton':
            money[0] = max(0, money[0] - repair_cost)
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())
        if button_name == 'MerchantFrameCloseButton':
            merchant_shown[0] = False
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())
        if button_name.startswith('LootButton'):
            if loot_shown[0] and pending_loot_slot[0] is not None:
                b_i, s_i = pending_loot_slot[0]
                pending_loot_slot[0] = None
                loot_shown[0] = False
                _apply_container_open(b_i, s_i)
                return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())
            return dict(ok=False, reason='timeout', button_name=button_name, state=runtime.read())
        if button_name == 'LootCloseButton':
            loot_shown[0] = False
            pending_loot_slot[0] = None
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())

        m = re.match(r'^ContainerFrame(\d+)Item(\d+)$', button_name)
        if m and button == 'right':
            item_idx = int(m.group(2))
            open_bags = [b_i for b_i in range(5) if open_mask[0] & (1 << b_i)]
            if open_bags:
                b_i = open_bags[0]
                cap = bag_slots[b_i]
                slot_num = cap + 1 - item_idx
                if merchant_shown[0]:
                    _apply_vendor_sell(b_i, slot_num)
                else:
                    if (b_i, slot_num) not in stuck_set:
                        if trigger_loot_frame_on_shift is not None and shift == trigger_loot_frame_on_shift:
                            loot_shown[0] = True
                            pending_loot_slot[0] = (b_i, slot_num)
                        else:
                            _apply_container_open(b_i, slot_num)
            return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())

        return dict(ok=True, reason='clicked', button_name=button_name, state=runtime.read())

    def fake_interact(runtime, npc_name, **_kw):
        events.append(dict(kind='interact', npc_name=npc_name, merchant_shown_before=merchant_shown[0]))
        merchant_shown[0] = True
        open_mask[0] |= 1  # Opening merchant auto-opens Backpack in WotLK 3.3.5a
        return dict(ok=True, reason='opened', state=runtime.read())

    return SimpleNamespace(
        rt=rt,
        scanner=scanner,
        events=events,
        tapped_keys=tapped_keys,
        teardown_count=teardown_count,
        bags=bags,
        merchant_shown=merchant_shown,
        money=money,
        bag_items=bag_items,
        fake_click_named_button=fake_click_named_button,
        fake_interact=fake_interact,
    )


class TestOpenableContainerClassifier(unittest.TestCase):
    def test_recognizes_oozing_bag_clams_and_probe_lootable_flag(self):
        # 1. Oozing Bag (20768) with live probe flag AND fallback without flag
        oozing_with_flag = dict(
            bag=0, slot=2, item_id=20768, quality=2, count=1, unit_sell_price=0,
            flags=ITEM_FLAG_LOOTABLE, is_lootable=True,
        )
        ok, reason = is_openable_loot_container(oozing_with_flag)
        self.assertTrue(ok)
        self.assertEqual(reason, 'probe_lootable_and_known_id')

        oozing_id_only = dict(
            bag=0, slot=2, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=0,
        )
        ok2, reason2 = is_openable_loot_container(oozing_id_only)
        self.assertTrue(ok2)
        self.assertEqual(reason2, 'known_openable_container_id')

        # 2. All verified 1-60 / WotLK known unlocked bags & clams
        for cid in (20768, 20767, 20766, 5523, 5524, 7973, 24476, 36781):
            self.assertIn(cid, DEFAULT_OPENABLE_CONTAINER_IDS)
            ok_c, _ = is_openable_loot_container(
                dict(bag=1, slot=3, item_id=cid, quality=1, count=1, unit_sell_price=0, flags=0)
            )
            self.assertTrue(ok_c, f'expected container {cid} to be openable')

        # 3. Generic unknown unlocked lootable pouch detected via Lua ITEM_FLAG_LOOTABLE
        generic_satchel = dict(
            bag=2, slot=4, item_id=9276, quality=1, count=1, unit_sell_price=0,
            flags=ITEM_FLAG_LOOTABLE,
        )
        ok_g, reason_g = is_openable_loot_container(generic_satchel)
        self.assertTrue(ok_g)
        self.assertEqual(reason_g, 'probe_lootable_flag')

    def test_zero_false_positives_on_lockboxes_hearthstone_consumables_quest_and_gear(self):
        # Locked Lockboxes (ID deny-list AND dynamic ITEM_FLAG_LOCKBOX tooltip bit)
        for lbid in (4632, 4633, 4634, 4636, 4637, 4638, 5758, 5759, 5760, 16882, 16885, 43624):
            self.assertIn(lbid, LOCKED_LOCKBOX_ITEM_IDS)
            ok, reason = is_openable_loot_container(
                dict(bag=0, slot=4, item_id=lbid, quality=1, count=1, flags=ITEM_FLAG_LOOTABLE)
            )
            self.assertFalse(ok)
            self.assertEqual(reason, 'locked_lockbox')

        unknown_lockbox = dict(
            bag=0, slot=5, item_id=99999, quality=2, count=1,
            flags=ITEM_FLAG_LOOTABLE | ITEM_FLAG_LOCKBOX, is_lockbox=True,
        )
        self.assertEqual(is_openable_loot_container(unknown_lockbox), (False, 'locked_lockbox'))

        # Hearthstone 6948, Mana Gems, Conjured Water/Food
        for pid in (6948, 5514, 8008, 22044, 5350, 8079, 22895):
            self.assertIn(pid, DEFAULT_PROTECTED_ITEM_IDS)
            ok, reason = is_openable_loot_container(
                dict(bag=0, slot=1, item_id=pid, quality=1, count=1, flags=ITEM_FLAG_LOOTABLE)
            )
            self.assertFalse(ok)
            self.assertEqual(reason, 'protected_item_id')

        # Quest item (even if lootable bit or known ID were set)
        quest_bag = dict(bag=0, slot=6, item_id=20768, quality=1, count=1, flags=ITEM_FLAG_QUEST | ITEM_FLAG_LOOTABLE)
        self.assertEqual(is_openable_loot_container(quest_bag), (False, 'quest_item'))

        # Consumable food/water/potion
        potion = dict(bag=0, slot=7, item_id=13446, quality=1, count=5, flags=ITEM_FLAG_CONSUMABLE | ITEM_FLAG_LOOTABLE)
        self.assertEqual(is_openable_loot_container(potion), (False, 'consumable_item'))

        # Readable scroll / book
        scroll = dict(bag=0, slot=8, item_id=12345, quality=1, count=1, flags=ITEM_FLAG_READABLE | ITEM_FLAG_LOOTABLE)
        self.assertEqual(is_openable_loot_container(scroll), (False, 'readable_item'))

        # Equipped & equippable gear / equippable bag
        equipped = dict(bag=0, slot=9, item_id=11111, quality=2, count=1, flags=ITEM_FLAG_EQUIPPED | ITEM_FLAG_LOOTABLE)
        self.assertEqual(is_openable_loot_container(equipped), (False, 'equipped_item'))

        equippable_bag = dict(
            bag=0, slot=10, item_id=4500, quality=2, count=1, equip_loc='INVTYPE_BAG', flags=ITEM_FLAG_LOOTABLE
        )
        self.assertEqual(is_openable_loot_container(equippable_bag), (False, 'equippable_item'))

        # Epic+ protected
        epic_box = dict(bag=0, slot=11, item_id=55555, quality=4, count=1, flags=ITEM_FLAG_LOOTABLE)
        self.assertEqual(is_openable_loot_container(epic_box), (False, 'epic_or_higher_protected'))

        # Regular grey/white/green junk without lootable flag
        normal_grey = dict(bag=0, slot=12, item_id=3299, quality=0, count=2, unit_sell_price=48, flags=0)
        self.assertEqual(is_openable_loot_container(normal_grey), (False, 'not_openable_container'))


class TestVendorSellJunkOpenContainersE2E(unittest.TestCase):
    def test_opens_oozing_bag_and_clams_before_merchant_then_sells_looted_junk(self):
        bags_init = {
            0: [
                dict(bag=0, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=6948, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_BOUND),
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE, is_lootable=True),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=4634, quality=1, count=1, unit_sell_price=120, flags=ITEM_FLAG_LOCKBOX, is_lockbox=True),
            ],
            1: [
                dict(bag=1, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=5523, quality=1, count=2, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE, is_lootable=True),
            ],
        }
        drops = {
            (0, 2): [dict(item_id=3299, quality=0, count=2, unit_sell_price=48, flags=0)],
            (1, 1): [
                dict(item_id=5503, quality=0, count=1, unit_sell_price=15, flags=0),
                dict(item_id=5503, quality=0, count=1, unit_sell_price=15, flags=0),
            ],
        }
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 16, 0, 0, 0),
            money_start=5000,
            open_loot_drops=drops,
            repair_cost=50,
        )

        with mock.patch('wowclient.town.click_named_button', side_effect=h.fake_click_named_button), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h.fake_interact):
            rec = vendor_sell_junk(
                h.rt,
                already_open=False,
                scanner=h.scanner,
                confirm_timeout_s=0.25,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec['result'], 'sold_junk', rec)
        # 1 Oozing Bag + 2 stacked Small Barnacled Clams opened BEFORE merchant opened
        self.assertEqual(len(rec['containers_opened']), 3)
        self.assertEqual([c['item_id'] for c in rec['containers_opened']], [20768, 5523, 5523])
        self.assertEqual(rec['container_open_attempts'], 3)
        self.assertTrue(all(c['shift_used'] is True for c in rec['containers_opened']))
        # Locked Lockbox (4634) recorded as skipped, never right-clicked before merchant
        self.assertTrue(
            any(s['item_id'] == 4634 and s['reason'] == 'locked_lockbox' for s in rec['container_open_skipped']),
            rec['container_open_skipped'],
        )

        # Verify ordering: every container right-click occurred BEFORE interact_with_target_npc
        interact_idx = next(i for i, e in enumerate(h.events) if e['kind'] == 'interact')
        pre_rclicks = [e for e in h.events[:interact_idx] if e['kind'] == 'click' and e['button'] == 'right']
        post_rclicks = [e for e in h.events[interact_idx + 1:] if e['kind'] == 'click' and e['button'] == 'right']
        self.assertEqual(len(pre_rclicks), 3)
        self.assertTrue(all(e['merchant_shown'] is False for e in pre_rclicks))
        self.assertEqual(len(post_rclicks), 3)
        self.assertTrue(all(e['merchant_shown'] is True for e in post_rclicks))

        # Freshly opened grey loot (3299 x2 = 96c, 5503 x1 = 15c, 5503 x1 = 15c -> 126c) all sold!
        self.assertEqual([s['item_id'] for s in rec['sold']], [3299, 5503, 5503])
        self.assertEqual(rec['sell_money_delta'], 126)
        self.assertTrue(rec['repair']['ok'])
        self.assertEqual(rec['repair_cost_delta'], 50)
        self.assertEqual(h.teardown_count[0], 1)

    def test_loot_frame_fallback_clicks_loot_button_and_flips_shift_polarity(self):
        bags_init = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=7973, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        # Simulate client with Auto-Loot ON: Shift+Right-Click opens LootFrame; plain Right-Click auto-loots.
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 0, 0, 0, 0),
            trigger_loot_frame_on_shift=True,
            open_loot_drops={
                (0, 2): [dict(item_id=3299, quality=0, count=1, unit_sell_price=30, flags=0)],
                (0, 3): [dict(item_id=5504, quality=0, count=1, unit_sell_price=20, flags=0)],
            },
        )

        with mock.patch('wowclient.town.click_named_button', side_effect=h.fake_click_named_button):
            res = open_bag_loot_containers(
                h.rt,
                scanner=h.scanner,
                auto_loot=False,
                open_confirm_s=0.25,
            )

        self.assertEqual(res['result'], 'opened_containers', res)
        self.assertEqual(len(res['containers_opened']), 2)
        self.assertTrue(res['containers_opened'][0]['shift_used'])
        self.assertTrue(res['containers_opened'][0]['loot_frame_used'])
        # Auto-flipped after first LootFrame drain -> second container used plain right-click!
        self.assertFalse(res['containers_opened'][1]['shift_used'])
        self.assertFalse(res['containers_opened'][1]['loot_frame_used'])
        loot_btn_clicks = [e for e in h.events if e.get('button_name') == 'LootButton1']
        self.assertEqual(len(loot_btn_clicks), 1)

    def test_full_bags_skips_container_open_safely_and_still_sells_existing_junk(self):
        bags_init = {
            0: [
                dict(bag=0, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=3299, quality=0, count=1, unit_sell_price=40, flags=0),
            ],
        }
        # 16 total slots, 16 occupied -> 0 free slots!
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 0, 0, 0, 0),
            bag_items_start=16,
        )

        with mock.patch('wowclient.town.click_named_button', side_effect=h.fake_click_named_button), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h.fake_interact):
            rec = vendor_sell_junk(
                h.rt,
                already_open=False,
                scanner=h.scanner,
                confirm_timeout_s=0.25,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec['containers_opened'], [])
        self.assertEqual(rec['container_open_attempts'], 0)
        self.assertEqual(rec['container_open_summary']['stop_reason'], 'no_free_bag_slots')
        self.assertEqual(rec['container_open_summary']['free_slots_before'], 0)
        self.assertTrue(
            any(s['item_id'] == 20768 and s['reason'] == 'no_free_bag_slots' for s in rec['container_open_skipped'])
        )
        # Existing grey junk STILL sold!
        self.assertEqual(rec['result'], 'sold_junk', rec)
        self.assertEqual([s['item_id'] for s in rec['sold']], [3299])
        self.assertEqual(rec['sell_money_delta'], 40)

    def test_combat_mid_container_open_aborts_and_never_interacts_with_merchant(self):
        bags_init = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 0, 0, 0, 0),
            combat_after_opens=1,
        )

        with mock.patch('wowclient.town.click_named_button', side_effect=h.fake_click_named_button), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h.fake_interact):
            rec = vendor_sell_junk(
                h.rt,
                already_open=False,
                scanner=h.scanner,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec['result'], 'combat_or_dead', rec)
        # Combat triggered immediately upon click #1 -> aborted inside confirm poll before #2 or NPC interact
        self.assertEqual(rec['container_open_attempts'], 1)
        self.assertIsNone(rec['interact'])
        self.assertEqual([e for e in h.events if e['kind'] == 'interact'], [])
        self.assertEqual(h.teardown_count[0], 1)

    def test_max_open_containers_cap_and_stuck_slot_bounded_retries(self):
        # 1) Cap at max_open_containers=2 out of 4 containers
        bags_cap = {
            0: [
                dict(bag=0, slot=s, item_idx=17 - s, raw_x=1200 + s * 10, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE)
                for s in range(1, 5)
            ],
        }
        h1 = _make_stateful_town_harness(bags_by_idx=bags_cap, bag_slots=(16, 0, 0, 0, 0))
        with mock.patch('wowclient.town.click_named_button', side_effect=h1.fake_click_named_button):
            r1 = open_bag_loot_containers(h1.rt, scanner=h1.scanner, max_open_containers=2, open_confirm_s=0.15)
        self.assertEqual(len(r1['containers_opened']), 2)
        self.assertEqual(r1['stop_reason'], 'max_open_containers_reached')

        # 2) Stuck unopenable slot retries boundedly (max_slot_retries=2) and moves on cleanly
        bags_stuck = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=5524, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h2 = _make_stateful_town_harness(
            bags_by_idx=bags_stuck,
            bag_slots=(16, 0, 0, 0, 0),
            stuck_slots={(0, 2)},
        )
        with mock.patch('wowclient.town.click_named_button', side_effect=h2.fake_click_named_button):
            r2 = open_bag_loot_containers(h2.rt, scanner=h2.scanner, max_slot_retries=2, open_confirm_s=0.15)
        # 2 retries on stuck slot (0,2) + 1 successful open on slot (0,3) = 3 total attempts
        self.assertEqual(r2['container_open_attempts'], 3)
        self.assertEqual([c['item_id'] for c in r2['containers_opened']], [5524])
        self.assertTrue(
            any(s['item_id'] == 20768 and s['reason'] == 'slot_unchanged_after_click' for s in r2['container_open_skipped'])
        )

    def test_already_open_or_disabled_skips_pre_merchant_opening(self):
        bags_init = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        # already_open=True -> NEVER clicks container!
        h1 = _make_stateful_town_harness(bags_by_idx=bags_init, bag_slots=(16, 0, 0, 0, 0), merchant_shown_start=True)
        with mock.patch('wowclient.town.click_named_button', side_effect=h1.fake_click_named_button):
            rec1 = vendor_sell_junk(h1.rt, already_open=True, scanner=h1.scanner, lease_type=_DummyLease)
        self.assertEqual(rec1['container_open_attempts'], 0)
        self.assertEqual(rec1['container_open_summary']['stop_reason'], 'merchant_already_open')
        self.assertEqual([e for e in h1.events if e.get('button') == 'right'], [])

        # open_containers=False -> disabled
        h2 = _make_stateful_town_harness(bags_by_idx=bags_init, bag_slots=(16, 0, 0, 0, 0))
        with mock.patch('wowclient.town.click_named_button', side_effect=h2.fake_click_named_button), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h2.fake_interact):
            rec2 = vendor_sell_junk(h2.rt, already_open=False, open_containers=False, scanner=h2.scanner, lease_type=_DummyLease)
        self.assertEqual(rec2['container_open_attempts'], 0)
        self.assertEqual(rec2['container_open_summary']['stop_reason'], 'disabled')

    def test_zero_chat_vk_b_wakes_probe_strip_when_bags_initially_closed(self):
        bags_init = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 0, 0, 0, 0),
            require_vk_b_to_wake=True,
        )
        with mock.patch('wowclient.town.click_named_button', side_effect=h.fake_click_named_button):
            res = open_bag_loot_containers(h.rt, scanner=h.scanner, open_confirm_s=0.15)
        self.assertIn(VK_B, h.tapped_keys)
        self.assertEqual(res['result'], 'opened_containers', res)
        self.assertEqual([c['item_id'] for c in res['containers_opened']], [20768])

    def test_scanner_setup_failure_never_calls_read_merchant_status_in_finally(self):
        """Regression: if setup() fails even after VK_B, finally must NOT call read_merchant_status()."""
        h = _make_stateful_town_harness(bags_by_idx={}, bag_slots=(16, 0, 0, 0, 0), bag_items_start=5)
        merchant_status_calls = [0]

        class _AlwaysFailScanner:
            _installed = False
            _builtin = False

            def setup(self):
                return dict(ok=False, mode='builtin_addon', reason='builtin_addon_strip_not_detected')

            def read_merchant_status(self):
                merchant_status_calls[0] += 1
                raise AssertionError('read_merchant_status must not be called when scanner is not installed')

            def teardown(self):
                pass

        res = open_bag_loot_containers(h.rt, scanner=_AlwaysFailScanner(), open_confirm_s=0.15)
        self.assertEqual(res['result'], 'scanner_builtin_addon_strip_not_detected')
        self.assertEqual(merchant_status_calls[0], 0)
        # Tapped VK_B once to wake probe strip and once in finally to close Backpack cleanly.
        self.assertEqual(h.tapped_keys.count(VK_B), 2)

    def test_transient_autoloot_flash_never_flips_shift_polarity(self):
        """Regression: WoW 3.3.5a briefly shows LootFrame while Shift+Right-Click auto-loots;
        do NOT flip effective_shift when LootFrame closes on its own with 0 manual clicks."""
        bags_init = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20767, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
                dict(bag=0, slot=3, item_idx=14, raw_x=1275, raw_y=210, item_id=20766, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 0, 0, 0, 0),
        )
        flash_remaining = [0]
        orig_click = h.fake_click_named_button
        orig_read = h.rt.read

        def _click_with_transient_flash(runtime, target_xy, button_name, *, button='left', shift=False, **kw):
            res = orig_click(runtime, target_xy, button_name, button=button, shift=shift, **kw)
            if button == 'right' and shift and button_name.startswith('ContainerFrame'):
                # Simulate 1 frame of LootFrame visibility while server auto-loots.
                flash_remaining[0] = 1
            return res

        def _read_with_transient_flash(**kw):
            st = orig_read(**kw)
            if flash_remaining[0] > 0:
                flash_remaining[0] -= 1
                st['loot_shown'] = True
            return st

        h.rt.read = _read_with_transient_flash
        with mock.patch('wowclient.town.click_named_button', side_effect=_click_with_transient_flash):
            res = open_bag_loot_containers(h.rt, scanner=h.scanner, auto_loot=False, open_confirm_s=0.8)

        self.assertEqual(res['result'], 'opened_containers', res)
        self.assertEqual(len(res['containers_opened']), 2)
        # Both containers MUST keep shift_used=True and loot_frame_used=False!
        self.assertTrue(all(c['shift_used'] is True for c in res['containers_opened']), res['containers_opened'])
        self.assertTrue(all(c['loot_frame_used'] is False for c in res['containers_opened']), res['containers_opened'])

    def test_preexisting_stale_loot_frame_is_cleared_before_opening_containers(self):
        """Regression: if a stale LootFrame is open when open_bag_loot_containers starts,
        clear it before clicking bag slots so it cannot occlude ContainerFrame1."""
        bags_init = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20766, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h = _make_stateful_town_harness(bags_by_idx=bags_init, bag_slots=(16, 0, 0, 0, 0))
        stale_loot = [True]
        orig_read = h.rt.read
        orig_tap = h.rt.tap_key

        def _read_stale(**kw):
            st = orig_read(**kw)
            if stale_loot[0]:
                st['loot_shown'] = True
            return st

        def _tap_clear(vk, **kw):
            from wowclient.constants import VK_ESCAPE
            if vk == VK_ESCAPE and stale_loot[0]:
                stale_loot[0] = False
            return orig_tap(vk, **kw)

        h.rt.read = _read_stale
        h.rt.tap_key = _tap_clear

        with mock.patch('wowclient.town.click_named_button', side_effect=h.fake_click_named_button):
            res = open_bag_loot_containers(h.rt, scanner=h.scanner, open_confirm_s=0.15)

        self.assertFalse(stale_loot[0])
        self.assertEqual(res['result'], 'opened_containers', res)
        self.assertEqual([c['item_id'] for c in res['containers_opened']], [20766])


class TestWowProbeTownProtocolConsistency(unittest.TestCase):
    def test_binary_bag_page_decodes_lootable_and_lockbox_flags(self):
        def pack_item(slot, ii, rx, ry, item_id, cnt, val, q, fl):
            return (
                bytes([slot, ii])
                + rx.to_bytes(2, 'little')
                + ry.to_bytes(2, 'little')
                + item_id.to_bytes(4, 'little')
                + bytes([cnt])
                + val.to_bytes(4, 'little')
                + bytes([q, fl])
            )

        status_payload = bytes([0, 0]) + (0).to_bytes(4, 'little') + bytes([0x01, 16, 0, 0, 0, 0])
        page_payload = (
            bytes([0, 1, 0, 2, 2, 2])
            + (1340).to_bytes(2, 'little')
            + (255).to_bytes(2, 'little')
            + pack_item(2, 15, 1240, 210, 20768, 1, 0, 2, ITEM_FLAG_LOOTABLE)
            + pack_item(3, 14, 1275, 210, 4634, 1, 120, 1, ITEM_FLAG_LOCKBOX)
        )
        frames = iter([
            (RO_STRIP_KIND_MERCHANT_STATUS, 1, status_payload),
            (RO_STRIP_KIND_MERCHANT_STATUS, 2, status_payload),
            (RO_STRIP_KIND_BAG_PAGE, 3, page_payload),
        ])
        now = [0.0]

        class _StripRT:
            running = True
            last_image = object()
            latest = {}

            def clock(self):
                return now[0]

            def sleep(self, dt):
                now[0] += dt

            def read(self, **_kw):
                now[0] += 0.05
                return dict(dead=False, combat=False, game_menu=False)

        sc = ReadOnlyLuaMerchantScanner(
            _StripRT(),
            decode_strip=lambda _img: next(frames),
            scanner_mode='builtin_addon',
            builtin_detect_timeout=1.0,
        )
        self.assertTrue(sc.setup()['ok'])
        bag = sc.scan_bag(0)
        self.assertEqual(len(bag['items']), 2)

        oozing = bag['items'][0]
        self.assertEqual(oozing['item_id'], 20768)
        self.assertTrue(oozing['is_lootable'])
        self.assertFalse(oozing['is_lockbox'])
        self.assertTrue(is_openable_loot_container(oozing)[0])

        lockbox = bag['items'][1]
        self.assertEqual(lockbox['item_id'], 4634)
        self.assertFalse(lockbox['is_lootable'])
        self.assertTrue(lockbox['is_lockbox'])
        self.assertEqual(is_openable_loot_container(lockbox), (False, 'locked_lockbox'))

    def test_lua_probe_openable_table_flags_and_readonly_safety(self):
        lua_path = Path(__file__).resolve().parent.parent / 'probes' / 'WowProbeWotLK' / 'WowProbeTown.lua'
        text = lua_path.read_text(encoding='utf-8')

        # 1. KNOWN_OPENABLE_CONTAINER_IDS in Lua stays 1:1 with Python DEFAULT_OPENABLE_CONTAINER_IDS
        m = re.search(r'local\s+KNOWN_OPENABLE_CONTAINER_IDS\s*=\s*\{(.*?)\}', text, re.S)
        self.assertIsNotNone(m, 'KNOWN_OPENABLE_CONTAINER_IDS missing in WowProbeTown.lua')
        lua_ids = {int(tok) for tok in re.findall(r'\[(\d+)\]\s*=\s*true', m.group(1))}
        self.assertEqual(lua_ids, set(DEFAULT_OPENABLE_CONTAINER_IDS))

        # 2. Captures 6th return `lootable` from GetContainerItemInfo and encodes bits 64 & 128
        self.assertIn('local _, cnt, locked, _, readable, lootable = GetContainerItemInfo(bag, s)', text)
        self.assertIn('(is_openable and 64 or 0)', text)
        self.assertIn('(lockpick == 1 and 128 or 0)', text)
        self.assertIn('LOCKED', text)
        self.assertIn('Lockpicking', text)

        # 3. Strictly read-only: no mutation or click APIs
        for forbidden in ('UseContainerItem', 'PickupContainerItem', 'SendChatMessage', 'RunMacro', ':Click('):
            self.assertNotIn(forbidden, text)

    def test_cli_sell_junk_parser_and_forwarding(self):
        parser = cli.build_parser()
        args_default = parser.parse_args(['sell-junk'])
        self.assertFalse(args_default.no_open_containers)
        self.assertEqual(args_default.max_open_containers, 32)
        self.assertFalse(args_default.auto_loot)

        args_custom = parser.parse_args([
            'sell-junk', '--no-open-containers', '--max-open-containers', '10', '--auto-loot',
        ])
        self.assertTrue(args_custom.no_open_containers)
        self.assertEqual(args_custom.max_open_containers, 10)
        self.assertTrue(args_custom.auto_loot)

        # Verify cmd_sell_junk forwards open_containers / max_open_containers / auto_loot
        captured = {}
        rt = SimpleNamespace(
            running=True,
            report={},
            wait_ready=lambda **_kw: {'zone_hash': 0, 'pos_x': 0.5, 'pos_y': 0.5, 'dead': False, 'combat': False},
        )

        @contextmanager
        def _fake_live(*_a, **_kw):
            yield rt

        def _fake_vendor_sell_junk(_rt, **kw):
            captured.update(kw)
            return {'result': 'no_junk_found'}

        args_run = parser.parse_args(['sell-junk', '--max-open-containers', '12', '--auto-loot'])
        with mock.patch('wowclient.cli.ClientRuntime.live', side_effect=_fake_live), \
             mock.patch('wowclient.cli._maybe_enter_first', return_value=None), \
             mock.patch('wowclient.cli._run_safe_finish', return_value={'result': 'none'}), \
             mock.patch('wowclient.cli._emit'), \
             mock.patch('wowclient.cli.vendor_sell_junk', side_effect=_fake_vendor_sell_junk):
            rc = cli.cmd_sell_junk(args_run)

        self.assertEqual(rc, 0)
        self.assertTrue(captured['open_containers'])
        self.assertEqual(captured['max_open_containers'], 12)
        self.assertTrue(captured['auto_loot'])


class TestHR040CloseBagStripHideAndReceipts(unittest.TestCase):
    def _wrap_strip_hide_on_all_bags_closed(self, harness):
        """Simulate real WowProbeTown.lua:804: hiding top strip when bags_open==false & MerchantFrame closed."""
        orig_read_ms = harness.scanner.read_merchant_status
        orig_scan_bag = harness.scanner.scan_bag
        read_ms_when_hidden = [0]

        def _strict_read_ms():
            st = orig_read_ms()
            if not st['merchant_shown'] and int(st['open_bags_mask']) == 0:
                read_ms_when_hidden[0] += 1
                raise RuntimeError('builtin_town_strip_timeout(err=strip_hidden_bags_closed)')
            return st

        def _strict_scan_bag(bag_idx):
            st = orig_read_ms()
            if not st['merchant_shown'] and int(st['open_bags_mask']) == 0:
                raise RuntimeError('builtin_town_strip_timeout(err=strip_hidden_bags_closed)')
            return orig_scan_bag(bag_idx)

        harness.scanner.read_merchant_status = _strict_read_ms
        harness.scanner.scan_bag = _strict_scan_bag
        return read_ms_when_hidden

    def test_hr040_single_bag_and_multi_bag_close_strip_hide_never_raises_container_open_error(self):
        # Case A: Single bag (Bag 0) open -> open Oozing Bag -> close Bag 0 hides strip immediately
        bags_single = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE, is_lootable=True),
            ],
        }
        h1 = _make_stateful_town_harness(
            bags_by_idx=bags_single,
            bag_slots=(16, 0, 0, 0, 0),
            open_bags_mask_start=1,
            open_loot_drops={(0, 2): [dict(item_id=3299, quality=0, count=1, unit_sell_price=48, flags=0)]},
        )
        hidden_polls_1 = self._wrap_strip_hide_on_all_bags_closed(h1)

        with mock.patch('wowclient.town.click_named_button', side_effect=h1.fake_click_named_button):
            r1 = open_bag_loot_containers(h1.rt, scanner=h1.scanner, open_confirm_s=0.15)

        self.assertEqual(r1['result'], 'opened_containers', r1)
        self.assertEqual(r1['status'], 'opened')
        self.assertIsNone(r1['stop_reason'])
        self.assertEqual([c['item_id'] for c in r1['containers_opened']], [20768])
        # Zero polls attempted against the hidden strip after closing the last open bag!
        self.assertEqual(hidden_polls_1[0], 0)

        # Case B: Multi-bag (Bag 0 + Bag 1) -> closing Bag 0 hides strip BEFORE Bag 1 opens!
        bags_multi = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=20768, quality=2, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
            1: [
                dict(bag=1, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=5523, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h2 = _make_stateful_town_harness(
            bags_by_idx=bags_multi,
            bag_slots=(16, 16, 0, 0, 0),
            open_bags_mask_start=1,
            open_loot_drops={
                (0, 2): [dict(item_id=3299, quality=0, count=1, unit_sell_price=48, flags=0)],
                (1, 1): [dict(item_id=5503, quality=0, count=1, unit_sell_price=15, flags=0)],
            },
        )
        hidden_polls_2 = self._wrap_strip_hide_on_all_bags_closed(h2)

        with mock.patch('wowclient.town.click_named_button', side_effect=h2.fake_click_named_button), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h2.fake_interact):
            rec2 = vendor_sell_junk(
                h2.rt,
                already_open=False,
                scanner=h2.scanner,
                confirm_timeout_s=0.2,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec2['result'], 'sold_junk', rec2)
        self.assertEqual([c['item_id'] for c in rec2['containers_opened']], [20768, 5523])
        self.assertEqual(rec2['container_open_summary']['status'], 'opened')
        self.assertIsNone(rec2['container_open_summary']['stop_reason'])
        self.assertEqual(rec2['receipt']['status'], 'ok', rec2['receipt'])
        self.assertEqual(hidden_polls_2[0], 0)

        # Case C: Container ONLY in Bag 1 while Bag 0 woke strip -> closing Bag 0 hides strip before opening Bag 1!
        bags_bag1_only = {
            0: [],
            1: [
                dict(bag=1, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=20767, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h3 = _make_stateful_town_harness(
            bags_by_idx=bags_bag1_only,
            bag_slots=(16, 16, 0, 0, 0),
            open_bags_mask_start=1,
        )
        hidden_polls_3 = self._wrap_strip_hide_on_all_bags_closed(h3)
        with mock.patch('wowclient.town.click_named_button', side_effect=h3.fake_click_named_button):
            r3 = open_bag_loot_containers(h3.rt, scanner=h3.scanner, open_confirm_s=0.15)

        self.assertEqual(r3['result'], 'opened_containers', r3)
        self.assertEqual([c['item_id'] for c in r3['containers_opened']], [20767])
        self.assertEqual(hidden_polls_3[0], 0)

    def test_hr040_unexpected_strip_hide_timeout_after_bag_close_treated_as_closed(self):
        # Simulate WotLK behavior where Bag 0 & Bag 2 are both open, and toggling Bag 0 closes ALL bags,
        # so expected_open_mask still has bit 2 set and read_merchant_status hits builtin_town_strip_timeout.
        bags_init = {
            0: [],
            1: [
                dict(bag=1, slot=1, item_idx=16, raw_x=1205, raw_y=210, item_id=20766, quality=1, count=1, unit_sell_price=0, flags=ITEM_FLAG_LOOTABLE),
            ],
        }
        h = _make_stateful_town_harness(
            bags_by_idx=bags_init,
            bag_slots=(16, 16, 16, 0, 0),
            open_bags_mask_start=0b00101,  # Bag 0 and Bag 2 both open
        )
        orig_click = h.fake_click_named_button

        def _click_backpack_closes_all(runtime, target_xy, button_name, **kw):
            res = orig_click(runtime, target_xy, button_name, **kw)
            if button_name == 'MainMenuBarBackpackButton':
                # Also close Bag 2 simultaneously (WotLK CloseAllBags behavior)
                st_cur = h.scanner.read_merchant_status()
                if st_cur['open_bags_mask'] & (1 << 2):
                    orig_click(runtime, target_xy, 'CharacterBag1Slot', **kw)
            return res

        # Wrap read_merchant_status to raise builtin_town_strip_timeout when all bags are closed
        self._wrap_strip_hide_on_all_bags_closed(h)
        # Re-bind _click_backpack_closes_all without triggering strict check during close
        orig_click2 = h.fake_click_named_button

        def _click_backpack_closes_both(runtime, target_xy, button_name, **kw):
            res = orig_click2(runtime, target_xy, button_name, **kw)
            if button_name == 'MainMenuBarBackpackButton':
                orig_click2(runtime, target_xy, 'CharacterBag1Slot', **kw)
            return res

        with mock.patch('wowclient.town.click_named_button', side_effect=_click_backpack_closes_both):
            r = open_bag_loot_containers(h.rt, scanner=h.scanner, open_confirm_s=0.15)

        self.assertEqual(r['result'], 'opened_containers', r)
        self.assertEqual([c['item_id'] for c in r['containers_opened']], [20766])

    def test_vendor_sell_junk_receipt_degraded_on_container_open_error_or_repair_failure(self):
        # 1. Container open fails with container_open_error while selling succeeds -> receipt.status == 'degraded'
        bags_junk = {
            0: [
                dict(bag=0, slot=2, item_idx=15, raw_x=1240, raw_y=210, item_id=3299, quality=0, count=2, unit_sell_price=48, flags=0),
            ],
        }
        h1 = _make_stateful_town_harness(
            bags_by_idx=bags_junk,
            bag_slots=(16, 0, 0, 0, 0),
            repair_cost=0,
        )
        fake_open_err = {
            'result': 'container_open_error:boom',
            'status': 'stopped',
            'stop_reason': 'container_open_error:boom',
            'containers_opened': [],
            'container_open_attempts': 0,
            'container_open_skipped': [],
            'final': h1.rt.read(),
            'elapsed_s': 0.2,
        }
        with mock.patch('wowclient.town.open_bag_loot_containers', return_value=fake_open_err), \
             mock.patch('wowclient.town.click_named_button', side_effect=h1.fake_click_named_button), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h1.fake_interact):
            rec1 = vendor_sell_junk(
                h1.rt,
                already_open=False,
                scanner=h1.scanner,
                confirm_timeout_s=0.2,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec1['result'], 'sold_junk')
        self.assertEqual(rec1['receipt']['action'], 'vendor_sell_junk')
        self.assertEqual(rec1['receipt']['status'], 'degraded', rec1['receipt'])
        by_name1 = {sc['name']: sc for sc in rec1['receipt']['subchecks']}
        self.assertFalse(by_name1['open_containers']['ok'])
        self.assertFalse(by_name1['open_containers']['required'])
        self.assertTrue(by_name1['sell_junk']['ok'])
        self.assertTrue(by_name1['sell_junk']['required'])
        self.assertTrue(by_name1['repair']['ok'])

        # 2. Repair fails (MerchantRepairAllButton ok=False with repair_cost > 0) while selling succeeds -> degraded!
        h2 = _make_stateful_town_harness(
            bags_by_idx=bags_junk,
            bag_slots=(16, 0, 0, 0, 0),
            repair_cost=250,
        )
        orig_click2 = h2.fake_click_named_button

        def _fail_repair_click(runtime, target_xy, button_name, **kw):
            if button_name == 'MerchantRepairAllButton':
                return dict(ok=False, reason='timeout', button_name=button_name, state=runtime.read())
            return orig_click2(runtime, target_xy, button_name, **kw)

        with mock.patch('wowclient.town.click_named_button', side_effect=_fail_repair_click), \
             mock.patch('wowclient.town.interact_with_target_npc', side_effect=h2.fake_interact):
            rec2 = vendor_sell_junk(
                h2.rt,
                already_open=False,
                open_containers=False,
                do_repair=True,
                scanner=h2.scanner,
                confirm_timeout_s=0.2,
                lease_type=_DummyLease,
            )

        self.assertEqual(rec2['result'], 'sold_junk')
        self.assertEqual(rec2['receipt']['status'], 'degraded', rec2['receipt'])
        by_name2 = {sc['name']: sc for sc in rec2['receipt']['subchecks']}
        self.assertTrue(by_name2['open_containers']['ok'])
        self.assertTrue(by_name2['sell_junk']['ok'])
        self.assertFalse(by_name2['repair']['ok'])
        self.assertFalse(by_name2['repair']['required'])
        self.assertEqual(by_name2['repair']['metrics']['repair_cost'], 250)

        # 3. Selling fails (merchant interact fails) -> receipt.status == 'failed'!
        h3 = _make_stateful_town_harness(bags_by_idx=bags_junk, bag_slots=(16, 0, 0, 0, 0))
        with mock.patch(
            'wowclient.town.interact_with_target_npc',
            return_value=dict(ok=False, reason='npc_not_found', state=h3.rt.read()),
        ):
            rec3 = vendor_sell_junk(
                h3.rt,
                already_open=False,
                open_containers=False,
                scanner=h3.scanner,
                lease_type=_DummyLease,
            )
        self.assertEqual(rec3['result'], 'interact_npc_not_found')
        self.assertEqual(rec3['receipt']['status'], 'failed', rec3['receipt'])
        by_name3 = {sc['name']: sc for sc in rec3['receipt']['subchecks']}
        self.assertFalse(by_name3['sell_junk']['ok'])
        self.assertTrue(by_name3['sell_junk']['required'])


if __name__ == '__main__':
    unittest.main()
