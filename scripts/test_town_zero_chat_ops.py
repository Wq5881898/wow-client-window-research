import os
import struct
import sys
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.town_probes_client import (
    BuiltinEquipProbe,
    BuiltinMailboxProbe,
    make_screen_click_adapter as client_make_screen_click_adapter,
    uiparent_to_screen_xy as client_uiparent_to_screen_xy,
)
from wowclient.town_probes_codec import (
    CURSOR_TYPE_ITEM,
    CURSOR_TYPE_NONE,
    PAPERDOLL_SLOT_WIDGETS,
    RO_STRIP_KIND_EQUIP_BAG_PAGE,
    RO_STRIP_KIND_EQUIP_STATUS,
    RO_STRIP_KIND_MAIL_ROW,
    RO_STRIP_KIND_MAIL_STATUS,
    RO_STRIP_KIND_OPEN_MAIL_ATTACH,
    RO_STRIP_KIND_PAPERDOLL_PAGE,
)
from wowclient.town_zero_chat_ops import (
    batch_equip_items_builtin,
    loot_mailbox_attachments_builtin,
    make_screen_click_adapter,
    uiparent_to_screen_xy,
)


# ---------------------------------------------------------------------------
# Binary packet builders matching WowProbeTown.lua / town_probes_codec.py
# ---------------------------------------------------------------------------

_MAIL_STATUS_STRUCT = struct.Struct("<BBHHBHBHHHHHHHHHH")
_MAIL_ROW_HEADER_STRUCT = struct.Struct("<HBBIIHHB")
_OPEN_MAIL_ATTACH_HEADER_STRUCT = struct.Struct("<HIHB")
_OPEN_MAIL_ATTACH_ENTRY_STRUCT = struct.Struct("<BHH")
_EQUIP_STATUS_STRUCT = struct.Struct("<BBBBBHHBIB5BHH")
_PAPERDOLL_ENTRY_STRUCT = struct.Struct("<BIHH")
_EQUIP_BAG_ENTRY_STRUCT = struct.Struct("<BBBBHHIB")


def _pack_mail_status(
    *,
    mail_open=True,
    open_mail_shown=False,
    num_items=1,
    total_items=1,
    page_num=1,
    open_mail_id=0,
    visible_rows=1,
    prev_xy=(0, 0),
    next_xy=(0, 0),
    close_xy=(395, 115),
    open_close_xy=(720, 115),
    open_money_xy=(0, 0),
):
    payload = _MAIL_STATUS_STRUCT.pack(
        1 if mail_open else 0,
        1 if open_mail_shown else 0,
        num_items,
        total_items,
        page_num,
        open_mail_id,
        visible_rows,
        prev_xy[0],
        prev_xy[1],
        next_xy[0],
        next_xy[1],
        close_xy[0],
        close_xy[1],
        open_close_xy[0],
        open_close_xy[1],
        open_money_xy[0],
        open_money_xy[1],
    )
    return (RO_STRIP_KIND_MAIL_STATUS, payload)


def _pack_mail_row(
    *,
    mail_idx,
    row_idx,
    has_item=1,
    money=0,
    cod=0,
    btn_xy=(220, 200),
    subject="Test Mail",
):
    subj_bytes = subject.encode("utf-8")[:60]
    payload = (
        _MAIL_ROW_HEADER_STRUCT.pack(
            mail_idx,
            row_idx,
            has_item,
            money,
            cod,
            btn_xy[0],
            btn_xy[1],
            len(subj_bytes),
        )
        + subj_bytes
    )
    return (RO_STRIP_KIND_MAIL_ROW, payload)


def _pack_open_mail_attach(*, open_mail_id, cod=0, attachments=()):
    attach_mask = 0
    buf = bytearray()
    for slot, rx, ry in attachments:
        attach_mask |= 1 << (slot - 1)
        buf.extend(_OPEN_MAIL_ATTACH_ENTRY_STRUCT.pack(slot, rx, ry))
    header = _OPEN_MAIL_ATTACH_HEADER_STRUCT.pack(
        open_mail_id, cod, attach_mask, len(attachments)
    )
    return (RO_STRIP_KIND_OPEN_MAIL_ATTACH, bytes(header) + bytes(buf))


def _pack_equip_status(
    *,
    char_shown=True,
    paperdoll_shown=True,
    merchant_shown=False,
    mail_shown=False,
    popup_shown=False,
    popup_xy=(0, 0),
    cursor_type=CURSOR_TYPE_NONE,
    cursor_item_id=0,
    open_bags_mask=0,
    bag_slots=(16, 12, 12, 0, 0),
    char_close_xy=(380, 95),
):
    payload = _EQUIP_STATUS_STRUCT.pack(
        1 if char_shown else 0,
        1 if paperdoll_shown else 0,
        1 if merchant_shown else 0,
        1 if mail_shown else 0,
        1 if popup_shown else 0,
        popup_xy[0],
        popup_xy[1],
        cursor_type,
        cursor_item_id,
        open_bags_mask,
        bag_slots[0],
        bag_slots[1],
        bag_slots[2],
        bag_slots[3],
        bag_slots[4],
        char_close_xy[0],
        char_close_xy[1],
    )
    return (RO_STRIP_KIND_EQUIP_STATUS, payload)


def _pack_paperdoll_pages(worn_map):
    """Pack slots 1..19 into the 3 standard KIND_PAPERDOLL_PAGE packets."""
    packets = []
    slot_groups = [range(1, 9), range(9, 17), range(17, 20)]
    for page_idx, group in enumerate(slot_groups, start=1):
        slot_ids = list(group)
        buf = bytearray([page_idx, 3, len(slot_ids)])
        for sid in slot_ids:
            worn_id = int(worn_map.get(sid, 0))
            rx, ry = 100 + sid * 10, 200 + sid * 5
            buf.extend(_PAPERDOLL_ENTRY_STRUCT.pack(sid, worn_id, rx, ry))
        packets.append((RO_STRIP_KIND_PAPERDOLL_PAGE, bytes(buf)))
    return packets


def _pack_equip_bag_pages(entries):
    if not entries:
        return [(RO_STRIP_KIND_EQUIP_BAG_PAGE, bytes([1, 1, 0]))]
    per_page = 5
    total_pages = (len(entries) + per_page - 1) // per_page
    packets = []
    for page_idx in range(1, total_pages + 1):
        chunk = entries[(page_idx - 1) * per_page : page_idx * per_page]
        buf = bytearray([page_idx, total_pages, len(chunk)])
        for e in chunk:
            rx, ry = e["raw_xy"]
            buf.extend(
                _EQUIP_BAG_ENTRY_STRUCT.pack(
                    e["bag"],
                    e["slot"],
                    e.get("frame_idx", 1),
                    e.get("item_idx", 1),
                    rx,
                    ry,
                    e["item_id"],
                    1 if e.get("locked", False) else 0,
                )
            )
        packets.append((RO_STRIP_KIND_EQUIP_BAG_PAGE, bytes(buf)))
    return packets


def _make_queue_reader(packets):
    queue = deque(packets)

    def _reader(accepted_kinds, *, timeout_s=0.0):
        while queue:
            kind, payload = queue.popleft()
            if kind in accepted_kinds:
                return (kind, payload)
        return None

    return _reader


# ---------------------------------------------------------------------------
# Stateful fake probes for multi-step interaction testing
# ---------------------------------------------------------------------------


class _FakeMailboxWorld:
    """Simulates multi-page WoW MailFrame + OpenMailFrame state for tests."""

    def __init__(
        self,
        pages,
        *,
        mail_open=True,
        close_xy=(395, 115),
        open_close_xy=(720, 115),
        bags_start=10,
    ):
        # pages: list of page dicts -> [{"rows": [...], "attachments": {mail_idx: {...}}}]
        self.pages = pages
        self.page_idx = 0
        self.mail_open = mail_open
        self.open_mail_shown = False
        self.open_mail_id = 0
        self.close_xy = close_xy
        self.open_close_xy = open_close_xy
        self.bag_items = bags_start
        self.clicks = []
        self.escapes = 0
        self.sleeps = []
        self.close_button_fails = False

    def _current_page(self):
        return self.pages[self.page_idx]

    def read_status(self):
        if not self.mail_open:
            return {
                "kind": RO_STRIP_KIND_MAIL_STATUS,
                "mail_open": False,
                "open_mail_shown": False,
                "num_items": 0,
                "total_items": 0,
                "page_num": 1,
                "open_mail_id": 0,
                "visible_rows": 0,
                "prev_xy": (0, 0),
                "next_xy": (0, 0),
                "close_xy": (0, 0),
                "open_close_xy": (0, 0),
                "open_money_xy": (0, 0),
            }
        page = self._current_page()
        has_next = self.page_idx + 1 < len(self.pages)
        return {
            "kind": RO_STRIP_KIND_MAIL_STATUS,
            "mail_open": True,
            "open_mail_shown": self.open_mail_shown,
            "num_items": len(page["rows"]),
            "total_items": sum(len(p["rows"]) for p in self.pages),
            "page_num": self.page_idx + 1,
            "open_mail_id": self.open_mail_id,
            "visible_rows": len(page["rows"]),
            "prev_xy": (140, 420) if self.page_idx > 0 else (0, 0),
            "next_xy": (380, 420) if has_next else (0, 0),
            "close_xy": self.close_xy,
            "open_close_xy": self.open_close_xy,
            "open_money_xy": (0, 0),
        }

    def read_visible_rows(self, status=None):
        if not self.mail_open:
            return []
        return [dict(r) for r in self._current_page()["rows"]]

    def read_open_mail_attachments(self):
        if not self.open_mail_shown:
            return None
        att_info = self._current_page()["attachments"].get(self.open_mail_id)
        if att_info is None:
            return None
        return {
            "kind": RO_STRIP_KIND_OPEN_MAIL_ATTACH,
            "open_mail_id": self.open_mail_id,
            "cod": att_info.get("cod", 0),
            "attach_mask": sum(1 << (a["attach_slot"] - 1) for a in att_info["items"]),
            "count": len(att_info["items"]),
            "attachments": [dict(a) for a in att_info["items"]],
        }

    def click_raw(self, xy, label):
        self.clicks.append((tuple(xy), label))
        if label.startswith("MailItem") and label.endswith("Button"):
            row_idx = int(label[len("MailItem") : -len("Button")])
            for row in self._current_page()["rows"]:
                if row["row_idx"] == row_idx:
                    self.open_mail_shown = True
                    self.open_mail_id = row["mail_idx"]
                    return True
            return False
        if label.startswith("OpenMailAttachmentButton"):
            slot = int(label[len("OpenMailAttachmentButton") :])
            att_info = self._current_page()["attachments"][self.open_mail_id]
            att_info["items"] = [a for a in att_info["items"] if a["attach_slot"] != slot]
            self.bag_items += 1
            if not att_info["items"] and att_info.get("auto_close", False):
                self.open_mail_shown = False
                self.open_mail_id = 0
            return True
        if label == "OpenMailCloseButton":
            self.open_mail_shown = False
            self.open_mail_id = 0
            return True
        if label == "InboxNextPageButton":
            if self.page_idx + 1 < len(self.pages):
                self.page_idx += 1
                self.open_mail_shown = False
                self.open_mail_id = 0
                return True
            return False
        if label == "InboxCloseButton":
            if self.close_button_fails:
                return False
            self.mail_open = False
            self.open_mail_shown = False
            return True
        return True

    def read_state(self):
        return {"bag_items": self.bag_items, "dead": False, "combat": False, "game_menu": False}

    def escape(self):
        self.escapes += 1
        self.mail_open = False
        self.open_mail_shown = False

    def sleep(self, dt):
        self.sleeps.append(dt)


