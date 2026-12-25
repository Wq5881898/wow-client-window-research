import struct
import sys
import unittest
from collections import deque
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.town_probes_client import (
    TRAINER_SCROLL_DOWN_ROW,
    TRAINER_SCROLL_UP_ROW,
    BuiltinEquipProbe,
    BuiltinMailboxProbe,
    BuiltinTrainerProbe,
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
    RO_STRIP_KIND_SPELLBOOK_PAGE,
    RO_STRIP_KIND_TRAINER_PAGE,
    RO_STRIP_KIND_TRAINER_STATUS,
    TRAINER_STATUS_AVAILABLE,
    TRAINER_STATUS_UNAVAILABLE,
    TRAINER_STATUS_USED,
    ro_hash16_lower,
    ro_hash32_lower,
)


# ---------------------------------------------------------------------------
# Binary packet builders matching WowProbeTown.lua / town_probes_codec.py
# ---------------------------------------------------------------------------

_TRAINER_STATUS_HEADER_STRUCT = struct.Struct("<BHHHIHHHHHHHHBBHI")
_TRAINER_ROW_XY_STRUCT = struct.Struct("<HH")
_TRAINER_PAGE_ENTRY_STRUCT = struct.Struct("<HBIHI")
_SPELLBOOK_ENTRY_STRUCT = struct.Struct("<IH")
_MAIL_STATUS_STRUCT = struct.Struct("<BBHHBHBHHHHHHHHHH")
_MAIL_ROW_HEADER_STRUCT = struct.Struct("<HBBIIHHB")
_OPEN_MAIL_ATTACH_HEADER_STRUCT = struct.Struct("<HIHB")
_OPEN_MAIL_ATTACH_ENTRY_STRUCT = struct.Struct("<BHH")
_EQUIP_STATUS_STRUCT = struct.Struct("<BBBBBHHBIB5BHH")
_PAPERDOLL_ENTRY_STRUCT = struct.Struct("<BIHH")
_EQUIP_BAG_ENTRY_STRUCT = struct.Struct("<BBBBHHIB")


def _pack_trainer_status(
    *,
    is_open=True,
    num_services=10,
    scroll_offset=0,
    selected_idx=0,
    selected_cost=0,
    train_xy=(420, 560),
    up_xy=(390, 210),
    down_xy=(390, 490),
    close_xy=(460, 120),
    trainer_pages=1,
    spellbook_pages=1,
    spell_count=5,
    spell_digest=1001,
    row_coords=None,
):
    if row_coords is None:
        row_coords = {r: (250, 200 + r * 20) for r in range(1, 12)}
    buf = bytearray(
        _TRAINER_STATUS_HEADER_STRUCT.pack(
            1 if is_open else 0,
            num_services,
            scroll_offset,
            selected_idx,
            selected_cost,
            train_xy[0],
            train_xy[1],
            up_xy[0],
            up_xy[1],
            down_xy[0],
            down_xy[1],
            close_xy[0],
            close_xy[1],
            trainer_pages,
            spellbook_pages,
            spell_count,
            spell_digest,
        )
    )
    for r in range(1, 12):
        rx, ry = row_coords[r]
        buf.extend(_TRAINER_ROW_XY_STRUCT.pack(rx, ry))
    return (RO_STRIP_KIND_TRAINER_STATUS, bytes(buf))


def _pack_trainer_page(page_idx, total_pages, services):
    buf = bytearray([page_idx, total_pages, len(services)])
    for service_idx, status, name, rank, cost in services:
        buf.extend(
            _TRAINER_PAGE_ENTRY_STRUCT.pack(
                service_idx,
                status,
                ro_hash32_lower(name),
                ro_hash16_lower(rank or ""),
                cost,
            )
        )
    return (RO_STRIP_KIND_TRAINER_PAGE, bytes(buf))


def _pack_spellbook_page(page_idx, total_pages, spells):
    buf = bytearray([page_idx, total_pages, len(spells)])
    for name, rank in spells:
        buf.extend(
            _SPELLBOOK_ENTRY_STRUCT.pack(
                ro_hash32_lower(name),
                ro_hash16_lower(rank or ""),
            )
        )
    return (RO_STRIP_KIND_SPELLBOOK_PAGE, bytes(buf))