class _FakeEquipWorld:
    """Simulates WoW CharacterFrame, bags, BoE popup, and cursor state."""

    def __init__(
        self,
        *,
        worn=None,
        bag_items=None,
        char_shown=False,
        merchant_shown=False,
        mail_shown=False,
        escape_closes_unsafe=True,
        boe_item_ids=(),
        fail_equip_ids=(),
        stuck_cursor_ids=(),
        auto_slot_map=None,
        locked_once_ids=(),
    ):
        self.worn = dict(worn or {})
        # bag_items: list of {"bag": int, "slot": int, "item_id": int, "raw_xy": (x, y), "frame_idx": int, "item_idx": int}
        self.bag_items = [dict(e) for e in (bag_items or [])]
        self.char_shown = char_shown
        self.merchant_shown = merchant_shown
        self.mail_shown = mail_shown
        self.escape_closes_unsafe = escape_closes_unsafe
        self.boe_item_ids = set(boe_item_ids)
        self.fail_equip_ids = set(fail_equip_ids)
        self.stuck_cursor_ids = set(stuck_cursor_ids)
        self.auto_slot_map = dict(auto_slot_map or {})
        self.locked_once_ids = set(locked_once_ids)

        self.open_bags = set()
        self.max_simultaneous_open_bags = 0
        self.bag_toggle_history = []
        self.char_toggles = 0
        self.escapes = 0
        self.left_clicks = []
        self.right_clicks = []
        self.popup_confirms = []
        self.sleeps = []

        self.popup_shown = False
        self.popup_xy = (512, 340)
        self._pending_boe = None  # (item_id, target_slot, bag_entry)
        self.cursor_type = CURSOR_TYPE_NONE
        self.cursor_item_id = 0
        self._cursor_entry = None

    def read_status(self):
        if not self.char_shown and not self.merchant_shown and not self.mail_shown and not self.popup_shown:
            return None
        mask = 0
        for b in self.open_bags:
            mask |= 1 << b
        return {
            "kind": RO_STRIP_KIND_EQUIP_STATUS,
            "char_shown": self.char_shown,
            "paperdoll_shown": self.char_shown,
            "merchant_shown": self.merchant_shown,
            "mail_shown": self.mail_shown,
            "popup_shown": self.popup_shown,
            "popup_xy": self.popup_xy if self.popup_shown else (0, 0),
            "cursor_type": self.cursor_type,
            "cursor_item_id": self.cursor_item_id,
            "open_bags_mask": mask,
            "bag_slots": [16, 12, 12, 0, 0],
            "char_close_xy": (380, 95) if self.char_shown else (0, 0),
        }

    def read_paperdoll(self):
        result = {}
        for sid in range(1, 20):
            worn_id = int(self.worn.get(sid, 0))
            result[sid] = {
                "slot_id": sid,
                "worn_item_id": worn_id,
                "item_id": worn_id,
                "raw_xy": (100 + sid * 10, 200 + sid * 5),
                "widget_name": PAPERDOLL_SLOT_WIDGETS[sid],
            }
        return result

    def read_equippable_bag_items(self):
        out = []
        for e in self.bag_items:
            is_open = e["bag"] in self.open_bags
            locked = False
            if is_open and e["item_id"] in self.locked_once_ids:
                locked = True
                self.locked_once_ids.remove(e["item_id"])
            out.append(
                {
                    "bag": e["bag"],
                    "slot": e["slot"],
                    "frame_idx": e.get("frame_idx", 1) if is_open else 0,
                    "item_idx": e.get("item_idx", e["slot"]),
                    "raw_xy": e["raw_xy"] if is_open else (0, 0),
                    "item_id": e["item_id"],
                    "locked": locked,
                }
            )
        return out

    def toggle_char(self):
        self.char_toggles += 1
        self.char_shown = not self.char_shown

    def toggle_bag(self, bag_idx):
        self.bag_toggle_history.append(bag_idx)
        if bag_idx in self.open_bags:
            self.open_bags.remove(bag_idx)
        else:
            self.open_bags.add(bag_idx)
        self.max_simultaneous_open_bags = max(
            self.max_simultaneous_open_bags, len(self.open_bags)
        )

    def escape(self):
        self.escapes += 1
        if self.escape_closes_unsafe:
            self.merchant_shown = False
            self.mail_shown = False

    def _finish_equip(self, item_id, target_slot, bag_entry):
        if item_id in self.fail_equip_ids:
            return
        if target_slot is None:
            target_slot = self.auto_slot_map.get(item_id, 5)
            if isinstance(target_slot, list):
                # Pick first free slot in list, else first slot.
                chosen = next((s for s in target_slot if not self.worn.get(s)), target_slot[0])
                target_slot = chosen
        self.worn[target_slot] = item_id
        if bag_entry in self.bag_items:
            self.bag_items.remove(bag_entry)

    def right_click_raw(self, raw_xy, item_id):
        assert len(self.open_bags) <= 1, f"Multiple bags open simultaneously: {self.open_bags}"
        self.right_clicks.append((tuple(raw_xy), item_id))
        entry = next(
            (e for e in self.bag_items if e["bag"] in self.open_bags and tuple(e["raw_xy"]) == tuple(raw_xy) and e["item_id"] == item_id),
            None,
        )
        if entry is None:
            return False
        if item_id in self.stuck_cursor_ids:
            self.cursor_type = CURSOR_TYPE_ITEM
            self.cursor_item_id = item_id
            self._cursor_entry = entry
            return True
        if item_id in self.boe_item_ids:
            self.popup_shown = True
            self._pending_boe = (item_id, None, entry)
            return True
        self._finish_equip(item_id, None, entry)
        return True

    def click_raw(self, raw_xy, label):
        self.left_clicks.append((tuple(raw_xy), label))
        if label == "StaticPopup1Button1":
            self.confirm_popup(raw_xy)
            return True
        # Clicking a bag slot either picks up item or returns stuck cursor item.
        if label.startswith("ContainerFrame") or label.startswith("Bag"):
            if self.cursor_type == CURSOR_TYPE_ITEM:
                self.cursor_type = CURSOR_TYPE_NONE
                self.cursor_item_id = 0
                self._cursor_entry = None
                return True
            entry = next(
                (e for e in self.bag_items if e["bag"] in self.open_bags and tuple(e["raw_xy"]) == tuple(raw_xy)),
                None,
            )
            if entry is not None:
                self.cursor_type = CURSOR_TYPE_ITEM
                self.cursor_item_id = entry["item_id"]
                self._cursor_entry = entry
                return True
            return False
        # Clicking a paperdoll slot drops cursor item onto that slot.
        for sid, widget_name in PAPERDOLL_SLOT_WIDGETS.items():
            if label == widget_name and self.cursor_type == CURSOR_TYPE_ITEM:
                entry = self._cursor_entry
                iid = self.cursor_item_id
                if iid in self.stuck_cursor_ids:
                    # Leave item stuck on cursor to test recovery!
                    return True
                self.cursor_type = CURSOR_TYPE_NONE
                self.cursor_item_id = 0
                self._cursor_entry = None
                if iid in self.boe_item_ids:
                    self.popup_shown = True
                    self._pending_boe = (iid, sid, entry)
                else:
                    self._finish_equip(iid, sid, entry)
                return True
        return True

    def confirm_popup(self, popup_xy):
        self.popup_confirms.append(tuple(popup_xy))
        if self.popup_shown and self._pending_boe is not None:
            iid, slot, entry = self._pending_boe
            self.popup_shown = False
            self._pending_boe = None
            self._finish_equip(iid, slot, entry)

    def sleep(self, dt):
        self.sleeps.append(dt)


# ---------------------------------------------------------------------------
# Tests for loot_mailbox_attachments_builtin
# ---------------------------------------------------------------------------


class TestLootMailboxAttachmentsBuiltin(unittest.TestCase):
    def test_multi_attachment_looting_with_real_builtin_mailbox_probe(self):
        packets = [
            # Initial read_status -> MailFrame open, 1 visible row
            _pack_mail_status(mail_open=True, visible_rows=1, close_xy=(395, 115)),
            # read_visible_rows -> 1 matching row with 3 attachments
            _pack_mail_row(
                mail_idx=1, row_idx=1, has_item=3, cod=0, btn_xy=(220, 210), subject="Gear Pack"
            ),
            # Poll read_status after clicking MailItem1Button -> OpenMailFrame shown
            _pack_mail_status(
                mail_open=True,
                open_mail_shown=True,
                open_mail_id=1,
                visible_rows=1,
                close_xy=(395, 115),
                open_close_xy=(720, 115),
            ),
            # read_open_mail_attachments -> 3 attachments
            _pack_open_mail_attach(
                open_mail_id=1,
                cod=0,
                attachments=[(1, 520, 310), (2, 560, 310), (3, 600, 310)],
            ),
            # Post-loot read_status -> OpenMailFrame still open (mail has body text)
            _pack_mail_status(
                mail_open=True,
                open_mail_shown=True,
                open_mail_id=1,
                visible_rows=1,
                close_xy=(395, 115),
                open_close_xy=(720, 115),
            ),
        ]
        probe = BuiltinMailboxProbe(_make_queue_reader(packets))
        clicks = []
        bag_count = {"n": 10}

        def _click(xy, label):
            clicks.append((xy, label))
            if label.startswith("OpenMailAttachmentButton"):
                bag_count["n"] += 1
            return True

        res = loot_mailbox_attachments_builtin(
            probe,
            click_raw_fn=_click,
            read_state_fn=lambda: {"bag_items": bag_count["n"]},
            close_mail_after=True,
        )

        self.assertEqual(
            set(res.keys()),
            {"ok", "reason", "bags_before", "bags_after", "items_looted", "passes", "mode"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reason"], "looted_mail_items")
        self.assertEqual(res["bags_before"], 10)
        self.assertEqual(res["bags_after"], 13)
        self.assertEqual(res["items_looted"], 3)
        self.assertEqual(res["mode"], "builtin_addon")
        self.assertEqual(len(res["passes"]), 1)
        self.assertEqual(
            clicks,
            [
                ((220, 210), "MailItem1Button"),
                ((520, 310), "OpenMailAttachmentButton1"),
                ((560, 310), "OpenMailAttachmentButton2"),
                ((600, 310), "OpenMailAttachmentButton3"),
                ((720, 115), "OpenMailCloseButton"),
                ((395, 115), "InboxCloseButton"),
            ],
        )

    def test_bodyless_mail_auto_close_skips_open_close_button(self):
        world = _FakeMailboxWorld(
            pages=[
                {
                    "rows": [
                        {
                            "mail_idx": 1,
                            "row_idx": 1,
                            "has_item": 2,
                            "cod": 0,
                            "btn_xy": (220, 210),
                            "subject": "AutoClose",
                        }
                    ],
                    "attachments": {
                        1: {
                            "cod": 0,
                            "auto_close": True,
                            "items": [
                                {"attach_slot": 1, "raw_xy": (520, 310)},
                                {"attach_slot": 2, "raw_xy": (560, 310)},
                            ],
                        }
                    },
                }
            ]
        )
        res = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=world.read_state,
            close_mail_after=True,
            sleep_fn=world.sleep,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["items_looted"], 2)
        labels = [lbl for _, lbl in world.clicks]
        self.assertNotIn("OpenMailCloseButton", labels)
        self.assertIn("InboxCloseButton", labels)

    def test_cod_and_itemless_rows_skipped_plus_open_mail_cod_recheck(self):
        # Row 1: COD -> excluded by find_matching_rows
        # Row 2: itemless -> excluded by find_matching_rows
        # Row 3: valid -> looted (1 item)
        # Row 4: row says cod=0, but OpenMailAttach reports cod=9999 -> MUST NOT click attachment
        world = _FakeMailboxWorld(
            pages=[
                {
                    "rows": [
                        {
                            "mail_idx": 1,
                            "row_idx": 1,
                            "has_item": 1,
                            "cod": 5000,
                            "btn_xy": (220, 210),
                            "subject": "COD Trap",
                        },
                        {
                            "mail_idx": 2,
                            "row_idx": 2,
                            "has_item": 0,
                            "cod": 0,
                            "btn_xy": (220, 250),
                            "subject": "Plain Letter",
                        },
                        {
                            "mail_idx": 3,
                            "row_idx": 3,
                            "has_item": 1,
                            "cod": 0,
                            "btn_xy": (220, 290),
                            "subject": "Free Sword",
                        },
                        {
                            "mail_idx": 4,
                            "row_idx": 4,
                            "has_item": 1,
                            "cod": 0,
                            "btn_xy": (220, 330),
                            "subject": "Delayed COD",
                        },
                    ],
                    "attachments": {
                        3: {
                            "cod": 0,
                            "items": [{"attach_slot": 1, "raw_xy": (520, 310)}],
                        },
                        4: {
                            "cod": 9999,
                            "items": [{"attach_slot": 1, "raw_xy": (520, 350)}],
                        },
                    },
                }
            ]
        )
        res = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=world.read_state,
            close_mail_after=False,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["items_looted"], 1)
        labels = [lbl for _, lbl in world.clicks]
        self.assertNotIn("MailItem1Button", labels)
        self.assertNotIn("MailItem2Button", labels)
        self.assertIn("MailItem3Button", labels)
        self.assertIn("MailItem4Button", labels)
        # Only attachment from mail 3 (at (520, 310)) was clicked; mail 4's (520, 350) was NOT.
        attach_clicks = [xy for xy, lbl in world.clicks if lbl.startswith("OpenMailAttachmentButton")]
        self.assertEqual(attach_clicks, [(520, 310)])
        self.assertFalse(world.open_mail_shown)

    def test_subject_filter_matches_substring_and_iterable(self):
        world = _FakeMailboxWorld(
            pages=[
                {
                    "rows": [
                        {
                            "mail_idx": 1,
                            "row_idx": 1,
                            "has_item": 1,
                            "cod": 0,
                            "btn_xy": (220, 210),
                            "subject": "拍卖行: 蓝装",
                        },
                        {
                            "mail_idx": 2,
                            "row_idx": 2,
                            "has_item": 1,
                            "cod": 0,
                            "btn_xy": (220, 250),
                            "subject": "新手装备补给",
                        },
                        {
                            "mail_idx": 3,
                            "row_idx": 3,
                            "has_item": 1,
                            "cod": 0,
                            "btn_xy": (220, 290),
                            "subject": "AH Refund",
                        },
                    ],
                    "attachments": {
                        1: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]},
                        2: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 320)}]},
                        3: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 330)}]},
                    },
                }
            ]
        )
        res = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=world.read_state,
            subject_filter=["装备", "AH"],
            close_mail_after=False,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["items_looted"], 2)
        opened = [lbl for _, lbl in world.clicks if lbl.startswith("MailItem")]
        self.assertEqual(opened, ["MailItem2Button", "MailItem3Button"])

    def test_page_advance_across_multiple_pages_and_max_passes(self):
        def _make_world():
            return _FakeMailboxWorld(
                pages=[
                    {
                        "rows": [
                            {
                                "mail_idx": 1,
                                "row_idx": 1,
                                "has_item": 1,
                                "cod": 0,
                                "btn_xy": (220, 210),
                                "subject": "Page1",
                            }
                        ],
                        "attachments": {
                            1: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]}
                        },
                    },
                    {
                        "rows": [
                            {
                                "mail_idx": 8,
                                "row_idx": 1,
                                "has_item": 2,
                                "cod": 0,
                                "btn_xy": (220, 210),
                                "subject": "Page2",
                            }
                        ],
                        "attachments": {
                            8: {
                                "cod": 0,
                                "items": [
                                    {"attach_slot": 1, "raw_xy": (520, 310)},
                                    {"attach_slot": 2, "raw_xy": (560, 310)},
                                ],
                            }
                        },
                    },
                    {
                        "rows": [
                            {
                                "mail_idx": 15,
                                "row_idx": 1,
                                "has_item": 1,
                                "cod": 0,
                                "btn_xy": (220, 210),
                                "subject": "Page3",
                            }
                        ],
                        "attachments": {
                            15: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]}
                        },
                    },
                ]
            )

        # All 3 pages looted when max_passes=5
        world = _make_world()
        res = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=world.read_state,
            max_passes=5,
            close_mail_after=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["items_looted"], 4)
        self.assertEqual(len(res["passes"]), 3)
        next_clicks = [lbl for _, lbl in world.clicks if lbl == "InboxNextPageButton"]
        self.assertEqual(len(next_clicks), 2)

        # Capped at max_passes=2
        world2 = _make_world()
        res2 = loot_mailbox_attachments_builtin(
            world2,
            click_raw_fn=world2.click_raw,
            read_state_fn=world2.read_state,
            max_passes=2,
            close_mail_after=False,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["items_looted"], 3)
        self.assertEqual(len(res2["passes"]), 2)
        self.assertEqual(
            [lbl for _, lbl in world2.clicks if lbl == "InboxNextPageButton"],
            ["InboxNextPageButton"],
        )

    def test_mail_not_open_returns_exact_shape(self):
        # Case 1: read_status() returns None
        probe_none = BuiltinMailboxProbe(_make_queue_reader([]))
        clicks = []
        res_none = loot_mailbox_attachments_builtin(
            probe_none,
            click_raw_fn=lambda xy, lbl: clicks.append((xy, lbl)),
            read_state_fn=lambda: {"bag_items": 7},
        )
        self.assertEqual(
            res_none,
            {
                "ok": False,
                "reason": "mail_not_open",
                "bags_before": 7,
                "bags_after": 7,
                "items_looted": 0,
                "passes": [],
                "mode": "builtin_addon",
            },
        )
        self.assertEqual(clicks, [])

        # Case 2: read_status() returns mail_open=False
        world = _FakeMailboxWorld(pages=[], mail_open=False, bags_start=4)
        res_closed = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=world.read_state,
        )
        self.assertFalse(res_closed["ok"])
        self.assertEqual(res_closed["reason"], "mail_not_open")
        self.assertEqual(res_closed["bags_before"], 4)
        self.assertEqual(res_closed["bags_after"], 4)
        self.assertEqual(world.clicks, [])

    def test_close_mail_after_flag_and_escape_fallback(self):
        base_page = {
            "rows": [
                {
                    "mail_idx": 1,
                    "row_idx": 1,
                    "has_item": 1,
                    "cod": 0,
                    "btn_xy": (220, 210),
                    "subject": "Loot",
                }
            ],
            "attachments": {
                1: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]}
            },
        }

        # close_mail_after=False -> stays open, no InboxCloseButton, no escape
        w1 = _FakeMailboxWorld(pages=[{"rows": list(base_page["rows"]), "attachments": {1: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]}}}])
        loot_mailbox_attachments_builtin(
            w1,
            click_raw_fn=w1.click_raw,
            read_state_fn=w1.read_state,
            close_mail_after=False,
            escape_fn=w1.escape,
        )
        self.assertTrue(w1.mail_open)
        self.assertEqual(w1.escapes, 0)
        self.assertNotIn("InboxCloseButton", [lbl for _, lbl in w1.clicks])

        # close_mail_after=True with close_xy=(0, 0) -> falls back to escape_fn
        w2 = _FakeMailboxWorld(
            pages=[{"rows": list(base_page["rows"]), "attachments": {1: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]}}}],
            close_xy=(0, 0),
        )
        loot_mailbox_attachments_builtin(
            w2,
            click_raw_fn=w2.click_raw,
            read_state_fn=w2.read_state,
            close_mail_after=True,
            escape_fn=w2.escape,
        )
        self.assertFalse(w2.mail_open)
        self.assertEqual(w2.escapes, 1)
        self.assertNotIn("InboxCloseButton", [lbl for _, lbl in w2.clicks])

        # close_mail_after=True when InboxCloseButton click fails -> falls back to escape_fn
        w3 = _FakeMailboxWorld(
            pages=[{"rows": list(base_page["rows"]), "attachments": {1: {"cod": 0, "items": [{"attach_slot": 1, "raw_xy": (520, 310)}]}}}],
            close_xy=(395, 115),
        )
        w3.close_button_fails = True
        loot_mailbox_attachments_builtin(
            w3,
            click_raw_fn=w3.click_raw,
            read_state_fn=w3.read_state,
            close_mail_after=True,
            escape_fn=w3.escape,
        )
        self.assertFalse(w3.mail_open)
        self.assertEqual(w3.escapes, 1)
        self.assertIn("InboxCloseButton", [lbl for _, lbl in w3.clicks])

    def test_unsafe_state_aborts_immediately(self):
        world = _FakeMailboxWorld(pages=[])
        res = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=lambda: {"bag_items": 5, "combat": True},
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "unsafe_state")
        self.assertEqual(res["items_looted"], 0)
        self.assertEqual(res["mode"], "builtin_addon")
        self.assertEqual(world.clicks, [])

    def test_expected_item_count_early_stop(self):
        world = _FakeMailboxWorld(
            pages=[
                {
                    "rows": [
                        {
                            "mail_idx": 1,
                            "row_idx": 1,
                            "has_item": 4,
                            "cod": 0,
                            "btn_xy": (220, 210),
                            "subject": "Many Items",
                        }
                    ],
                    "attachments": {
                        1: {
                            "cod": 0,
                            "items": [
                                {"attach_slot": 1, "raw_xy": (520, 310)},
                                {"attach_slot": 2, "raw_xy": (560, 310)},
                                {"attach_slot": 3, "raw_xy": (600, 310)},
                                {"attach_slot": 4, "raw_xy": (640, 310)},
                            ],
                        }
                    },
                }
            ]
        )
        res = loot_mailbox_attachments_builtin(
            world,
            click_raw_fn=world.click_raw,
            read_state_fn=world.read_state,
            expected_item_count=2,
            close_mail_after=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reason"], "looted_expected_items")
        self.assertEqual(res["items_looted"], 2)
        attach_clicks = [lbl for _, lbl in world.clicks if lbl.startswith("OpenMailAttachmentButton")]
        self.assertEqual(attach_clicks, ["OpenMailAttachmentButton1", "OpenMailAttachmentButton2"])


# ---------------------------------------------------------------------------
# Tests for batch_equip_items_builtin
# ---------------------------------------------------------------------------


class TestBatchEquipItemsBuiltin(unittest.TestCase):
    def test_refuses_open_merchant_or_mail_unsafe_ui_open(self):
        bag_items = [{"bag": 0, "slot": 1, "item_id": 1001, "raw_xy": (640, 480)}]

        # 1. Merchant stays open even after escape_fn -> abort with unsafe_ui_open, 0 right-clicks
        w1 = _FakeEquipWorld(
            bag_items=bag_items,
            char_shown=True,
            merchant_shown=True,
            escape_closes_unsafe=False,
        )
        res1 = batch_equip_items_builtin(
            w1,
            [(1001, None)],
            click_raw_fn=w1.click_raw,
            right_click_raw_fn=w1.right_click_raw,
            toggle_char_fn=w1.toggle_char,
            toggle_bag_fn=w1.toggle_bag,
            close_ui_first=True,
            escape_fn=w1.escape,
        )
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["reason"], "unsafe_ui_open")
        self.assertEqual(res1["mode"], "builtin_addon")
        self.assertEqual(w1.escapes, 1)
        self.assertEqual(w1.right_clicks, [])
        self.assertEqual(w1.bag_toggle_history, [])

        # 2. Mail is open and escape_fn is None -> abort immediately
        w2 = _FakeEquipWorld(bag_items=bag_items, char_shown=True, mail_shown=True)
        res2 = batch_equip_items_builtin(
            w2,
            [(1001, None)],
            click_raw_fn=w2.click_raw,
            right_click_raw_fn=w2.right_click_raw,
            toggle_char_fn=w2.toggle_char,
            toggle_bag_fn=w2.toggle_bag,
            close_ui_first=True,
            escape_fn=None,
        )
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["reason"], "unsafe_ui_open")
        self.assertEqual(w2.right_clicks, [])

        # 3. close_ui_first=False while mail_shown=True -> still refuses without calling escape_fn
        w3 = _FakeEquipWorld(bag_items=bag_items, char_shown=True, mail_shown=True)
        res3 = batch_equip_items_builtin(
            w3,
            [(1001, None)],
            click_raw_fn=w3.click_raw,
            right_click_raw_fn=w3.right_click_raw,
            toggle_char_fn=w3.toggle_char,
            toggle_bag_fn=w3.toggle_bag,
            close_ui_first=False,
            escape_fn=w3.escape,
        )
        self.assertFalse(res3["ok"])
        self.assertEqual(res3["reason"], "unsafe_ui_open")
        self.assertEqual(w3.escapes, 0)
        self.assertEqual(w3.right_clicks, [])

        # 4. Merchant open initially, escape_fn closes it -> proceeds and equips safely!
        w4 = _FakeEquipWorld(
            bag_items=bag_items,
            char_shown=True,
            merchant_shown=True,
            escape_closes_unsafe=True,
            auto_slot_map={1001: 5},
        )
        res4 = batch_equip_items_builtin(
            w4,
            [(1001, None)],
            click_raw_fn=w4.click_raw,
            right_click_raw_fn=w4.right_click_raw,
            toggle_char_fn=w4.toggle_char,
            toggle_bag_fn=w4.toggle_bag,
            close_ui_first=True,
            escape_fn=w4.escape,
        )
        self.assertTrue(res4["ok"])
        self.assertEqual(res4["reason"], "batch_equipped")
        self.assertEqual(w4.escapes, 1)
        self.assertEqual(res4["equipped"], [(1001, None)])

    def test_idempotent_skip_already_worn_and_duplicate_item_ids(self):
        # All items already worn -> zero bag opens or clicks
        w1 = _FakeEquipWorld(
            worn={5: 1001, 11: 2001},
            bag_items=[{"bag": 0, "slot": 1, "item_id": 1001, "raw_xy": (640, 480)}],
            char_shown=False,
        )
        res1 = batch_equip_items_builtin(
            w1,
            [(1001, None), (2001, 11)],
            click_raw_fn=w1.click_raw,
            right_click_raw_fn=w1.right_click_raw,
            toggle_char_fn=w1.toggle_char,
            toggle_bag_fn=w1.toggle_bag,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["reason"], "all_already_equipped")
        self.assertEqual(res1["skipped"], [(1001, None), (2001, 11)])
        self.assertEqual(res1["equipped"], [])
        self.assertEqual(res1["missing"], [])
        self.assertEqual(res1["unverified"], [])
        self.assertEqual(w1.bag_toggle_history, [])
        self.assertEqual(w1.right_clicks, [])
        # Opened CharacterFrame once to read paperdoll, closed it at cleanup
        self.assertEqual(w1.char_toggles, 2)
        self.assertFalse(w1.char_shown)

        # Duplicate ring ID: one already worn in slot 11, second in bag 0 -> skip first, equip second to slot 12
        w2 = _FakeEquipWorld(
            worn={11: 5001},
            bag_items=[{"bag": 0, "slot": 2, "item_id": 5001, "raw_xy": (640, 480)}],
            char_shown=True,
            auto_slot_map={5001: [11, 12]},
        )
        res2 = batch_equip_items_builtin(
            w2,
            [(5001, None), (5001, None)],
            click_raw_fn=w2.click_raw,
            right_click_raw_fn=w2.right_click_raw,
            toggle_char_fn=w2.toggle_char,
            toggle_bag_fn=w2.toggle_bag,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["skipped"], [(5001, None)])
        self.assertEqual(res2["equipped"], [(5001, None)])
        self.assertEqual(w2.worn[11], 5001)
        self.assertEqual(w2.worn[12], 5001)
        self.assertEqual(w2.char_toggles, 0)

    def test_single_bag_grouping_opens_one_bag_at_a_time(self):
        world = _FakeEquipWorld(
            bag_items=[
                {"bag": 0, "slot": 1, "item_id": 1001, "raw_xy": (600, 400)},
                {"bag": 2, "slot": 4, "item_id": 1003, "raw_xy": (700, 450)},
                {"bag": 0, "slot": 3, "item_id": 1002, "raw_xy": (640, 400)},
            ],
            char_shown=False,
            auto_slot_map={1001: 1, 1002: 5, 1003: 7},
        )
        res = batch_equip_items_builtin(
            world,
            [(1001, None), (1003, None), (1002, None)],
            click_raw_fn=world.click_raw,
            right_click_raw_fn=world.right_click_raw,
            toggle_char_fn=world.toggle_char,
            toggle_bag_fn=world.toggle_bag,
            sleep_fn=world.sleep,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reason"], "batch_equipped")
        self.assertEqual(set(res["equipped"]), {(1001, None), (1002, None), (1003, None)})
        self.assertEqual(res["missing"], [])
        self.assertEqual(res["unverified"], [])
        # Strictly one bag open at a time: open 0 -> close 0 -> open 2 -> close 2
        self.assertEqual(world.max_simultaneous_open_bags, 1)
        self.assertEqual(world.bag_toggle_history, [0, 0, 2, 2])
        self.assertEqual(world.open_bags, set())
        self.assertFalse(world.char_shown)

    def test_boe_popup_confirm_callback_and_default_click_fallback(self):
        # 1. Explicit confirm_popup_fn provided
        w1 = _FakeEquipWorld(
            bag_items=[{"bag": 1, "slot": 2, "item_id": 3001, "raw_xy": (620, 460)}],
            char_shown=True,
            boe_item_ids={3001},
            auto_slot_map={3001: 16},
        )
        res1 = batch_equip_items_builtin(
            w1,
            [(3001, None)],
            click_raw_fn=w1.click_raw,
            right_click_raw_fn=w1.right_click_raw,
            toggle_char_fn=w1.toggle_char,
            toggle_bag_fn=w1.toggle_bag,
            confirm_popup_fn=w1.confirm_popup,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["equipped"], [(3001, None)])
        self.assertEqual(w1.popup_confirms, [(512, 340)])
        self.assertEqual(w1.worn[16], 3001)

        # 2. confirm_popup_fn=None -> falls back to click_raw_fn(popup_xy, 'StaticPopup1Button1')
        w2 = _FakeEquipWorld(
            bag_items=[{"bag": 1, "slot": 2, "item_id": 3002, "raw_xy": (620, 460)}],
            char_shown=True,
            boe_item_ids={3002},
            auto_slot_map={3002: 16},
        )
        res2 = batch_equip_items_builtin(
            w2,
            [(3002, None)],
            click_raw_fn=w2.click_raw,
            right_click_raw_fn=w2.right_click_raw,
            toggle_char_fn=w2.toggle_char,
            toggle_bag_fn=w2.toggle_bag,
            confirm_popup_fn=None,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["equipped"], [(3002, None)])
        self.assertIn(((512, 340), "StaticPopup1Button1"), w2.left_clicks)
        self.assertEqual(w2.worn[16], 3002)

    def test_explicit_slot_equip_and_stuck_cursor_recovery(self):
        # Explicit dual-ring placement into slot 12 (CharacterFinger1Slot)
        w1 = _FakeEquipWorld(
            worn={11: 4001},
            bag_items=[{"bag": 0, "slot": 5, "item_id": 4002, "raw_xy": (650, 470), "frame_idx": 1, "item_idx": 12}],
            char_shown=True,
        )
        res1 = batch_equip_items_builtin(
            w1,
            [(4002, 12)],
            click_raw_fn=w1.click_raw,
            right_click_raw_fn=w1.right_click_raw,
            toggle_char_fn=w1.toggle_char,
            toggle_bag_fn=w1.toggle_bag,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["equipped"], [(4002, 12)])
        self.assertEqual(w1.worn[12], 4002)
        self.assertEqual(w1.right_clicks, [])
        self.assertEqual(
            [lbl for _, lbl in w1.left_clicks],
            ["ContainerFrame1Item12", "CharacterFinger1Slot"],
        )

        # Stuck cursor recovery: item remains on cursor -> returned to bag slot, reported unverified
        w2 = _FakeEquipWorld(
            bag_items=[{"bag": 0, "slot": 5, "item_id": 4003, "raw_xy": (650, 470), "frame_idx": 1, "item_idx": 12}],
            char_shown=True,
            stuck_cursor_ids={4003},
        )
        res2 = batch_equip_items_builtin(
            w2,
            [(4003, None)],
            click_raw_fn=w2.click_raw,
            right_click_raw_fn=w2.right_click_raw,
            toggle_char_fn=w2.toggle_char,
            toggle_bag_fn=w2.toggle_bag,
        )
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["reason"], "equip_unverified")
        self.assertEqual(res2["unverified"], [(4003, None)])
        self.assertEqual(w2.cursor_type, CURSOR_TYPE_NONE)
        self.assertIn(((650, 470), "ContainerFrame1Item12"), w2.left_clicks)

    def test_final_paperdoll_verification_missing_and_unverified_cases(self):
        # Mixed batch: 1001 skipped, 1002 equipped, 9999 missing, 1003 unverified (never appeared on paperdoll)
        world = _FakeEquipWorld(
            worn={1: 1001},
            bag_items=[
                {"bag": 0, "slot": 1, "item_id": 1002, "raw_xy": (610, 410)},
                {"bag": 0, "slot": 2, "item_id": 1003, "raw_xy": (650, 410)},
            ],
            char_shown=True,
            fail_equip_ids={1003},
            auto_slot_map={1002: 5, 1003: 7},
        )
        res = batch_equip_items_builtin(
            world,
            [(1001, None), (1002, None), (9999, None), (1003, None)],
            click_raw_fn=world.click_raw,
            right_click_raw_fn=world.right_click_raw,
            toggle_char_fn=world.toggle_char,
            toggle_bag_fn=world.toggle_bag,
        )
        self.assertEqual(
            set(res.keys()),
            {"ok", "reason", "equipped", "skipped", "missing", "unverified", "mode"},
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "batch_equip_incomplete")
        self.assertEqual(res["skipped"], [(1001, None)])
        self.assertEqual(res["equipped"], [(1002, None)])
        self.assertEqual(res["missing"], [(9999, None)])
        self.assertEqual(res["unverified"], [(1003, None)])
        self.assertEqual(res["mode"], "builtin_addon")

        # Missing-only case
        w_miss = _FakeEquipWorld(bag_items=[], char_shown=True)
        res_miss = batch_equip_items_builtin(
            w_miss,
            [(8888, None)],
            click_raw_fn=w_miss.click_raw,
            right_click_raw_fn=w_miss.right_click_raw,
            toggle_char_fn=w_miss.toggle_char,
            toggle_bag_fn=w_miss.toggle_bag,
        )
        self.assertFalse(res_miss["ok"])
        self.assertEqual(res_miss["reason"], "missing_items")
        self.assertEqual(res_miss["missing"], [(8888, None)])
        self.assertEqual(res_miss["unverified"], [])

    def test_locked_bag_slot_retries_until_unlocked(self):
        world = _FakeEquipWorld(
            bag_items=[{"bag": 0, "slot": 1, "item_id": 6001, "raw_xy": (610, 410)}],
            char_shown=True,
            locked_once_ids={6001},
            auto_slot_map={6001: 5},
        )
        res = batch_equip_items_builtin(
            world,
            [(6001, None)],
            click_raw_fn=world.click_raw,
            right_click_raw_fn=world.right_click_raw,
            toggle_char_fn=world.toggle_char,
            toggle_bag_fn=world.toggle_bag,
            sleep_fn=world.sleep,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["equipped"], [(6001, None)])
        self.assertEqual(world.worn[5], 6001)

    def test_real_builtin_equip_probe_binary_packets_end_to_end(self):
        packets = [
            # Initial read_status -> char open, safe UI, no bags open
            _pack_equip_status(char_shown=True, merchant_shown=False, mail_shown=False, open_bags_mask=0),
            # Initial read_paperdoll -> empty slots
            *_pack_paperdoll_pages({}),
            # Initial read_equippable_bag_items -> item 7001 in bag 1 (closed, raw_xy=(0,0))
            *_pack_equip_bag_pages(
                [{"bag": 1, "slot": 3, "frame_idx": 0, "item_idx": 10, "raw_xy": (0, 0), "item_id": 7001}]
            ),
            # After toggle_bag_fn(1): read_equippable_bag_items -> live raw_xy=(680, 490)
            *_pack_equip_bag_pages(
                [{"bag": 1, "slot": 3, "frame_idx": 1, "item_idx": 10, "raw_xy": (680, 490), "item_id": 7001}]
            ),
            # Post-equip read_status -> BoE popup shown!
            _pack_equip_status(
                char_shown=True,
                popup_shown=True,
                popup_xy=(512, 340),
                open_bags_mask=(1 << 1),
            ),
            # Post-popup read_status -> popup cleared, cursor clean
            _pack_equip_status(char_shown=True, popup_shown=False, open_bags_mask=(1 << 1)),
            # Final read_paperdoll -> item 7001 now worn in slot 16
            *_pack_paperdoll_pages({16: 7001}),
        ]
        probe = BuiltinEquipProbe(_make_queue_reader(packets))
        bag_toggles = []
        right_clicks = []
        popup_confirms = []

        res = batch_equip_items_builtin(
            probe,
            [(7001, None)],
            click_raw_fn=lambda xy, lbl: True,
            right_click_raw_fn=lambda xy, iid: right_clicks.append((xy, iid)) or True,
            toggle_char_fn=lambda: None,
            toggle_bag_fn=lambda b: bag_toggles.append(b),
            confirm_popup_fn=lambda xy: popup_confirms.append(xy),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reason"], "batch_equipped")
        self.assertEqual(res["equipped"], [(7001, None)])
        self.assertEqual(res["skipped"], [])
        self.assertEqual(res["missing"], [])
        self.assertEqual(res["unverified"], [])
        self.assertEqual(res["mode"], "builtin_addon")
        self.assertEqual(bag_toggles, [1, 1])
        self.assertEqual(right_clicks, [((680, 490), 7001)])
        self.assertEqual(popup_confirms, [(512, 340)])

    def test_empty_items_noop(self):
        world = _FakeEquipWorld(char_shown=False)
        res = batch_equip_items_builtin(
            world,
            [],
            click_raw_fn=world.click_raw,
            right_click_raw_fn=world.right_click_raw,
            toggle_char_fn=world.toggle_char,
            toggle_bag_fn=world.toggle_bag,
        )
        self.assertEqual(
            res,
            {
                "ok": True,
                "reason": "no_items_requested",
                "equipped": [],
                "skipped": [],
                "missing": [],
                "unverified": [],
                "mode": "builtin_addon",
            },
        )
        self.assertEqual(world.char_toggles, 0)
        self.assertEqual(world.bag_toggle_history, [])


class UIParentToScreenConversionTests(unittest.TestCase):
    def test_uiparent_to_screen_xy_bottom_left_to_top_left_and_edges(self):
        self.assertIs(uiparent_to_screen_xy, client_uiparent_to_screen_xy)
        self.assertIs(make_screen_click_adapter, client_make_screen_click_adapter)

        # Center of 1500x843 UIParent -> center of 1920x1080 screen
        self.assertEqual(
            uiparent_to_screen_xy((750, 421.5), ui_width=1500, ui_height=843),
            (960, 540),
        )
        # Typical mailbox button in upper-left UIParent (high Y in bottom-left -> low Y in top-left)
        self.assertEqual(
            uiparent_to_screen_xy((150, 620), ui_width=1500, ui_height=843),
            (192, 286),
        )
        # Top-left corner (0, 843) -> (0, 0); bottom-right corner clamps inside screen
        self.assertEqual(
            uiparent_to_screen_xy((0, 843), ui_width=1500, ui_height=843),
            (0, 0),
        )
        self.assertEqual(
            uiparent_to_screen_xy((1500, 0), ui_width=1500, ui_height=843),
            (1919, 1079),
        )
        # Invalid / hidden (0, 0) and None pass through as (0, 0)
        self.assertEqual(
            uiparent_to_screen_xy((0, 0), ui_width=1500, ui_height=843),
            (0, 0),
        )
        self.assertEqual(
            uiparent_to_screen_xy(None, ui_width=1500, ui_height=843),
            (0, 0),
        )
        with self.assertRaises(ValueError):
            uiparent_to_screen_xy((100, 100), ui_width=0, ui_height=843)
        with self.assertRaises(ValueError):
            uiparent_to_screen_xy((100, 100), ui_width=1500, ui_height=843, screen_width=0)

    def test_make_screen_click_adapter_static_and_dynamic_ui_size(self):
        recorded = []

        def raw_screen_click(xy, label, *, extra=None):
            recorded.append((xy, label, extra))
            return {"ok": True, "xy": xy}

        static_cb = make_screen_click_adapter(
            raw_screen_click, ui_width=1500, ui_height=843
        )
        res = static_cb((150, 620), "MailItem1Button", extra="ok")
        self.assertTrue(res["ok"])
        self.assertEqual(recorded[-1], ((192, 286), "MailItem1Button", "ok"))

        live_state = {"ui_width": 1500, "ui_height": 843}
        dyn_cb = make_screen_click_adapter(
            raw_screen_click, ui_size_fn=lambda: live_state
        )
        dyn_cb((750, 421.5), "Midpoint")
        self.assertEqual(recorded[-1], ((960, 540), "Midpoint", None))

        live_state["ui_width"] = 1920
        live_state["ui_height"] = 1080
        dyn_cb((400, 300), "Scale1")
        self.assertEqual(recorded[-1], ((400, 780), "Scale1", None))

    def test_loot_mailbox_attachments_builtin_converts_uiparent_coords_when_enabled(self):
        # UIParent coords in 1500x843 bottom-left space
        ui_btn = (150, 620)
        ui_att = (480, 540)
        ui_open_close = (600, 720)
        ui_close = (300, 720)

        expected_btn = uiparent_to_screen_xy(ui_btn, ui_width=1500, ui_height=843)
        expected_att = uiparent_to_screen_xy(ui_att, ui_width=1500, ui_height=843)
        expected_open_close = uiparent_to_screen_xy(ui_open_close, ui_width=1500, ui_height=843)
        expected_close = uiparent_to_screen_xy(ui_close, ui_width=1500, ui_height=843)

        class _StaticProbe:
            def __init__(self):
                self._status_calls = 0

            def read_status(self):
                self._status_calls += 1
                if self._status_calls == 1:
                    return {
                        "mail_open": True,
                        "open_mail_shown": False,
                        "page_num": 1,
                        "open_mail_id": 0,
                        "visible_rows": 1,
                        "next_xy": (0, 0),
                        "close_xy": ui_close,
                        "open_close_xy": ui_open_close,
                    }
                return {
                    "mail_open": True,
                    "open_mail_shown": True,
                    "page_num": 1,
                    "open_mail_id": 1,
                    "visible_rows": 1,
                    "next_xy": (0, 0),
                    "close_xy": ui_close,
                    "open_close_xy": ui_open_close,
                }

            def read_visible_rows(self, _status):
                return [
                    {
                        "mail_idx": 1,
                        "row_idx": 1,
                        "has_item": 1,
                        "cod": 0,
                        "btn_xy": ui_btn,
                        "subject": "Bags",
                    }
                ]

            def read_open_mail_attachments(self):
                return {
                    "open_mail_id": 1,
                    "cod": 0,
                    "attachments": [{"attach_slot": 1, "raw_xy": ui_att}],
                }

        # 1) Explicit ui_width / ui_height converts all mail widget clicks to 1920x1080 screen px.
        clicks_explicit = []
        bags = [10]

        def click_explicit(xy, label):
            clicks_explicit.append((xy, label))
            if label == "OpenMailAttachmentButton1":
                bags[0] += 1
            return True

        res = loot_mailbox_attachments_builtin(
            _StaticProbe(),
            click_raw_fn=click_explicit,
            read_state_fn=lambda: {"bag_items": bags[0]},
            subject_filter="Bags",
            ui_width=1500,
            ui_height=843,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(
            clicks_explicit,
            [
                (expected_btn, "MailItem1Button"),
                (expected_att, "OpenMailAttachmentButton1"),
                (expected_open_close, "OpenMailCloseButton"),
                (expected_close, "InboxCloseButton"),
            ],
        )

        # 2) convert_uiparent_to_screen=True reads ui_width/ui_height from read_state_fn().
        clicks_live = []
        bags_live = [10]

        def click_live(xy, label):
            clicks_live.append((xy, label))
            if label == "OpenMailAttachmentButton1":
                bags_live[0] += 1
            return True

        res_live = loot_mailbox_attachments_builtin(
            _StaticProbe(),
            click_raw_fn=click_live,
            read_state_fn=lambda: {
                "bag_items": bags_live[0],
                "ui_width": 1500,
                "ui_height": 843,
            },
            subject_filter="Bags",
            convert_uiparent_to_screen=True,
        )
        self.assertTrue(res_live["ok"])
        self.assertEqual(clicks_live, clicks_explicit)

    def test_batch_equip_items_builtin_converts_uiparent_coords_when_enabled(self):
        ui_bag_auto = (1200, 220)
        ui_bag_slot = (1260, 220)
        ui_ring_slot = (280, 380)
        ui_popup = (750, 620)

        exp_bag_auto = uiparent_to_screen_xy(ui_bag_auto, ui_width=1500, ui_height=843)
        exp_bag_slot = uiparent_to_screen_xy(ui_bag_slot, ui_width=1500, ui_height=843)
        exp_ring_slot = uiparent_to_screen_xy(ui_ring_slot, ui_width=1500, ui_height=843)
        exp_popup = uiparent_to_screen_xy(ui_popup, ui_width=1500, ui_height=843)

        worn = {5: 0, 11: 0}
        cursor = {"type": CURSOR_TYPE_NONE, "item_id": 0}
        popup = {"shown": False}
        left_clicks = []
        right_clicks = []
        popup_clicks = []

        class _EquipProbe:
            def read_status(self):
                return {
                    "char_shown": True,
                    "merchant_shown": False,
                    "mail_shown": False,
                    "popup_shown": popup["shown"],
                    "popup_xy": ui_popup if popup["shown"] else (0, 0),
                    "cursor_type": cursor["type"],
                    "cursor_item_id": cursor["item_id"],
                    "open_bags_mask": 1,
                }

            def read_paperdoll(self):
                return {
                    5: {"slot_id": 5, "worn_item_id": worn[5], "raw_xy": (140, 420), "widget_name": "CharacterChestSlot"},
                    11: {"slot_id": 11, "worn_item_id": worn[11], "raw_xy": ui_ring_slot, "widget_name": "CharacterFinger0Slot"},
                }

            def read_equippable_bag_items(self):
                return [
                    {"bag": 0, "slot": 1, "frame_idx": 1, "item_idx": 1, "raw_xy": ui_bag_auto, "item_id": 2001, "locked": False},
                    {"bag": 0, "slot": 2, "frame_idx": 1, "item_idx": 2, "raw_xy": ui_bag_slot, "item_id": 2002, "locked": False},
                ]

        def on_right(xy, item_id):
            right_clicks.append((xy, item_id))
            if item_id == 2001:
                worn[5] = 2001
                popup["shown"] = True
            return True

        def on_left(xy, widget):
            left_clicks.append((xy, widget))
            if widget == "ContainerFrame1Item2":
                cursor["type"] = CURSOR_TYPE_ITEM
                cursor["item_id"] = 2002
            elif widget == "CharacterFinger0Slot":
                worn[11] = 2002
                cursor["type"] = CURSOR_TYPE_NONE
                cursor["item_id"] = 0
            return True

        def on_popup(xy):
            popup_clicks.append(xy)
            popup["shown"] = False
            return True

        res = batch_equip_items_builtin(
            _EquipProbe(),
            [(2001, None), (2002, 11)],
            click_raw_fn=on_left,
            right_click_raw_fn=on_right,
            confirm_popup_fn=on_popup,
            toggle_char_fn=lambda: None,
            toggle_bag_fn=lambda _b: None,
            ui_width=1500,
            ui_height=843,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(right_clicks, [(exp_bag_auto, 2001)])
        self.assertEqual(popup_clicks, [exp_popup])
        self.assertEqual(
            left_clicks,
            [
                (exp_bag_slot, "ContainerFrame1Item2"),
                (exp_ring_slot, "CharacterFinger0Slot"),
            ],
        )


class ZeroChatInteractWithTargetNpcTests(unittest.TestCase):
    def test_zero_chat_hover_left_click_verify_hash_and_right_click(self):
        from client_live_state import name_hash
        import wowclient.town as town_mod
        from wowclient.constants import ZERO_GUID
        from wowclient.cursor import CursorResult

        target_name = "Kurran Steele"
        expected_hash = name_hash(target_name)
        wrong_guid = 0xF130000001111111
        target_guid = 0xF130000002222222
        wrong_hash = name_hash("Random Guard")

        clicks = []
        turn_calls = []
        current = {
            "seq": 1,
            "dead": False,
            "combat": False,
            "chat_open": False,
            "game_menu": False,
            "facing": 0.5,
            "mouseover_exists": False,
            "mouseover_guid": ZERO_GUID,
            "target_exists": False,
            "target_guid": ZERO_GUID,
            "target_name_hash": 0,
            "cursor_name_hash": 0,
        }

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.t = 0.0
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)
                self.latest = dict(current)

            def phase(self, _name):
                pass

            def clock(self):
                self.t += 0.05
                return self.t

            def sleep(self, dt):
                self.t += dt

            def read(self, allow_ui_open=True):
                current["seq"] += 1
                self.latest = dict(current)
                return self.latest

            def send_key(self, *_a, **_k):
                pass

            def move_mouse_rel(self, *_a, **_k):
                pass

            def click_mouse(self, button, hold_s=0.05):
                clicks.append(button)
                if button == "left":
                    mg = current["mouseover_guid"]
                    current["target_exists"] = mg != ZERO_GUID
                    current["target_guid"] = mg
                    current["target_name_hash"] = expected_hash if mg == target_guid else wrong_hash

        # Point 1 hovers wrong NPC; Point 2 hovers Kurran Steele.
        scan_hits = [wrong_guid, target_guid]

        def fake_aim_ui_point(target_raw_xy, *, focus_check, **_kw):
            guid = scan_hits.pop(0)
            current["mouseover_exists"] = True
            current["mouseover_guid"] = guid
            st = dict(current)
            ok = bool(focus_check(st))
            return CursorResult(ok=ok, reason="focused" if ok else "miss", state=st, steps=1)

        rt = _FakeRT()
        with mock.patch.dict(os.environ, {"WOWCLIENT_NO_CHAT_TYPING": "1"}), \
             mock.patch.object(town_mod, "send_chat_command") as mock_chat, \
             mock.patch.object(town_mod, "turn_to", side_effect=lambda h, *_a, **_k: turn_calls.append(h)), \
             mock.patch.object(town_mod, "aim_ui_point", side_effect=fake_aim_ui_point):
            res = town_mod.interact_with_target_npc(
                rt,
                target_name,
                face_heading=1.10,
                scan_points=((960, 520), (1020, 520)),
                budget=8.0,
            )

        mock_chat.assert_not_called()
        self.assertEqual(turn_calls, [1.10])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reason"], "interacted")
        self.assertEqual(res["mode"], "zero_chat")
        self.assertEqual(res["target_guid"], target_guid)
        self.assertEqual(res["point"], [1020, 520])
        # Point 1 left-clicked wrong NPC (rejected), Point 2 left-clicked & verified -> right-clicked!
        self.assertEqual(clicks, ["left", "left", "right"])
        self.assertFalse(res["attempts"][0]["matched"])
        self.assertTrue(res["attempts"][1]["matched"])

    def test_zero_chat_returns_npc_hover_not_found_when_no_hash_matches(self):
        from client_live_state import name_hash
        import wowclient.town as town_mod
        from wowclient.constants import ZERO_GUID
        from wowclient.cursor import CursorResult

        wrong_guid = 0xF130000003333333
        wrong_hash = name_hash("Wrong NPC")
        clicks = []
        current = {
            "seq": 1,
            "dead": False,
            "combat": False,
            "chat_open": False,
            "game_menu": False,
            "mouseover_exists": True,
            "mouseover_guid": wrong_guid,
            "target_exists": False,
            "target_guid": ZERO_GUID,
            "target_name_hash": 0,
            "cursor_name_hash": 0,
        }

        class _FakeRT:
            def __init__(self):
                self.running = True
                self.t = 0.0
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)
                self.latest = dict(current)

            def phase(self, _name):
                pass

            def clock(self):
                self.t += 0.05
                return self.t

            def sleep(self, dt):
                self.t += dt

            def read(self, allow_ui_open=True):
                current["seq"] += 1
                self.latest = dict(current)
                return self.latest

            def move_mouse_rel(self, *_a, **_k):
                pass

            def click_mouse(self, button, hold_s=0.05):
                clicks.append(button)
                if button == "left":
                    current["target_exists"] = True
                    current["target_guid"] = wrong_guid
                    current["target_name_hash"] = wrong_hash

        def fake_aim_ui_point(_target_raw_xy, *, focus_check, **_kw):
            st = dict(current)
            ok = bool(focus_check(st))
            return CursorResult(ok=ok, reason="focused" if ok else "rejected", state=st, steps=1)

        rt = _FakeRT()
        with mock.patch.dict(os.environ, {"WOWCLIENT_NO_CHAT_TYPING": "1"}), \
             mock.patch.object(town_mod, "send_chat_command") as mock_chat, \
             mock.patch.object(town_mod, "aim_ui_point", side_effect=fake_aim_ui_point):
            res = town_mod.interact_with_target_npc(
                rt,
                "Kurran Steele",
                scan_points=((960, 520), (1020, 520)),
                budget=5.0,
            )

        mock_chat.assert_not_called()
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "npc_hover_not_found")
        self.assertEqual(res["mode"], "zero_chat")
        # Second scan point skips already-rejected wrong_guid, and right-click is never sent.
        self.assertEqual(clicks, ["left"])