def _pack_mail_status(
    *,
    mail_open=True,
    open_mail_shown=False,
    num_items=3,
    total_items=3,
    page_num=1,
    open_mail_id=0,
    visible_rows=3,
    prev_xy=(0, 0),
    next_xy=(340, 480),
    close_xy=(410, 110),
    open_close_xy=(760, 110),
    open_money_xy=(620, 390),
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
    btn_xy=(180, 220),
    subject="",
):
    raw_subj = subject.encode("utf-8")
    payload = (
        _MAIL_ROW_HEADER_STRUCT.pack(
            mail_idx,
            row_idx,
            has_item,
            money,
            cod,
            btn_xy[0],
            btn_xy[1],
            len(raw_subj),
        )
        + raw_subj
    )
    return (RO_STRIP_KIND_MAIL_ROW, payload)


def _pack_open_mail_attach(
    *, open_mail_id=1, cod=0, attachments=((1, 520, 360), (2, 560, 360))
):
    attach_mask = 0
    for slot, _, _ in attachments:
        attach_mask |= 1 << (slot - 1)
    buf = bytearray(
        _OPEN_MAIL_ATTACH_HEADER_STRUCT.pack(
            open_mail_id, cod, attach_mask, len(attachments)
        )
    )
    for slot, rx, ry in attachments:
        buf.extend(_OPEN_MAIL_ATTACH_ENTRY_STRUCT.pack(slot, rx, ry))
    return (RO_STRIP_KIND_OPEN_MAIL_ATTACH, bytes(buf))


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
    open_bags_mask=0x01,
    bag_slots=(16, 14, 14, 12, 10),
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


def _pack_paperdoll_page(page_idx, slots, total_pages=3):
    buf = bytearray([page_idx, total_pages, len(slots)])
    for slot_id, worn_item_id, rx, ry in slots:
        buf.extend(_PAPERDOLL_ENTRY_STRUCT.pack(slot_id, worn_item_id, rx, ry))
    return (RO_STRIP_KIND_PAPERDOLL_PAGE, bytes(buf))


def _pack_equip_bag_page(page_idx, total_pages, items):
    buf = bytearray([page_idx, total_pages, len(items)])
    for bag, slot, frame_idx, item_idx, rx, ry, item_id, locked in items:
        buf.extend(
            _EQUIP_BAG_ENTRY_STRUCT.pack(
                bag,
                slot,
                frame_idx,
                item_idx,
                rx,
                ry,
                item_id,
                1 if locked else 0,
            )
        )
    return (RO_STRIP_KIND_EQUIP_BAG_PAGE, bytes(buf))


class _QueuePacketReader:
    """Deterministic test double for `packet_reader(accepted_kinds, *, timeout_s)`."""

    def __init__(self, packets=(), *, filter_by_kind=True):
        self.queue = deque(packets)
        self.filter_by_kind = filter_by_kind
        self.calls = []

    def extend(self, packets):
        self.queue.extend(packets)

    def __call__(self, accepted_kinds, *, timeout_s=0.0):
        self.calls.append((tuple(accepted_kinds), timeout_s))
        if not self.filter_by_kind:
            return self.queue.popleft() if self.queue else None
        accepted_set = set(accepted_kinds)
        while self.queue:
            pkt = self.queue.popleft()
            if pkt is None:
                return None
            if pkt[0] in accepted_set:
                return pkt
        return None


# ---------------------------------------------------------------------------
# BuiltinTrainerProbe Tests
# ---------------------------------------------------------------------------