class TestHR035GoldshireMailboxAndMailEquipZeroChat(unittest.TestCase):
    """HR-035: Goldshire mailbox registration, mail-equip CLI, strict level filter, and dual-slot equip."""

    def test_goldshire_mailbox_profile_and_hub_registration(self):
        from wowclient.constants import HASH_ZONE_ELWYNN_FOREST
        from wowclient.town import MAILBOX_PROFILES, get_mailbox_profile, list_mailbox_profiles
        from wowclient.town_registry import get_town_hub

        self.assertIn("goldshire", MAILBOX_PROFILES)
        self.assertIn("goldshire", list_mailbox_profiles())
        spec = get_mailbox_profile("goldshire")
        self.assertEqual(spec.key, "goldshire")
        self.assertEqual(spec.world_xy, (-9456.0, 45.8))
        self.assertEqual(spec.stand_world_xy, (-9457.95, 46.46))
        self.assertEqual(spec.zone_hash, HASH_ZONE_ELWYNN_FOREST)
        self.assertEqual(
            spec.scan_points,
            ((960, 480), (960, 440), (920, 460), (1000, 460), (960, 520), (880, 480), (1040, 480)),
        )
        self.assertTrue(all(sy <= 600 for _sx, sy in spec.scan_points))
        self.assertIn("Goldshire Lion's Pride Inn front door mailbox", spec.description)
        self.assertEqual(get_town_hub("goldshire").mailbox_key, "goldshire")

    def test_mail_equip_cli_parser_defaults_and_flags(self):
        from wowclient.cli import build_parser, cmd_mail_equip

        parser = build_parser()
        args = parser.parse_args(["mail-equip", "--enter-first", "--mailbox", "goldshire", "--level", "30"])
        self.assertIs(args.func, cmd_mail_equip)
        self.assertTrue(args.enter_first)
        self.assertEqual(args.mailbox, "goldshire")
        self.assertEqual(args.level, 30)
        self.assertIsNone(args.subject_filter)
        self.assertTrue(args.walk_to_mailbox)
        self.assertFalse(args.dry_run_audit)

        args2 = parser.parse_args([
            "mail-equip",
            "--mailbox", "stormwind_mage_quarter",
            "--subject-filter", "Level 30 Armor,Level 30 Weapons",
            "--no-walk-to-mailbox",
            "--dry-run-audit",
        ])
        self.assertEqual(args2.mailbox, "stormwind_mage_quarter")
        self.assertEqual(args2.subject_filter, "Level 30 Armor,Level 30 Weapons")
        self.assertFalse(args2.walk_to_mailbox)
        self.assertTrue(args2.dry_run_audit)

        args3 = parser.parse_args(["mail-equip", "--mailbox", "gadgetzan", "--level", "40"])
        self.assertEqual(args3.mailbox, "gadgetzan")
        self.assertEqual(args3.level, 40)

    def test_milestone_mail_filter_strictly_matches_target_level_and_never_touches_lv40_lv50(self):
        from wowclient.town_probes_client import BuiltinMailboxProbe
        from wowclient.town_zero_chat_ops import build_milestone_mail_subject_filters

        filters_30 = build_milestone_mail_subject_filters(30)
        rows = [
            {"mail_idx": 1, "row_idx": 1, "has_item": 6, "cod": 0, "subject": "Level 30 Armor"},
            {"mail_idx": 2, "row_idx": 2, "has_item": 3, "cod": 0, "subject": "Level 30 Weapons"},
            {"mail_idx": 3, "row_idx": 3, "has_item": 6, "cod": 0, "subject": "Level 40 Armor"},
            {"mail_idx": 4, "row_idx": 4, "has_item": 3, "cod": 0, "subject": "Level 50 Weapons"},
            {"mail_idx": 5, "row_idx": 5, "has_item": 6, "cod": 0, "subject": "Level 20 Armor"},
            {"mail_idx": 6, "row_idx": 6, "has_item": 1, "cod": 0, "subject": "130 Silver Refund"},
        ]
        matched = BuiltinMailboxProbe.find_matching_rows(rows, subject_filter=filters_30)
        self.assertEqual([r["subject"] for r in matched], ["Level 30 Armor", "Level 30 Weapons"])

        override = build_milestone_mail_subject_filters(30, subject_filter="Level 30 Weapons")
        matched_ov = BuiltinMailboxProbe.find_matching_rows(rows, subject_filter=override)
        self.assertEqual([r["subject"] for r in matched_ov], ["Level 30 Weapons"])

    def test_mail_equip_milestone_builtin_loots_only_lv30_and_equips_dual_rings_trinkets_wand_skipping_unusable(self):
        from wowclient.town_zero_chat_ops import (
            diff_equippable_bag_items,
            mail_equip_milestone_builtin,
        )

        # Verify pure incremental diff preserves duplicate item IDs and ignores pre-existing bag items.
        pre_bags = [{"bag": 0, "slot": 1, "item_id": 1001, "raw_xy": (100, 100), "locked": False}]
        post_bags = [
            {"bag": 0, "slot": 1, "item_id": 1001, "raw_xy": (100, 100), "locked": False},
            {"bag": 0, "slot": 2, "item_id": 3005, "raw_xy": (120, 100), "locked": False},
            {"bag": 0, "slot": 3, "item_id": 3011, "raw_xy": (140, 100), "locked": False},
            {"bag": 0, "slot": 4, "item_id": 3012, "raw_xy": (160, 100), "locked": False},
            {"bag": 1, "slot": 1, "item_id": 3013, "raw_xy": (200, 100), "locked": False},
            {"bag": 1, "slot": 2, "item_id": 3013, "raw_xy": (220, 100), "locked": False},
            {"bag": 1, "slot": 3, "item_id": 3018, "raw_xy": (240, 100), "locked": False},
            {"bag": 1, "slot": 4, "item_id": 9991, "raw_xy": (260, 100), "locked": False},
        ]
        delta = diff_equippable_bag_items(pre_bags, post_bags)
        self.assertEqual([d["item_id"] for d in delta], [3005, 3011, 3012, 3013, 3013, 3018, 9991])

        # Full stateful zero-chat simulation:
        # - Inbox has Level 30 Armor, Level 30 Weapons, Level 40 Armor, Level 50 Weapons.
        # - Slots 11 & 12 already hold old Lv20 rings (2011, 2012), so right-clicking Ring B (3012)
        #   displaces Ring A (3011) from slot 11 back into bag -> Pass 2 equips Ring A into slot 12!
        # - Two identical trinkets (3013, 3013) -> Pass 1 equips slot 13, Pass 2 equips slot 14!
        # - Wand (3018) equips into slot 18; Leather item (9991) fails to equip -> skipped without blocking!
        sim = {
            "mail_open": False,
            "open_mail_id": 0,
            "char_shown": False,
            "open_bags_mask": 0,
            "popup_shown": False,
            "pending_equip": None,  # (slot_id, item_id, bag, bag_slot)
            "cursor_type": 0,
            "cursor_item_id": 0,
            "cursor_origin": None,
            "max_health": 680,
            "bag_items_count": 10,
            "rows": {
                1: {"mail_idx": 1, "row_idx": 1, "has_item": 4, "cod": 0, "btn_xy": (100, 500), "subject": "Level 30 Armor", "attachments": [3005, 3011, 3012, 9991]},
                2: {"mail_idx": 2, "row_idx": 2, "has_item": 3, "cod": 0, "btn_xy": (100, 450), "subject": "Level 30 Weapons", "attachments": [3013, 3013, 3018]},
                3: {"mail_idx": 3, "row_idx": 3, "has_item": 6, "cod": 0, "btn_xy": (100, 400), "subject": "Level 40 Armor", "attachments": [4001]},
                4: {"mail_idx": 4, "row_idx": 4, "has_item": 3, "cod": 0, "btn_xy": (100, 350), "subject": "Level 50 Weapons", "attachments": [5001]},
            },
            "bags": [
                {"bag": 0, "slot": 1, "frame_idx": 1, "item_idx": 16, "raw_xy": (800, 200), "item_id": 1001, "locked": False},
            ],
            "worn": {
                5: 2005,   # old Lv20 chest
                11: 2011,  # old Lv20 ring 1
                12: 2012,  # old Lv20 ring 2
                13: 2013,  # old Lv20 trinket 1
                14: 2014,  # old Lv20 trinket 2
                18: 2018,  # old Lv20 wand
            },
            "clicked_mail_rows": [],
            "popup_confirmed": 0,
        }
        # Item -> (allowed_slots, hp_bonus, needs_boe_popup)
        item_meta = {
            3005: ((5,), 60, True),
            3011: ((11, 12), 25, True),
            3012: ((11, 12), 25, False),
            3013: ((13, 14), 15, False),
            3018: ((18,), 20, True),
            9991: ((), 0, False),  # Unusable leather item for Mage!
        }

        def _next_free_bag_slot():
            used = {(e["bag"], e["slot"]) for e in sim["bags"]}
            for b in (0, 1):
                for s in range(1, 17):
                    if (b, s) not in used:
                        return b, s
            raise AssertionError("bag full")

        def _recompute_max_hp():
            bonus = sum(item_meta.get(iid, ((), 0, False))[1] for iid in sim["worn"].values())
            sim["max_health"] = 680 + bonus

        class _FakeMailProbe:
            def read_status(self, *, timeout_s=2.5):
                return {
                    "mail_open": sim["mail_open"],
                    "open_mail_shown": sim["open_mail_id"] > 0,
                    "open_mail_id": sim["open_mail_id"],
                    "visible_rows": len(sim["rows"]),
                    "page_num": 1,
                    "prev_xy": (0, 0),
                    "next_xy": (0, 0),
                    "close_xy": (350, 700),
                    "open_close_xy": (650, 700),
                }

            def read_visible_rows(self, status=None, **_kw):
                return [dict(r) for _, r in sorted(sim["rows"].items())]

            def read_open_mail_attachments(self, **_kw):
                mid = sim["open_mail_id"]
                if mid <= 0:
                    return None
                atts = sim["rows"][mid]["attachments"]
                return {
                    "open_mail_id": mid,
                    "cod": 0,
                    "attachments": [
                        {"attach_slot": idx + 1, "raw_xy": (450 + idx * 30, 500)}
                        for idx in range(len(atts))
                    ],
                }

        class _FakeEquipProbe:
            def read_status(self, **_kw):
                return {
                    "char_shown": sim["char_shown"],
                    "paperdoll_shown": sim["char_shown"],
                    "merchant_shown": False,
                    "mail_shown": sim["mail_open"],
                    "popup_shown": sim["popup_shown"],
                    "popup_xy": (500, 400) if sim["popup_shown"] else (0, 0),
                    "cursor_type": sim["cursor_type"],
                    "cursor_item_id": sim["cursor_item_id"],
                    "open_bags_mask": sim["open_bags_mask"],
                }

            def read_paperdoll(self, **_kw):
                out = {}
                for sid in range(1, 20):
                    out[sid] = {
                        "slot_id": sid,
                        "worn_item_id": sim["worn"].get(sid, 0),
                        "raw_xy": (200 + sid * 10, 600),
                        "widget_name": f"CharacterSlot{sid}",
                    }
                return out

            def read_equippable_bag_items(self, **_kw):
                out = []
                for e in sim["bags"]:
                    is_open = bool(sim["open_bags_mask"] & (1 << e["bag"]))
                    out.append({
                        "bag": e["bag"],
                        "slot": e["slot"],
                        "frame_idx": (e["bag"] + 1) if is_open else 0,
                        "item_idx": (17 - e["slot"]) if is_open else 0,
                        "raw_xy": e["raw_xy"] if is_open else (0, 0),
                        "item_id": e["item_id"],
                        "locked": False,
                    })
                return out

        def _commit_equip(slot_id, item_id, bag_entry):
            old_id = sim["worn"].get(slot_id, 0)
            sim["worn"][slot_id] = item_id
            sim["bags"].remove(bag_entry)
            if old_id > 0:
                b, s = _next_free_bag_slot()
                sim["bags"].append({
                    "bag": b,
                    "slot": s,
                    "frame_idx": b + 1,
                    "item_idx": 17 - s,
                    "raw_xy": (800 + b * 100 + s * 10, 200 + s * 5),
                    "item_id": old_id,
                    "locked": False,
                })
            _recompute_max_hp()

        def click_raw(xy_pt, widget_name):
            if widget_name.startswith("MailItem"):
                row_idx = int(widget_name.replace("MailItem", "").replace("Button", ""))
                sim["clicked_mail_rows"].append(row_idx)
                sim["open_mail_id"] = sim["rows"][row_idx]["mail_idx"]
                return True
            if widget_name.startswith("OpenMailAttachmentButton"):
                mid = sim["open_mail_id"]
                atts = sim["rows"][mid]["attachments"]
                if atts:
                    iid = atts.pop(0)
                    b, s = _next_free_bag_slot()
                    sim["bags"].append({
                        "bag": b,
                        "slot": s,
                        "frame_idx": b + 1,
                        "item_idx": 17 - s,
                        "raw_xy": (800 + b * 100 + s * 10, 200 + s * 5),
                        "item_id": iid,
                        "locked": False,
                    })
                    sim["bag_items_count"] += 1
                    sim["rows"][mid]["has_item"] = len(atts)
                    if not atts:
                        sim["open_mail_id"] = 0
                return True
            if widget_name == "OpenMailCloseButton":
                sim["open_mail_id"] = 0
                return True
            if widget_name == "InboxCloseButton":
                sim["mail_open"] = False
                sim["open_mail_id"] = 0
                return True
            if widget_name == "StaticPopup1Button1" and sim["popup_shown"]:
                sim["popup_shown"] = False
                sim["popup_confirmed"] += 1
                if sim["pending_equip"] is not None:
                    slot_id, iid, bag_entry = sim["pending_equip"]
                    sim["pending_equip"] = None
                    _commit_equip(slot_id, iid, bag_entry)
                return True
            if widget_name.startswith("ContainerFrame"):
                # Pick up item onto cursor (or return stuck item to bag)
                if sim["cursor_type"] == 1:
                    sim["cursor_type"] = 0
                    sim["cursor_item_id"] = 0
                    sim["cursor_origin"] = None
                    return True
                for e in sim["bags"]:
                    if e["raw_xy"] == tuple(xy_pt):
                        sim["cursor_type"] = 1
                        sim["cursor_item_id"] = e["item_id"]
                        sim["cursor_origin"] = e
                        return True
                return False
            if widget_name.startswith("CharacterSlot"):
                target_slot = int(widget_name.replace("CharacterSlot", ""))
                if sim["cursor_type"] == 1 and sim["cursor_origin"] is not None:
                    iid = sim["cursor_item_id"]
                    bag_entry = sim["cursor_origin"]
                    allowed_slots, _hp, needs_boe = item_meta.get(iid, ((), 0, False))
                    if target_slot in allowed_slots:
                        sim["cursor_type"] = 0
                        sim["cursor_item_id"] = 0
                        sim["cursor_origin"] = None
                        if needs_boe:
                            sim["popup_shown"] = True
                            sim["pending_equip"] = (target_slot, iid, bag_entry)
                        else:
                            _commit_equip(target_slot, iid, bag_entry)
                    # Unusable item stays on cursor so _handle_popup_and_cursor returns it cleanly!
                return True
            return True

        def right_click_raw(xy_pt, item_id):
            bag_entry = next((e for e in sim["bags"] if e["raw_xy"] == tuple(xy_pt) and e["item_id"] == item_id), None)
            if bag_entry is None:
                return False
            allowed_slots, _hp, needs_boe = item_meta.get(item_id, ((), 0, False))
            if not allowed_slots:
                return True  # WoW prints "You can't wear that" and leaves item in bag
            # WoW right-click always targets the PRIMARY slot (allowed_slots[0]: 11 for rings, 13 for trinkets)!
            primary_slot = allowed_slots[0]
            if needs_boe:
                sim["popup_shown"] = True
                sim["pending_equip"] = (primary_slot, item_id, bag_entry)
            else:
                _commit_equip(primary_slot, item_id, bag_entry)
            return True

        def open_mailbox():
            sim["mail_open"] = True
            return {"ok": True, "reason": "mailbox_opened_and_verified"}

        def toggle_char():
            sim["char_shown"] = not sim["char_shown"]

        def toggle_bag(bag_idx):
            sim["open_bags_mask"] ^= (1 << int(bag_idx))

        res = mail_equip_milestone_builtin(
            _FakeMailProbe(),
            _FakeEquipProbe(),
            open_mailbox_fn=open_mailbox,
            click_raw_fn=click_raw,
            right_click_raw_fn=right_click_raw,
            read_state_fn=lambda: {"bag_items": sim["bag_items_count"], "max_health": sim["max_health"]},
            toggle_char_fn=toggle_char,
            toggle_bag_fn=toggle_bag,
            level=30,
        )

        self.assertTrue(res["ok"], res)
        # Strictly ONLY Level 30 rows (1 & 2) were clicked; Level 40 (row 3) & Level 50 (row 4) NEVER touched!
        self.assertEqual(sim["clicked_mail_rows"], [1, 2])
        self.assertEqual([r["subject"] for r in res["ignored_rows"]], ["Level 40 Armor", "Level 50 Weapons"])
        self.assertEqual(sim["rows"][3]["attachments"], [4001])
        self.assertEqual(sim["rows"][4]["attachments"], [5001])
        # All 7 newly looted items detected in bag-slot order (pre-existing 1001 excluded).
        self.assertEqual(res["looted_items"], [3005, 3011, 3012, 9991, 3013, 3013, 3018])
        # Chest (5), BOTH rings (11 & 12), BOTH identical trinkets (13 & 14), and Wand (18) verified!
        self.assertEqual(sim["worn"][5], 3005)
        self.assertEqual({sim["worn"][11], sim["worn"][12]}, {3011, 3012})
        self.assertEqual((sim["worn"][13], sim["worn"][14]), (3013, 3013))
        self.assertEqual(sim["worn"][18], 3018)
        self.assertEqual(len(res["equipped_items"]), 6)
        # Unusable leather item (9991) skipped cleanly without blocking remaining gear!
        self.assertEqual([s["item_id"] for s in res["skipped_items"]], [9991])
        self.assertGreaterEqual(sim["popup_confirmed"], 3)
        self.assertEqual(res["before_max_hp"], 680)
        self.assertEqual(res["after_max_hp"], 680 + 60 + 25 + 25 + 15 + 15 + 20)
        self.assertEqual(res["max_hp_delta"], 160)
        self.assertFalse(sim["char_shown"])
        self.assertEqual(sim["open_bags_mask"], 0)

    def test_mail_equip_milestone_builtin_dry_run_audit_and_missing_filter_guard(self):
        from wowclient.town_zero_chat_ops import mail_equip_milestone_builtin

        clicks = []
        mail_open = [True]
        char_shown = [False]

        class _AuditMailProbe:
            def read_status(self, **_kw):
                return {"mail_open": mail_open[0], "open_mail_shown": False, "visible_rows": 2, "close_xy": (350, 700)}

            def read_visible_rows(self, *_a, **_kw):
                return [
                    {"mail_idx": 1, "row_idx": 1, "has_item": 4, "cod": 0, "btn_xy": (100, 500), "subject": "Level 30 Armor"},
                    {"mail_idx": 2, "row_idx": 2, "has_item": 4, "cod": 0, "btn_xy": (100, 450), "subject": "Level 40 Armor"},
                ]

        class _AuditEquipProbe:
            def read_status(self, **_kw):
                return {"char_shown": char_shown[0], "mail_shown": mail_open[0], "merchant_shown": False, "open_bags_mask": 0}

            def read_paperdoll(self, **_kw):
                return {18: {"slot_id": 18, "worn_item_id": 2018, "raw_xy": (300, 600)}}

            def read_equippable_bag_items(self, **_kw):
                return [{"bag": 0, "slot": 1, "item_id": 1001, "raw_xy": (0, 0), "locked": False}]

        def _click(xy_pt, widget):
            clicks.append(widget)
            if widget == "InboxCloseButton":
                mail_open[0] = False
            return True

        res_dry = mail_equip_milestone_builtin(
            _AuditMailProbe(),
            _AuditEquipProbe(),
            click_raw_fn=_click,
            right_click_raw_fn=lambda *_a: self.fail("dry_run_audit must never right-click"),
            read_state_fn=lambda: {"bag_items": 10, "max_health": 700},
            toggle_char_fn=lambda: char_shown.__setitem__(0, not char_shown[0]),
            toggle_bag_fn=lambda _b: self.fail("dry_run_audit must never open bags"),
            level=30,
            dry_run_audit=True,
        )
        self.assertTrue(res_dry["ok"])
        self.assertEqual(res_dry["reason"], "dry_run_audit")
        self.assertEqual([r["subject"] for r in res_dry["matched_rows"]], ["Level 30 Armor"])
        self.assertEqual([r["subject"] for r in res_dry["ignored_rows"]], ["Level 40 Armor"])
        self.assertEqual(clicks, ["InboxCloseButton"])
        self.assertEqual(res_dry["paperdoll_after"][18], 2018)

        # Live mode with neither --level nor --subject-filter MUST refuse to loot unfiltered!
        mail_open[0] = True
        clicks.clear()
        res_unfiltered = mail_equip_milestone_builtin(
            _AuditMailProbe(),
            _AuditEquipProbe(),
            click_raw_fn=_click,
            right_click_raw_fn=lambda *_a: self.fail("unfiltered mode must never equip"),
            read_state_fn=lambda: {"bag_items": 10, "max_health": 700},
            toggle_char_fn=lambda: char_shown.__setitem__(0, not char_shown[0]),
            toggle_bag_fn=lambda _b: None,
            level=None,
            subject_filter=None,
            dry_run_audit=False,
        )
        self.assertFalse(res_unfiltered["ok"])
        self.assertEqual(res_unfiltered["reason"], "missing_level_or_subject_filter")
        self.assertEqual(clicks, ["InboxCloseButton"])

    def test_cmd_mail_equip_exits_goldshire_inn_and_runs_zero_chat_under_no_chat_env(self):
        from wowclient.cli import build_parser, cmd_mail_equip
        from wowclient.constants import HASH_ZONE_ELWYNN_FOREST, world_to_zone_norm
        import wowclient.town as town_mod

        stand_norm = world_to_zone_norm(-9457.95, 46.46, HASH_ZONE_ELWYNN_FOREST)
        # Start inside Goldshire Lion's Pride Inn lobby near Innkeeper Farley.
        cur_state = {
            "zone_hash": HASH_ZONE_ELWYNN_FOREST,
            "pos_x": 0.4363,
            "pos_y": 0.6595,
            "player_guid": "0x000000000000002A",
            "max_health": 700,
        }

        class _FakeRT:
            def __init__(self):
                self.report = {}
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def wait_ready(self, **_kw):
                return dict(cur_state)

        walk_calls = []

        def fake_walk(_rt, wps, **kw):
            walk_calls.append(tuple(wps))
            last = wps[-1]
            cur_state["pos_x"], cur_state["pos_y"] = last
            return {"result": "completed", "final": dict(cur_state)}

        emitted = []
        args = build_parser().parse_args(["mail-equip", "--mailbox", "goldshire", "--level", "30"])
        with mock.patch.dict(os.environ, {"WOWCLIENT_NO_CHAT_TYPING": "1"}), \
             mock.patch("wowclient.cli.ClientRuntime.live", return_value=_FakeRT()), \
             mock.patch("wowclient.cli.walk_route_guarded", side_effect=fake_walk), \
             mock.patch("wowclient.nav3d.Detour3DNavigator.available", return_value=False), \
             mock.patch("wowclient.cli.run_mailbox_equip_zero_chat", return_value={
                 "ok": True,
                 "reason": "equipped_all_looted_items",
                 "looted_items": [3005, 3018],
                 "equipped_items": [{"item_id": 3005, "slot_id": 5}, {"item_id": 3018, "slot_id": 18}],
                 "skipped_items": [],
                 "before_max_hp": 700,
                 "after_max_hp": 810,
                 "last_mail_level_saved": True,
             }) as mock_run, \
             mock.patch("wowclient.cli._run_safe_finish", return_value={"result": "guard_completed"}), \
             mock.patch("wowclient.cli._emit", side_effect=lambda payload, _out: emitted.append(payload)), \
             mock.patch.object(town_mod, "send_chat_command") as mock_chat:
            rc = cmd_mail_equip(args)

        self.assertEqual(rc, 0, emitted)
        mock_chat.assert_not_called()
        mock_run.assert_called_once()
        # Doorway exit chain walks cleanly out Goldshire Inn front door straight to mailbox stand_norm.
        self.assertGreaterEqual(len(walk_calls), 1)
        self.assertAlmostEqual(walk_calls[-1][-1][0], stand_norm[0], places=4)
        self.assertAlmostEqual(walk_calls[-1][-1][1], stand_norm[1], places=4)
        self.assertTrue(emitted[0]["last_mail_level_saved"])
        self.assertEqual(emitted[0]["before_max_hp"], 700)
        self.assertEqual(emitted[0]["after_max_hp"], 810)