class BuiltinTrainerProbeTests(unittest.TestCase):
    def test_matched_available_service_contract_and_rank_sum(self):
        reader = _QueuePacketReader(
            [
                _pack_trainer_status(
                    num_services=14,
                    scroll_offset=2,
                    selected_idx=5,
                    selected_cost=3600,
                    train_xy=(430, 565),
                    close_xy=(465, 118),
                    trainer_pages=2,
                    spellbook_pages=2,
                    spell_count=4,
                    spell_digest=777,
                ),
                _pack_trainer_page(
                    1,
                    2,
                    [
                        (2, TRAINER_STATUS_USED, "Frostbolt", "Rank 1", 100),
                        (5, TRAINER_STATUS_AVAILABLE, "Frostbolt", "Rank 2", 3600),
                    ],
                ),
                _pack_trainer_page(
                    2,
                    2,
                    [
                        (9, TRAINER_STATUS_UNAVAILABLE, "Frostbolt", "Rank 3", 9000),
                        (12, TRAINER_STATUS_AVAILABLE, "Fireball", "Rank 4", 4200),
                    ],
                ),
                _pack_spellbook_page(
                    1,
                    2,
                    [
                        ("Frostbolt", "Rank 1"),
                        ("Arcane Intellect", "Rank 1"),
                    ],
                ),
                _pack_spellbook_page(
                    2,
                    2,
                    [
                        ("FROSTBOLT", "rank 1"),  # tests case-folded hash parity
                        ("Polymorph", "Rank 1"),
                    ],
                ),
            ]
        )

        probe = BuiltinTrainerProbe(reader)
        probe.set_target("frostbolt", "RANK 2")
        snap = probe.snapshot(timeout_s=2.0)

        self.assertTrue(snap["open"])
        self.assertEqual(snap["index"], 5)
        self.assertEqual(snap["available"], 1)
        self.assertEqual(snap["listed"], 1)
        self.assertEqual(snap["row"], 3)  # index 5 - scroll_offset 2
        self.assertEqual(snap["point"], (250, 260))  # row 3 coord
        self.assertEqual(snap["selected"], 5)
        self.assertEqual(snap["cost"], 3600)
        self.assertEqual(snap["train_point"], (430, 565))
        self.assertEqual(snap["known"], 0)  # Rank 2 not yet in spellbook
        self.assertEqual(snap["rank_sum"], 0)
        self.assertEqual(snap["num_services"], 14)
        self.assertEqual(snap["scroll_offset"], 2)
        self.assertEqual(snap["close_xy"], (465, 118))

        # Switching to rankless target reuses both caches (only needs kind 6)
        probe.set_target("Frostbolt", None)
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=14,
                    scroll_offset=2,
                    selected_idx=5,
                    trainer_pages=2,
                    spellbook_pages=2,
                    spell_count=4,
                    spell_digest=777,
                )
            ]
        )
        calls_before = len(reader.calls)
        snap_any_rank = probe.snapshot()
        self.assertEqual(len(reader.calls) - calls_before, 1)
        self.assertEqual(snap_any_rank["listed"], 3)
        self.assertEqual(snap_any_rank["available"], 1)
        self.assertEqual(snap_any_rank["index"], 5)
        self.assertEqual(snap_any_rank["known"], 2)
        expected_rank_sum = (2 * ro_hash16_lower("Rank 1")) % 65521
        self.assertEqual(snap_any_rank["rank_sum"], expected_rank_sum)

    def test_scroll_up_down_and_visible_boundary_mapping(self):
        row_coords = {r: (300 + r, 100 + r * 15) for r in range(1, 12)}
        up_xy = (401, 202)
        down_xy = (403, 504)

        reader = _QueuePacketReader(
            [
                # Snapshot 1: index=15, scroll_offset=0 -> rel_row=15 > 11 -> scroll down (13)
                _pack_trainer_status(
                    num_services=20,
                    scroll_offset=0,
                    up_xy=up_xy,
                    down_xy=down_xy,
                    trainer_pages=1,
                    spellbook_pages=0,
                    spell_count=0,
                    spell_digest=0,
                    row_coords=row_coords,
                ),
                _pack_trainer_page(
                    1,
                    1,
                    [(15, TRAINER_STATUS_AVAILABLE, "寒冰箭", "等级 7", 18000)],
                ),
            ]
        )
        probe = BuiltinTrainerProbe(reader)
        probe.set_target("寒冰箭", "等级 7")

        down_snap = probe.snapshot()
        self.assertEqual(down_snap["row"], TRAINER_SCROLL_DOWN_ROW)
        self.assertEqual(down_snap["row"], 13)
        self.assertEqual(down_snap["point"], down_xy)

        # Snapshot 2: scroll_offset=15 -> rel_row=0 < 1 -> scroll up (12)
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=20,
                    scroll_offset=15,
                    up_xy=up_xy,
                    down_xy=down_xy,
                    trainer_pages=1,
                    spellbook_pages=0,
                    spell_count=0,
                    spell_digest=0,
                    row_coords=row_coords,
                )
            ]
        )
        up_snap = probe.snapshot()
        self.assertEqual(up_snap["row"], TRAINER_SCROLL_UP_ROW)
        self.assertEqual(up_snap["row"], 12)
        self.assertEqual(up_snap["point"], up_xy)

        # Snapshot 3: scroll_offset=14 -> rel_row=1 -> visible top row 1
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=20,
                    scroll_offset=14,
                    up_xy=up_xy,
                    down_xy=down_xy,
                    trainer_pages=1,
                    spellbook_pages=0,
                    spell_count=0,
                    spell_digest=0,
                    row_coords=row_coords,
                )
            ]
        )
        top_snap = probe.snapshot()
        self.assertEqual(top_snap["row"], 1)
        self.assertEqual(top_snap["point"], row_coords[1])

        # Snapshot 4: scroll_offset=4 -> rel_row=11 -> visible bottom row 11
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=20,
                    scroll_offset=4,
                    up_xy=up_xy,
                    down_xy=down_xy,
                    trainer_pages=1,
                    spellbook_pages=0,
                    spell_count=0,
                    spell_digest=0,
                    row_coords=row_coords,
                )
            ]
        )
        bottom_snap = probe.snapshot()
        self.assertEqual(bottom_snap["row"], 11)
        self.assertEqual(bottom_snap["point"], row_coords[11])

        # Snapshot 5: scroll_offset=3 -> rel_row=12 -> scroll down (13)
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=20,
                    scroll_offset=3,
                    up_xy=up_xy,
                    down_xy=down_xy,
                    trainer_pages=1,
                    spellbook_pages=0,
                    spell_count=0,
                    spell_digest=0,
                    row_coords=row_coords,
                )
            ]
        )
        just_below_snap = probe.snapshot()
        self.assertEqual(just_below_snap["row"], 13)
        self.assertEqual(just_below_snap["point"], down_xy)

    def test_trainer_and_spellbook_cache_reuse_and_invalidation(self):
        reader = _QueuePacketReader(
            [
                # Initial cold snapshot (also tests mid-cycle page before status)
                _pack_trainer_page(
                    1,
                    1,
                    [(4, TRAINER_STATUS_AVAILABLE, "Blink", "", 2500)],
                ),
                _pack_trainer_status(
                    num_services=10,
                    scroll_offset=0,
                    trainer_pages=1,
                    spellbook_pages=1,
                    spell_count=10,
                    spell_digest=500,
                ),
                _pack_spellbook_page(1, 1, [("Frostbolt", "Rank 1")]),
            ]
        )
        probe = BuiltinTrainerProbe(reader)
        probe.set_target("Blink")

        s1 = probe.snapshot()
        self.assertTrue(s1["open"])
        self.assertEqual(s1["index"], 4)
        self.assertEqual(s1["known"], 0)
        self.assertEqual(len(reader.calls), 3)

        # Second snapshot: same num_services & spell signature -> only 1 status read
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=10,
                    scroll_offset=1,
                    selected_idx=4,
                    trainer_pages=1,
                    spellbook_pages=1,
                    spell_count=10,
                    spell_digest=500,
                ),
                # Extra page packets left unread in queue prove cache hit
                _pack_trainer_page(1, 1, []),
                _pack_spellbook_page(1, 1, []),
            ]
        )
        calls_before = len(reader.calls)
        s2 = probe.snapshot()
        self.assertEqual(len(reader.calls) - calls_before, 1)
        self.assertEqual(s2["row"], 3)
        self.assertEqual(s2["selected"], 4)
        self.assertEqual(s2["known"], 0)

        # Drain unused extra packets, then simulate post-purchase change:
        # num_services changes 10 -> 9, spell_count/digest changes 10/500 -> 11/999
        reader.queue.clear()
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=9,
                    scroll_offset=0,
                    trainer_pages=1,
                    spellbook_pages=1,
                    spell_count=11,
                    spell_digest=999,
                ),
                _pack_trainer_page(
                    1,
                    1,
                    [(4, TRAINER_STATUS_USED, "Blink", "", 2500)],
                ),
                _pack_spellbook_page(
                    1, 1, [("Frostbolt", "Rank 1"), ("Blink", "")]
                ),
            ]
        )
        s3 = probe.snapshot()
        self.assertEqual(s3["available"], 0)
        self.assertEqual(s3["listed"], 1)
        self.assertEqual(s3["index"], 0)
        self.assertEqual(s3["row"], 0)
        self.assertEqual(s3["point"], (0, 0))
        self.assertEqual(s3["cost"], 0)
        self.assertEqual(s3["known"], 1)

        # force_spellbook=True refreshes spellbook even with identical spell signature
        reader.extend(
            [
                _pack_trainer_status(
                    num_services=9,
                    scroll_offset=0,
                    trainer_pages=1,
                    spellbook_pages=1,
                    spell_count=11,
                    spell_digest=999,
                ),
                _pack_spellbook_page(
                    1,
                    1,
                    [("Frostbolt", "Rank 1"), ("Blink", ""), ("Blink", "")],
                ),
            ]
        )
        calls_before = len(reader.calls)
        s4 = probe.snapshot(force_spellbook=True)
        self.assertEqual(len(reader.calls) - calls_before, 2)
        self.assertEqual(s4["known"], 2)

    def test_closed_trainer_timeout_and_explicit_closed_packet(self):
        # Empty stream -> timeout -> closed snapshot
        empty_reader = _QueuePacketReader([])
        probe = BuiltinTrainerProbe(empty_reader)
        probe.set_target("Frostbolt")
        snap = probe.snapshot(timeout_s=0.1)
        self.assertFalse(snap["open"])
        self.assertEqual(snap["known"], 0)
        self.assertEqual(snap["rank_sum"], 0)
        self.assertEqual(snap["index"], 0)
        self.assertEqual(snap["point"], (0, 0))

        # Explicit open=False status packet
        closed_reader = _QueuePacketReader(
            [
                _pack_trainer_status(
                    is_open=False,
                    num_services=0,
                    trainer_pages=0,
                    spellbook_pages=0,
                    spell_count=0,
                    spell_digest=0,
                )
            ]
        )
        probe2 = BuiltinTrainerProbe(closed_reader)
        probe2.set_target("Frostbolt")
        snap2 = probe2.snapshot()
        self.assertFalse(snap2["open"])
        self.assertEqual(snap2["known"], 0)
        self.assertEqual(snap2["rank_sum"], 0)

    def test_custom_decode_fn_with_list_row_coords_and_corrupt_packet_skip(self):
        def fake_decode(kind, payload):
            if payload == b"bad":
                raise ValueError("corrupted frame")
            if kind == RO_STRIP_KIND_TRAINER_STATUS:
                return {
                    "kind": kind,
                    "open": True,
                    "num_services": 1,
                    "scroll_offset": 0,
                    "selected_idx": 1,
                    "selected_cost": 100,
                    "train_xy": (400, 500),
                    "up_xy": (390, 200),
                    "down_xy": (390, 480),
                    "close_xy": (450, 100),
                    "trainer_pages": 1,
                    "spellbook_pages": 0,
                    "spell_count": 0,
                    "spell_digest": 0,
                    "row_coords": [(100 + i, 200 + i) for i in range(11)],
                }
            return {
                "kind": kind,
                "page_idx": 1,
                "total_pages": 1,
                "count": 1,
                "services": [
                    {
                        "service_idx": 2,
                        "status": TRAINER_STATUS_AVAILABLE,
                        "name_h32": ro_hash32_lower("Fireball"),
                        "rank_h16": 0,
                        "cost": 150,
                    }
                ],
            }

        reader = _QueuePacketReader(
            [
                (RO_STRIP_KIND_TRAINER_STATUS, b"bad"),
                (RO_STRIP_KIND_TRAINER_STATUS, b"ok"),
                (RO_STRIP_KIND_TRAINER_PAGE, b"ok"),
            ],
            filter_by_kind=False,
        )
        probe = BuiltinTrainerProbe(reader, decode_fn=fake_decode)
        probe.set_target("Fireball")
        snap = probe.snapshot()
        self.assertTrue(snap["open"])
        self.assertEqual(snap["row"], 2)
        self.assertEqual(snap["point"], (101, 201))  # 0-based list[row-1]