class TestBag1To4ShiftBFallbackAndEquipBags(unittest.TestCase):
    """Task 2: Bag 1..4 Shift+B zero-chat fallback, BoE popup confirmation, and `wow_cli.py equip-bags`."""

    def test_bag1_shift_b_fallback_equips_4_items_and_closes_all_bags_zero_chat(self):
        from wowclient.constants import CHORD_OPEN_ALL_BAGS
        from wowclient.town import _make_zero_chat_bag_toggler
        from wowclient.town_zero_chat_ops import equip_bags_builtin

        # Simulate Asf's 4 Lv30 blue mage pieces sitting in Bag 1 (7691 head, 7731 neck, 9491 hands, 7709 legs)
        # while eq_scanner.read_bag_bar_coords() returns {} (empty).
        slot_by_item = {7691: 1, 7731: 2, 9491: 10, 7709: 7}
        item_xy_when_open = {
            7691: (1320, 420),
            7731: (1360, 420),
            9491: (1400, 420),
            7709: (1440, 420),
        }
        bag1_items = [
            {"bag": 1, "slot": 1, "frame_idx": 2, "item_idx": 16, "item_id": 7691, "locked": False},
            {"bag": 1, "slot": 2, "frame_idx": 2, "item_idx": 15, "item_id": 7731, "locked": False},
            {"bag": 1, "slot": 3, "frame_idx": 2, "item_idx": 14, "item_id": 9491, "locked": False},
            {"bag": 1, "slot": 4, "frame_idx": 2, "item_idx": 13, "item_id": 7709, "locked": False},
        ]
        state = {
            "char_shown": False,
            "open_bags_mask": 0,
            "worn": {sid: 0 for sid in range(1, 20)},
            "popup_shown": False,
            "pending_boe_item": None,
            "max_health": 662,
        }
        keys_sent = []
        right_clicks = []
        left_clicks = []

        class _FakeRT:
            def __init__(self):
                self.now = 100.0

            def clock(self):
                return self.now

            def sleep(self, dt):
                self.now += float(dt)

            def send_key(self, vk, down, require_fresh=True):
                if down:
                    keys_sent.append(vk)
                    if vk == CHORD_OPEN_ALL_BAGS:
                        # WoW 3.3.5a OpenAllBags toggles all bags 0..4 open/closed.
                        state["open_bags_mask"] = 0 if state["open_bags_mask"] else 0b00011

        class _EmptyBagBarScanner:
            def setup(self):
                return {"ok": True, "mode": "builtin_addon"}

            def read_bag_bar_coords(self):
                return {}

        class _FakeEquipProbe:
            def read_status(self, **_kw):
                return {
                    "char_shown": state["char_shown"],
                    "merchant_shown": False,
                    "mail_shown": False,
                    "popup_shown": state["popup_shown"],
                    "popup_xy": (960, 430) if state["popup_shown"] else (0, 0),
                    "cursor_type": 0,
                    "cursor_item_id": 0,
                    "open_bags_mask": state["open_bags_mask"],
                }

            def read_paperdoll(self, **_kw):
                return {
                    sid: {"slot_id": sid, "worn_item_id": wid, "raw_xy": (150 + sid * 10, 400)}
                    for sid, wid in state["worn"].items()
                }

            def read_equippable_bag_items(self, **_kw):
                bag1_open = bool(state["open_bags_mask"] & (1 << 1))
                out = []
                for it in bag1_items:
                    if it["item_id"] in state["worn"].values():
                        continue
                    out.append(
                        dict(
                            it,
                            raw_xy=item_xy_when_open[it["item_id"]] if bag1_open else (0, 0),
                        )
                    )
                return out

        rt = _FakeRT()
        probe = _FakeEquipProbe()
        toggle_bag = _make_zero_chat_bag_toggler(
            rt,
            _EmptyBagBarScanner(),
            equip_probe=probe,
            deadline_fn=lambda: rt.clock() + 30.0,
        )

        def _click_raw(xy_pt, widget):
            left_clicks.append((xy_pt, widget))
            if widget == "StaticPopup1Button1" and state["popup_shown"]:
                iid = state["pending_boe_item"]
                state["popup_shown"] = False
                state["pending_boe_item"] = None
                state["worn"][slot_by_item[iid]] = iid
                state["max_health"] += 30
            return True

        def _right_click_raw(xy_pt, item_id):
            right_clicks.append((xy_pt, item_id))
            # Make 7691 (head) and 9491 (hands) trigger BoE confirmation popup!
            if item_id in (7691, 9491):
                state["popup_shown"] = True
                state["pending_boe_item"] = item_id
            else:
                state["worn"][slot_by_item[item_id]] = item_id
                state["max_health"] += 25
            return True

        res = equip_bags_builtin(
            probe,
            click_raw_fn=_click_raw,
            right_click_raw_fn=_right_click_raw,
            read_state_fn=lambda: {"max_health": state["max_health"]},
            toggle_char_fn=lambda: state.__setitem__("char_shown", not state["char_shown"]),
            toggle_bag_fn=toggle_bag,
            item_ids=[7691, 7731, 9491, 7709],
            sleep_fn=rt.sleep,
        )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reason"], "equipped_all_bag_items")
        self.assertEqual([e["item_id"] for e in res["equipped_items"]], [7691, 7731, 9491, 7709])
        self.assertEqual(res["skipped_items"], [])
        self.assertEqual(res["paperdoll_after"][1], 7691)
        self.assertEqual(res["paperdoll_after"][2], 7731)
        self.assertEqual(res["paperdoll_after"][10], 9491)
        self.assertEqual(res["paperdoll_after"][7], 7709)
        self.assertEqual(res["before_max_hp"], 662)
        self.assertEqual(res["after_max_hp"], 772)
        # Shift+B was tapped exactly twice: once to open all bags, once to close all bags cleanly!
        self.assertEqual(keys_sent.count(CHORD_OPEN_ALL_BAGS), 2)
        self.assertEqual(state["open_bags_mask"], 0)
        self.assertFalse(state["char_shown"])
        # Both BoE popups were confirmed via StaticPopup1Button1!
        popup_clicks = [w for _xy, w in left_clicks if w == "StaticPopup1Button1"]
        self.assertEqual(len(popup_clicks), 2)

    def test_make_builtin_equip_probe_detects_equip_strip_kinds_for_bag_bar_setup(self):
        from wowclient.town import make_builtin_equip_probe

        class _RT:
            def __init__(self):
                self.running = True
                self.now = 10.0
                self.last_image = object()

            def clock(self):
                return self.now

            def sleep(self, dt):
                self.now += float(dt)

            def read(self):
                return {"sequence": 1, "game_ms": 1000}

        # Decode returns KIND_EQUIP_STATUS (12) immediately — setup() MUST succeed zero-chat!
        rt = _RT()
        with mock.patch("wowclient.town._read_advancing", return_value={"sequence": 1, "game_ms": 1000}):
            scanner, _probe = make_builtin_equip_probe(
                rt,
                decode_strip=lambda _img: (RO_STRIP_KIND_EQUIP_STATUS, 7, b"\x01" * 20),
                builtin_detect_timeout=0.5,
            )
            setup_res = scanner.setup()
        self.assertTrue(setup_res["ok"], setup_res)
        self.assertEqual(setup_res["mode"], "builtin_addon")
        self.assertTrue(scanner._builtin)

    def test_cli_equip_bags_parser_and_zero_chat_call_chain(self):
        from wowclient.cli import build_parser, cmd_equip_bags
        import wowclient.town as town_mod

        parser = build_parser()
        args = parser.parse_args([
            "equip-bags",
            "--enter-first",
            "--item-ids",
            "7691,7731,9491,7709",
            "--budget",
            "45",
        ])
        self.assertTrue(args.enter_first)
        self.assertEqual(args.item_ids, "7691,7731,9491,7709")
        self.assertFalse(args.auto_all)
        self.assertFalse(args.dry_run)

        args_auto = parser.parse_args(["equip-bags", "--auto-all", "--dry-run"])
        self.assertTrue(args_auto.auto_all)
        self.assertTrue(args_auto.dry_run)
        self.assertIsNone(args_auto.item_ids)

        class _FakeRT:
            def __init__(self):
                self.report = {}
                self.io = SimpleNamespace(capture=lambda *_a, **_k: None)
                self.telemetry = SimpleNamespace(capture=lambda: None)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        emitted = []
        with mock.patch.dict(os.environ, {"WOWCLIENT_NO_CHAT_TYPING": "1"}), \
             mock.patch("wowclient.cli.ClientRuntime.live", return_value=_FakeRT()), \
             mock.patch("wowclient.cli._maybe_enter_first", return_value={"result": "entered_world"}), \
             mock.patch("wowclient.cli.run_equip_bags_zero_chat", return_value={
                 "ok": True,
                 "reason": "equipped_all_bag_items",
                 "paperdoll_before": {1: 0, 2: 0, 7: 0, 10: 0},
                 "paperdoll_after": {1: 7691, 2: 7731, 7: 7709, 10: 9491},
                 "before_max_hp": 662,
                 "after_max_hp": 772,
                 "equipped_items": [
                     {"item_id": 7691, "slot_id": 1},
                     {"item_id": 7731, "slot_id": 2},
                     {"item_id": 9491, "slot_id": 10},
                     {"item_id": 7709, "slot_id": 7},
                 ],
                 "skipped_items": [],
             }) as mock_run, \
             mock.patch("wowclient.cli._run_safe_finish", return_value={"result": "guard_completed"}), \
             mock.patch("wowclient.cli._emit", side_effect=lambda payload, _out: emitted.append(payload)), \
             mock.patch.object(town_mod, "send_chat_command") as mock_chat:
            rc = cmd_equip_bags(args)

        self.assertEqual(rc, 0, emitted)
        mock_chat.assert_not_called()
        mock_run.assert_called_once()
        _, call_kw = mock_run.call_args
        self.assertEqual(call_kw["item_ids"], [7691, 7731, 9491, 7709])
        self.assertFalse(call_kw["auto_all"])
        self.assertFalse(call_kw["dry_run"])
        self.assertEqual(call_kw["budget_s"], 45.0)
        self.assertEqual(emitted[0]["before_max_hp"], 662)
        self.assertEqual(emitted[0]["after_max_hp"], 772)
        self.assertEqual(len(emitted[0]["equipped_items"]), 4)


if __name__ == "__main__":
    unittest.main()