# ---------------------------------------------------------------------------
# BuiltinMailboxProbe Tests
# ---------------------------------------------------------------------------


class BuiltinMailboxProbeTests(unittest.TestCase):
    def test_read_status_and_timeout(self):
        reader = _QueuePacketReader(
            [
                _pack_mail_status(
                    mail_open=True,
                    open_mail_shown=False,
                    num_items=5,
                    total_items=12,
                    page_num=2,
                    open_mail_id=0,
                    visible_rows=5,
                    prev_xy=(120, 480),
                    next_xy=(340, 480),
                )
            ]
        )
        probe = BuiltinMailboxProbe(reader)
        st = probe.read_status()
        self.assertIsNotNone(st)
        self.assertTrue(st["mail_open"])
        self.assertFalse(st["open_mail_shown"])
        self.assertEqual(st["num_items"], 5)
        self.assertEqual(st["total_items"], 12)
        self.assertEqual(st["page_num"], 2)
        self.assertEqual(st["visible_rows"], 5)
        self.assertEqual(st["prev_xy"], (120, 480))
        self.assertEqual(st["next_xy"], (340, 480))

        # Exhausted queue returns None
        self.assertIsNone(probe.read_status(timeout_s=0.05))

    def test_read_visible_rows_sorted_deduplicated_and_auto_status(self):
        # Out-of-order rows + duplicate row 2 + out-of-range row 5 ignored when visible_rows=3
        reader = _QueuePacketReader(
            [
                _pack_mail_status(mail_open=True, visible_rows=3),
                _pack_mail_row(
                    mail_idx=10, row_idx=3, has_item=1, cod=0, subject="Row Three"
                ),
                _pack_mail_row(
                    mail_idx=8, row_idx=1, has_item=1, cod=0, subject="Row One"
                ),
                _pack_mail_row(
                    mail_idx=99, row_idx=5, has_item=1, cod=0, subject="Ignore Me"
                ),
                _pack_mail_row(
                    mail_idx=9, row_idx=2, has_item=2, cod=0, subject="Row Two"
                ),
                # Should not even be read since all 3 visible rows are complete
                _pack_mail_row(
                    mail_idx=77, row_idx=1, has_item=1, cod=0, subject="Extra"
                ),
            ]
        )
        probe = BuiltinMailboxProbe(reader)
        rows = probe.read_visible_rows()
        self.assertEqual([r["row_idx"] for r in rows], [1, 2, 3])
        self.assertEqual(
            [r["subject"] for r in rows], ["Row One", "Row Two", "Row Three"]
        )
        self.assertEqual(len(reader.queue), 1)  # stopped early after row 2 arrived

        # Passing closed status or visible_rows=0 returns empty without reading
        empty_reader = _QueuePacketReader([])
        probe_empty = BuiltinMailboxProbe(empty_reader)
        self.assertEqual(
            probe_empty.read_visible_rows({"mail_open": False, "visible_rows": 3}),
            [],
        )
        self.assertEqual(
            probe_empty.read_visible_rows({"mail_open": True, "visible_rows": 0}),
            [],
        )
        self.assertEqual(len(empty_reader.calls), 0)

        # Passing pre-fetched open status reads KIND_MAIL_ROW directly without re-reading status
        direct_reader = _QueuePacketReader(
            [
                _pack_mail_row(
                    mail_idx=2, row_idx=2, has_item=1, cod=0, subject="Second"
                ),
                _pack_mail_row(
                    mail_idx=1, row_idx=1, has_item=1, cod=0, subject="First"
                ),
            ]
        )
        direct_probe = BuiltinMailboxProbe(direct_reader)
        direct_rows = direct_probe.read_visible_rows(
            {"mail_open": True, "visible_rows": 2}
        )
        self.assertEqual([r["row_idx"] for r in direct_rows], [1, 2])
        self.assertTrue(
            all(
                kinds == (RO_STRIP_KIND_MAIL_ROW,)
                for kinds, _ in direct_reader.calls
            )
        )

    def test_find_matching_rows_subject_filter_and_cod_exclusion(self):
        rows = [
            {
                "mail_idx": 1,
                "row_idx": 1,
                "has_item": 1,
                "cod": 0,
                "subject": "Auction won: Silk Cloth",
            },
            {
                "mail_idx": 2,
                "row_idx": 2,
                "has_item": 1,
                "cod": 50000,  # COD must be excluded
                "subject": "Auction won: Silk Cloth",
            },
            {
                "mail_idx": 3,
                "row_idx": 3,
                "has_item": 0,  # no attachment -> excluded
                "cod": 0,
                "subject": "Auction won: Empty Notice",
            },
            {
                "mail_idx": 4,
                "row_idx": 4,
                "has_item": 3,
                "cod": 0,
                "subject": "拍卖行成功：符文布",
            },
            {
                "mail_idx": 5,
                "row_idx": 5,
                "has_item": 1,
                "cod": 0,
                "subject": "Gear upgrade package",
            },
        ]

        # No filter -> all non-COD rows with has_item > 0
        all_lootable = BuiltinMailboxProbe.find_matching_rows(rows)
        self.assertEqual([r["mail_idx"] for r in all_lootable], [1, 4, 5])

        # String filter (single substring)
        str_match = BuiltinMailboxProbe.find_matching_rows(
            rows, subject_filter="Auction won"
        )
        self.assertEqual([r["mail_idx"] for r in str_match], [1])

        # String filter with UTF-8 zhCN
        zh_match = BuiltinMailboxProbe.find_matching_rows(
            rows, subject_filter="拍卖行成功"
        )
        self.assertEqual([r["mail_idx"] for r in zh_match], [4])

        # Iterable filter (tuple / generator of multiple substrings)
        iter_match = BuiltinMailboxProbe.find_matching_rows(
            rows, subject_filter=(t for t in ("符文布", "Gear upgrade"))
        )
        self.assertEqual([r["mail_idx"] for r in iter_match], [4, 5])

        # Empty string or empty iterable -> no subject filter applied (still excludes COD & has_item==0)
        self.assertEqual(
            [
                r["mail_idx"]
                for r in BuiltinMailboxProbe.find_matching_rows(
                    rows, subject_filter=""
                )
            ],
            [1, 4, 5],
        )
        self.assertEqual(
            [
                r["mail_idx"]
                for r in BuiltinMailboxProbe.find_matching_rows(
                    rows, subject_filter=[]
                )
            ],
            [1, 4, 5],
        )

    def test_read_open_mail_attachments(self):
        reader = _QueuePacketReader(
            [
                _pack_open_mail_attach(
                    open_mail_id=4,
                    cod=0,
                    attachments=(
                        (1, 510, 355),
                        (3, 590, 355),
                        (12, 670, 435),
                    ),
                )
            ]
        )
        probe = BuiltinMailboxProbe(reader)
        att = probe.read_open_mail_attachments()
        self.assertIsNotNone(att)
        self.assertEqual(att["open_mail_id"], 4)
        self.assertEqual(att["cod"], 0)
        self.assertEqual(att["count"], 3)
        self.assertEqual(att["attach_mask"], (1 << 0) | (1 << 2) | (1 << 11))
        self.assertEqual(
            att["attachments"],
            [
                {"attach_slot": 1, "raw_xy": (510, 355)},
                {"attach_slot": 3, "raw_xy": (590, 355)},
                {"attach_slot": 12, "raw_xy": (670, 435)},
            ],
        )
        self.assertIsNone(probe.read_open_mail_attachments(timeout_s=0.05))


# ---------------------------------------------------------------------------
# BuiltinEquipProbe Tests
# ---------------------------------------------------------------------------


class BuiltinEquipProbeTests(unittest.TestCase):
    def test_read_status_and_timeout(self):
        reader = _QueuePacketReader(
            [
                _pack_equip_status(
                    char_shown=True,
                    paperdoll_shown=True,
                    merchant_shown=False,
                    mail_shown=False,
                    popup_shown=True,
                    popup_xy=(640, 260),
                    cursor_type=CURSOR_TYPE_ITEM,
                    cursor_item_id=19019,
                    open_bags_mask=0b00101,
                    bag_slots=(16, 16, 14, 14, 12),
                    char_close_xy=(385, 92),
                )
            ]
        )
        probe = BuiltinEquipProbe(reader)
        st = probe.read_status()
        self.assertIsNotNone(st)
        self.assertTrue(st["char_shown"])
        self.assertTrue(st["paperdoll_shown"])
        self.assertFalse(st["merchant_shown"])
        self.assertFalse(st["mail_shown"])
        self.assertTrue(st["popup_shown"])
        self.assertEqual(st["popup_xy"], (640, 260))
        self.assertEqual(st["cursor_type"], CURSOR_TYPE_ITEM)
        self.assertEqual(st["cursor_item_id"], 19019)
        self.assertEqual(st["open_bags_mask"], 0b00101)
        self.assertEqual(st["bag_slots"], [16, 16, 14, 14, 12])
        self.assertEqual(st["char_close_xy"], (385, 92))
        self.assertIsNone(probe.read_status(timeout_s=0.05))

    def test_read_paperdoll_three_page_assembly_all_19_slots(self):
        page1 = [(s, 10000 + s, 100 + s, 200 + s) for s in range(1, 9)]
        page2 = [(s, 10000 + s, 100 + s, 200 + s) for s in range(9, 17)]
        page3 = [(s, 10000 + s, 100 + s, 200 + s) for s in range(17, 20)]

        # Deliver pages out-of-order with a duplicate page 1
        reader = _QueuePacketReader(
            [
                _pack_paperdoll_page(3, page3),
                _pack_paperdoll_page(1, page1),
                _pack_paperdoll_page(1, page1),
                _pack_paperdoll_page(2, page2),
            ]
        )
        probe = BuiltinEquipProbe(reader)
        worn = probe.read_paperdoll()

        self.assertEqual(list(worn.keys()), list(range(1, 20)))
        for slot_id in range(1, 20):
            entry = worn[slot_id]
            self.assertEqual(entry["slot_id"], slot_id)
            self.assertEqual(entry["worn_item_id"], 10000 + slot_id)
            self.assertEqual(entry["item_id"], 10000 + slot_id)
            self.assertEqual(entry["raw_xy"], (100 + slot_id, 200 + slot_id))
            self.assertEqual(entry["widget_name"], PAPERDOLL_SLOT_WIDGETS[slot_id])

    def test_read_equippable_bag_items_multi_page(self):
        p1_items = [
            (0, 1, 1, 16, 900, 600, 1111, False),
            (0, 2, 1, 15, 935, 600, 2222, False),
            (0, 3, 1, 14, 970, 600, 3333, True),
            (0, 4, 1, 13, 1005, 600, 4444, False),
            (0, 5, 1, 12, 1040, 600, 5555, False),
        ]
        p2_items = [
            (1, 1, 2, 14, 700, 600, 6666, False),
            (2, 4, 3, 11, 500, 600, 7777, False),
        ]
        # Out-of-order page 2 then page 1
        reader = _QueuePacketReader(
            [
                _pack_equip_bag_page(2, 2, p2_items),
                _pack_equip_bag_page(1, 2, p1_items),
            ]
        )
        probe = BuiltinEquipProbe(reader)
        items = probe.read_equippable_bag_items()

        self.assertEqual(len(items), 7)
        self.assertEqual(
            [it["item_id"] for it in items],
            [1111, 2222, 3333, 4444, 5555, 6666, 7777],
        )
        self.assertTrue(items[2]["locked"])
        self.assertEqual(items[6]["bag"], 2)
        self.assertEqual(items[6]["raw_xy"], (500, 600))

    def test_read_equippable_bag_items_empty_single_page_and_zero_pages(self):
        # Single page with count=0 (page_idx=1, total_pages=1, count=0)
        reader_single_empty = _QueuePacketReader(
            [_pack_equip_bag_page(1, 1, [])]
        )
        probe1 = BuiltinEquipProbe(reader_single_empty)
        self.assertEqual(probe1.read_equippable_bag_items(), [])
        self.assertEqual(len(reader_single_empty.calls), 1)

        # Zero-page empty representation (page_idx=0, total_pages=0, count=0)
        reader_zero_empty = _QueuePacketReader(
            [_pack_equip_bag_page(0, 0, [])]
        )
        probe2 = BuiltinEquipProbe(reader_zero_empty)
        self.assertEqual(probe2.read_equippable_bag_items(), [])
        self.assertEqual(len(reader_zero_empty.calls), 1)

        # Timeout with no packets -> []
        probe3 = BuiltinEquipProbe(_QueuePacketReader([]))
        self.assertEqual(probe3.read_equippable_bag_items(timeout_s=0.05), [])

    def test_read_equippable_bag_items_resets_when_total_pages_changes(self):
        # Page 1/2 arrives, then total_pages changes to 1/1 -> only new generation returned
        reader = _QueuePacketReader(
            [
                _pack_equip_bag_page(
                    1, 2, [(0, 1, 1, 16, 900, 600, 1111, False)]
                ),
                _pack_equip_bag_page(
                    1, 1, [(0, 2, 1, 15, 935, 600, 9999, False)]
                ),
            ]
        )
        probe = BuiltinEquipProbe(reader)
        items = probe.read_equippable_bag_items()
        self.assertEqual([it["item_id"] for it in items], [9999])


if __name__ == "__main__":
    unittest.main()
