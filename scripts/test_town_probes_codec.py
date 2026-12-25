import re
import struct
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from wowclient.town_probes_codec import (
    CURSOR_TYPE_ITEM,
    CURSOR_TYPE_NONE,
    CURSOR_TYPE_OTHER,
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
    RO_STRIP_MAX_PAYLOAD_BYTES,
    TRAINER_STATUS_AVAILABLE,
    TRAINER_STATUS_OTHER,
    TRAINER_STATUS_UNAVAILABLE,
    TRAINER_STATUS_USED,
    decode_town_packet_v2,
    ro_hash16_lower,
    ro_hash32_lower,
)


def _lua_hash32_reference(text: str) -> int:
    """Reference simulation of Lua 5.1 IEEE-754 double `hash32_lower`."""
    raw = text.encode("utf-8")
    h = 0.0
    for b in raw:
        if 65 <= b <= 90:
            b += 32
        h = (h * 31.0 + float(b)) % 4294967291.0
    return int(h)


def _lua_hash16_reference(text: str) -> int:
    """Reference simulation of Lua 5.1 IEEE-754 double `hash16_lower`."""
    raw = text.encode("utf-8")
    h = 0.0
    for b in raw:
        if 65 <= b <= 90:
            b += 32
        h = (h * 31.0 + float(b)) % 65521.0
    return int(h)


def _lua_truncate_utf8_reference(text: str, max_bytes: int = 60) -> bytes:
    """Reference simulation of Lua `truncate_utf8` byte-cut logic."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    cut = max_bytes
    nxt = raw[cut]
    if 128 <= nxt <= 191:
        while cut > 0:
            b = raw[cut - 1]
            cut -= 1
            if b < 128 or b >= 192:
                break
    return raw[:cut]


class HashParityTests(unittest.TestCase):
    def test_empty_and_none_return_zero(self):
        self.assertEqual(ro_hash32_lower(""), 0)
        self.assertEqual(ro_hash32_lower(None), 0)
        self.assertEqual(ro_hash16_lower(""), 0)
        self.assertEqual(ro_hash16_lower(None), 0)

    def test_ascii_mixed_case_folding_and_lua_double_parity(self):
        samples = [
            "Frostbolt",
            "FROSTBOLT",
            "frostbolt",
            "Rank 1",
            "RANK 1",
            "Ice Block",
            "Arcane Intellect (Rank 5)",
            "A" * 80,
            "Z09_-!@#",
        ]
        for s in samples:
            with self.subTest(sample=s):
                self.assertEqual(ro_hash32_lower(s), _lua_hash32_reference(s))
                self.assertEqual(ro_hash16_lower(s), _lua_hash16_reference(s))
                self.assertEqual(ro_hash32_lower(s), ro_hash32_lower(s.lower()))
                self.assertEqual(ro_hash16_lower(s), ro_hash16_lower(s.lower()))
                self.assertEqual(
                    ro_hash32_lower(s), ro_hash32_lower(s.encode("utf-8"))
                )
                self.assertEqual(
                    ro_hash16_lower(s), ro_hash16_lower(s.encode("utf-8"))
                )

    def test_utf8_chinese_and_mixed_strings(self):
        samples = [
            "寒冰箭",
            "等级 7",
            "寒冰屏障",
            "奥术智慧 Rank 4",
            "AUCTION HOUSE: 拍卖行成功",
            "Éclair de givre",
        ]
        for s in samples:
            with self.subTest(sample=s):
                h32 = ro_hash32_lower(s)
                h16 = ro_hash16_lower(s)
                self.assertEqual(h32, _lua_hash32_reference(s))
                self.assertEqual(h16, _lua_hash16_reference(s))
                self.assertTrue(0 < h32 < 4294967291)
                self.assertTrue(0 <= h16 < 65521)

    def test_known_hash_vectors(self):
        # Verify exact arithmetic for short inputs:
        # "Ab" -> 'a'=97, 'b'=98 -> (97*31 + 98) = 3105
        self.assertEqual(ro_hash32_lower("Ab"), 3105)
        self.assertEqual(ro_hash16_lower("Ab"), 3105)
        # "Rank 1" == "rank 1"
        self.assertEqual(ro_hash32_lower("Rank 1"), ro_hash32_lower("rank 1"))
        self.assertEqual(ro_hash16_lower("Rank 1"), ro_hash16_lower("rank 1"))
        # Distinct spells must not collide
        self.assertNotEqual(
            ro_hash32_lower("Frostbolt"), ro_hash32_lower("Fireball")
        )
        self.assertNotEqual(ro_hash32_lower("寒冰箭"), ro_hash32_lower("火球术"))


class TownPacketV2RoundTripTests(unittest.TestCase):
    def test_kind_6_trainer_status(self):
        rows = [(110 + i * 2, 520 - i * 16) for i in range(1, 12)]
        payload = bytearray(
            struct.pack(
                "<BHHHIHHHHHHHHBBHI",
                1,          # open
                42,         # num_services
                11,         # scroll_offset
                15,         # selected_idx
                7600,       # selected_cost
                287, 318,   # train_xy
                320, 500,   # up_xy
                320, 340,   # down_xy
                355, 615,   # close_xy
                9,          # trainer_pages
                4,          # spellbook_pages
                37,         # spell_count
                1234567890, # spell_digest
            )
        )
        for rx, ry in rows:
            payload.extend(struct.pack("<HH", rx, ry))
        self.assertEqual(len(payload), 79)
        self.assertLessEqual(len(payload), RO_STRIP_MAX_PAYLOAD_BYTES)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_TRAINER_STATUS, payload)
        self.assertEqual(decoded["kind"], 6)
        self.assertTrue(decoded["open"])
        self.assertEqual(decoded["num_services"], 42)
        self.assertEqual(decoded["scroll_offset"], 11)
        self.assertEqual(decoded["selected_idx"], 15)
        self.assertEqual(decoded["selected_cost"], 7600)
        self.assertEqual(decoded["train_xy"], (287, 318))
        self.assertEqual(decoded["up_xy"], (320, 500))
        self.assertEqual(decoded["down_xy"], (320, 340))
        self.assertEqual(decoded["close_xy"], (355, 615))
        self.assertEqual(decoded["trainer_pages"], 9)
        self.assertEqual(decoded["spellbook_pages"], 4)
        self.assertEqual(decoded["spell_count"], 37)
        self.assertEqual(decoded["spell_digest"], 1234567890)
        self.assertEqual(
            decoded["row_coords"], {i + 1: xy for i, xy in enumerate(rows)}
        )

    def test_kind_7_trainer_page_full_and_empty(self):
        entries = [
            (2, TRAINER_STATUS_AVAILABLE, ro_hash32_lower("Frostbolt"), ro_hash16_lower("Rank 7"), 18000),
            (3, TRAINER_STATUS_UNAVAILABLE, ro_hash32_lower("Ice Block"), ro_hash16_lower(""), 22000),
            (4, TRAINER_STATUS_USED, ro_hash32_lower("Fireball"), ro_hash16_lower("Rank 6"), 0),
            (5, TRAINER_STATUS_OTHER, ro_hash32_lower("寒冰箭"), ro_hash16_lower("等级 7"), 500),
            (270, TRAINER_STATUS_AVAILABLE, ro_hash32_lower("Blink"), ro_hash16_lower(""), 99999),
        ]
        payload = bytearray(struct.pack("<BBB", 2, 5, len(entries)))
        for idx, st, nh, rh, cost in entries:
            payload.extend(struct.pack("<HBIHI", idx, st, nh, rh, cost))
        self.assertEqual(len(payload), 68)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, payload)
        self.assertEqual(decoded["page_idx"], 2)
        self.assertEqual(decoded["total_pages"], 5)
        self.assertEqual(decoded["count"], 5)
        self.assertEqual(len(decoded["services"]), 5)
        self.assertEqual(decoded["services"][0]["status_name"], "available")
        self.assertEqual(decoded["services"][1]["status_name"], "unavailable")
        self.assertEqual(decoded["services"][2]["status_name"], "used")
        self.assertEqual(decoded["services"][3]["status_name"], "other")
        self.assertEqual(decoded["services"][4]["service_idx"], 270)
        self.assertEqual(decoded["services"][4]["cost"], 99999)

        empty = decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, b"\x01\x01\x00")
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["services"], [])

    def test_kind_8_spellbook_page_max_12(self):
        spells = [
            (ro_hash32_lower(f"Spell {i}"), ro_hash16_lower(f"Rank {i}"))
            for i in range(1, 13)
        ]
        payload = bytearray(struct.pack("<BBB", 1, 3, 12))
        for nh, rh in spells:
            payload.extend(struct.pack("<IH", nh, rh))
        self.assertEqual(len(payload), 75)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_SPELLBOOK_PAGE, payload)
        self.assertEqual(decoded["page_idx"], 1)
        self.assertEqual(decoded["total_pages"], 3)
        self.assertEqual(decoded["count"], 12)
        self.assertEqual(
            [(s["name_h32"], s["rank_h16"]) for s in decoded["spells"]], spells
        )

    def test_kind_9_mail_status(self):
        payload = struct.pack(
            "<BBHHBHBHHHHHHHHHH",
            1,   # mail_open
            1,   # open_mail_shown
            14,  # num_items
            14,  # total_items
            2,   # page_num
            9,   # open_mail_id
            7,   # visible_rows
            72, 160,    # prev_xy
            0, 0,       # next_xy (disabled -> 0,0)
            345, 612,   # close_xy
            680, 612,   # open_close_xy
            450, 290,   # open_money_xy
        )
        self.assertEqual(len(payload), 30)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_MAIL_STATUS, payload)
        self.assertEqual(decoded["kind"], 9)
        self.assertTrue(decoded["mail_open"])
        self.assertTrue(decoded["open_mail_shown"])
        self.assertEqual(decoded["num_items"], 14)
        self.assertEqual(decoded["total_items"], 14)
        self.assertEqual(decoded["page_num"], 2)
        self.assertEqual(decoded["open_mail_id"], 9)
        self.assertEqual(decoded["visible_rows"], 7)
        self.assertEqual(decoded["prev_xy"], (72, 160))
        self.assertEqual(decoded["next_xy"], (0, 0))
        self.assertEqual(decoded["close_xy"], (345, 612))
        self.assertEqual(decoded["open_close_xy"], (680, 612))
        self.assertEqual(decoded["open_money_xy"], (450, 290))

    def test_kind_10_mail_row_utf8_and_truncation(self):
        # Exact 60-byte UTF-8 Chinese subject (20 chars * 3 bytes = 60 bytes)
        subj_60 = "拍卖行购买的法系装备请查收测试邮件主题一"
        subj_bytes = _lua_truncate_utf8_reference(subj_60 + "多余后缀", 60)
        self.assertEqual(len(subj_bytes), 60)
        payload = (
            struct.pack("<HBBIIHHB", 12, 5, 3, 50000, 0, 88, 412, len(subj_bytes))
            + subj_bytes
        )
        self.assertEqual(len(payload), 77)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_MAIL_ROW, payload)
        self.assertEqual(decoded["mail_idx"], 12)
        self.assertEqual(decoded["row_idx"], 5)
        self.assertEqual(decoded["has_item"], 3)
        self.assertEqual(decoded["money"], 50000)
        self.assertEqual(decoded["cod"], 0)
        self.assertEqual(decoded["btn_xy"], (88, 412))
        self.assertEqual(decoded["subject_len"], 60)
        self.assertEqual(decoded["subject"], subj_60)

        # Also verify mid-character broken UTF-8 bytes are tolerated via errors='ignore'
        broken_utf8 = "测试".encode("utf-8") + b"\xe4\xb8"
        broken_payload = (
            struct.pack("<HBBIIHHB", 1, 1, 1, 0, 2500, 64, 500, len(broken_utf8))
            + broken_utf8
        )
        decoded_broken = decode_town_packet_v2(RO_STRIP_KIND_MAIL_ROW, broken_payload)
        self.assertEqual(decoded_broken["subject"], "测试")
        self.assertEqual(decoded_broken["cod"], 2500)

    def test_kind_11_open_mail_attach_max_12(self):
        attach_mask = (1 << 12) - 1
        payload = bytearray(struct.pack("<HIHB", 9, 0, attach_mask, 12))
        expected = []
        for slot in range(1, 13):
            rx, ry = 410 + slot * 20, 260
            payload.extend(struct.pack("<BHH", slot, rx, ry))
            expected.append({"attach_slot": slot, "raw_xy": (rx, ry)})
        self.assertEqual(len(payload), 69)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_OPEN_MAIL_ATTACH, payload)
        self.assertEqual(decoded["open_mail_id"], 9)
        self.assertEqual(decoded["cod"], 0)
        self.assertEqual(decoded["attach_mask"], 0x0FFF)
        self.assertEqual(decoded["count"], 12)
        self.assertEqual(decoded["attachments"], expected)

    def test_kind_12_equip_status(self):
        payload = struct.pack(
            "<BBBBBHHBIB5BHH",
            1, 1, 0, 0, 1,       # char, paperdoll, merchant, mail, popup
            512, 384,            # popup_xy
            CURSOR_TYPE_ITEM,    # cursor_type
            40402,               # cursor_item_id
            0b00101,             # open_bags_mask (bags 0 and 2)
            16, 14, 16, 18, 20,  # bag_slots[0..4]
            345, 620,            # char_close_xy
        )
        self.assertEqual(len(payload), 24)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_EQUIP_STATUS, payload)
        self.assertTrue(decoded["char_shown"])
        self.assertTrue(decoded["paperdoll_shown"])
        self.assertFalse(decoded["merchant_shown"])
        self.assertFalse(decoded["mail_shown"])
        self.assertTrue(decoded["popup_shown"])
        self.assertEqual(decoded["popup_xy"], (512, 384))
        self.assertEqual(decoded["cursor_type"], CURSOR_TYPE_ITEM)
        self.assertEqual(decoded["cursor_type_name"], "item")
        self.assertEqual(decoded["cursor_item_id"], 40402)
        self.assertEqual(decoded["open_bags_mask"], 5)
        self.assertEqual(decoded["bag_slots"], [16, 14, 16, 18, 20])
        self.assertEqual(decoded["char_close_xy"], (345, 620))

        # Verify none and other cursor types
        for ctype, cname in ((CURSOR_TYPE_NONE, "none"), (CURSOR_TYPE_OTHER, "other")):
            p2 = struct.pack(
                "<BBBBBHHBIB5BHH",
                1, 1, 0, 0, 0, 0, 0, ctype, 0, 0, 16, 0, 0, 0, 0, 345, 620
            )
            d2 = decode_town_packet_v2(RO_STRIP_KIND_EQUIP_STATUS, p2)
            self.assertEqual(d2["cursor_type_name"], cname)

    def test_kind_13_paperdoll_pages_cover_1_to_19(self):
        ranges = [(1, 1, 8), (2, 9, 16), (3, 17, 19)]
        all_slots = {}
        for page_idx, s0, s1 in ranges:
            cnt = s1 - s0 + 1
            payload = bytearray(struct.pack("<BBB", page_idx, 3, cnt))
            for sid in range(s0, s1 + 1):
                payload.extend(struct.pack("<BIHH", sid, 10000 + sid, 50 + sid, 400 - sid))
            self.assertEqual(len(payload), 3 + cnt * 9)
            self.assertLessEqual(len(payload), 75)

            decoded = decode_town_packet_v2(RO_STRIP_KIND_PAPERDOLL_PAGE, payload)
            self.assertEqual(decoded["page_idx"], page_idx)
            self.assertEqual(decoded["total_pages"], 3)
            self.assertEqual(decoded["count"], cnt)
            for entry in decoded["slots"]:
                sid = entry["slot_id"]
                self.assertEqual(entry["worn_item_id"], 10000 + sid)
                self.assertEqual(entry["raw_xy"], (50 + sid, 400 - sid))
                self.assertEqual(entry["widget_name"], PAPERDOLL_SLOT_WIDGETS[sid])
                all_slots[sid] = entry
        self.assertEqual(sorted(all_slots.keys()), list(range(1, 20)))

    def test_kind_14_equip_bag_page_max_5(self):
        items = [
            (0, 1, 1, 16, 820, 210, 41234, 0),
            (1, 5, 2, 10, 760, 250, 50001, 1),
            (2, 12, 0, 5, 0, 0, 19019, 0),
            (3, 3, 4, 14, 700, 300, 32837, 0),
            (4, 20, 5, 1, 640, 340, 49623, 1),
        ]
        payload = bytearray(struct.pack("<BBB", 1, 2, 5))
        for bag, slot, fidx, iidx, rx, ry, iid, locked in items:
            payload.extend(
                struct.pack("<BBBBHHIB", bag, slot, fidx, iidx, rx, ry, iid, locked)
            )
        self.assertEqual(len(payload), 68)

        decoded = decode_town_packet_v2(RO_STRIP_KIND_EQUIP_BAG_PAGE, payload)
        self.assertEqual(decoded["page_idx"], 1)
        self.assertEqual(decoded["total_pages"], 2)
        self.assertEqual(decoded["count"], 5)
        self.assertEqual(len(decoded["items"]), 5)
        self.assertFalse(decoded["items"][0]["locked"])
        self.assertTrue(decoded["items"][1]["locked"])
        self.assertEqual(decoded["items"][2]["raw_xy"], (0, 0))
        self.assertEqual(decoded["items"][4]["item_id"], 49623)


class MalformedPayloadRejectionTests(unittest.TestCase):
    def test_unknown_kinds_rejected(self):
        for bad_kind in (-1, 0, 1, 2, 3, 4, 5, 15, 255):
            with self.subTest(kind=bad_kind):
                with self.assertRaises(ValueError):
                    decode_town_packet_v2(bad_kind, b"")

    def test_non_bytes_and_oversized_payload_rejected(self):
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_EQUIP_STATUS, "not-bytes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_MAIL_ROW, b"\x00" * 86)

    def test_truncated_and_trailing_bytes_rejected(self):
        # Kind 6: must be 79 bytes
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_STATUS, b"\x00" * 78)
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_STATUS, b"\x00" * 80)

        # Kind 7: truncated entry / trailing byte / count > 5 / bad status
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, b"\x01\x01")
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, b"\x01\x01\x01" + b"\x00" * 12)
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, b"\x01\x01\x00\xff")
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, b"\x01\x01\x06" + b"\x00" * (6 * 13))
        bad_status = b"\x01\x01\x01" + struct.pack("<HBIHI", 1, 4, 0, 0, 0)
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_TRAINER_PAGE, bad_status)

        # Kind 8: count > 12 / truncated / bad page_idx
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_SPELLBOOK_PAGE, b"\x01\x01\x0d" + b"\x00" * (13 * 6))
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_SPELLBOOK_PAGE, b"\x02\x01\x00")
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_SPELLBOOK_PAGE, b"\x01\x01\x01\x00\x00")

        # Kind 9: wrong length / visible_rows > 7 / invalid bool
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_MAIL_STATUS, b"\x00" * 29)
        bad_mail_rows = struct.pack(
            "<BBHHBHBHHHHHHHHHH",
            1, 0, 10, 10, 1, 0, 8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_MAIL_STATUS, bad_mail_rows)
        bad_mail_bool = struct.pack(
            "<BBHHBHBHHHHHHHHHH",
            2, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_MAIL_STATUS, bad_mail_bool)

        # Kind 10: row_idx out of range / subj_len > 60 / truncated subject
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_MAIL_ROW, struct.pack("<HBBIIHHB", 1, 0, 0, 0, 0, 0, 0, 0)
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_MAIL_ROW, struct.pack("<HBBIIHHB", 1, 8, 0, 0, 0, 0, 0, 0)
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_MAIL_ROW,
                struct.pack("<HBBIIHHB", 1, 1, 0, 0, 0, 0, 0, 61) + b"a" * 61,
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_MAIL_ROW,
                struct.pack("<HBBIIHHB", 1, 1, 0, 0, 0, 0, 0, 5) + b"abc",
            )

        # Kind 11: bad attach_mask / count > 12 / slot out of range / duplicate slot
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_OPEN_MAIL_ATTACH, struct.pack("<HIHB", 1, 0, 0x1000, 0)
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_OPEN_MAIL_ATTACH,
                struct.pack("<HIHB", 1, 0, 1, 1) + struct.pack("<BHH", 13, 10, 10),
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_OPEN_MAIL_ATTACH,
                struct.pack("<HIHB", 1, 0, 3, 2)
                + struct.pack("<BHH", 1, 10, 10)
                + struct.pack("<BHH", 1, 20, 20),
            )

        # Kind 12: bad length / bad cursor_type / bad open_bags_mask
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_EQUIP_STATUS, b"\x00" * 23)
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_EQUIP_STATUS,
                struct.pack("<BBBBBHHBIB5BHH", 1, 1, 0, 0, 0, 0, 0, 3, 0, 0, 16, 0, 0, 0, 0, 0, 0),
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_EQUIP_STATUS,
                struct.pack("<BBBBBHHBIB5BHH", 1, 1, 0, 0, 0, 0, 0, 0, 0, 0x20, 16, 0, 0, 0, 0, 0, 0),
            )

        # Kind 13: total_pages != 3 / slot_id 0 or 20 / duplicate slot_id
        with self.assertRaises(ValueError):
            decode_town_packet_v2(RO_STRIP_KIND_PAPERDOLL_PAGE, b"\x01\x02\x00")
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_PAPERDOLL_PAGE,
                b"\x01\x03\x01" + struct.pack("<BIHH", 20, 1, 10, 10),
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_PAPERDOLL_PAGE,
                b"\x01\x03\x02"
                + struct.pack("<BIHH", 1, 10, 10, 10)
                + struct.pack("<BIHH", 1, 20, 20, 20),
            )

        # Kind 14: bag > 4 / frame_idx > 5 / locked not 0/1 / count > 5
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_EQUIP_BAG_PAGE,
                b"\x01\x01\x01" + struct.pack("<BBBBHHIB", 5, 1, 1, 1, 0, 0, 100, 0),
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_EQUIP_BAG_PAGE,
                b"\x01\x01\x01" + struct.pack("<BBBBHHIB", 0, 1, 6, 1, 0, 0, 100, 0),
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_EQUIP_BAG_PAGE,
                b"\x01\x01\x01" + struct.pack("<BBBBHHIB", 0, 1, 1, 1, 0, 0, 100, 2),
            )
        with self.assertRaises(ValueError):
            decode_town_packet_v2(
                RO_STRIP_KIND_EQUIP_BAG_PAGE, b"\x01\x01\x06" + b"\x00" * (6 * 13)
            )


class LuaKindSyncGuardTests(unittest.TestCase):
    def test_lua_town_probe_kinds_and_safety(self):
        lua_path = SCRIPTS_DIR.parent / "probes" / "WowProbeWotLK" / "WowProbeTown.lua"
        text = lua_path.read_text(encoding="utf-8")
        lua_kinds = {
            name: int(val)
            for name, val in re.findall(r"^\s*local\s+KIND_([A-Z0-9_]+)\s*=\s*(\d+)\b", text, re.M)
        }
        expected = {
            "MERCHANT_STATUS": 1,
            "BAG_PAGE": 2,
            "BAG_BAR": 3,
            "TRAINER_STATUS": RO_STRIP_KIND_TRAINER_STATUS,
            "TRAINER_PAGE": RO_STRIP_KIND_TRAINER_PAGE,
            "SPELLBOOK_PAGE": RO_STRIP_KIND_SPELLBOOK_PAGE,
            "MAIL_STATUS": RO_STRIP_KIND_MAIL_STATUS,
            "MAIL_ROW": RO_STRIP_KIND_MAIL_ROW,
            "OPEN_MAIL_ATTACH": RO_STRIP_KIND_OPEN_MAIL_ATTACH,
            "EQUIP_STATUS": RO_STRIP_KIND_EQUIP_STATUS,
            "PAPERDOLL_PAGE": RO_STRIP_KIND_PAPERDOLL_PAGE,
            "EQUIP_BAG_PAGE": RO_STRIP_KIND_EQUIP_BAG_PAGE,
        }
        self.assertEqual(lua_kinds, expected)
        # Ensure no bare IsEnabled() without == 1 and no forbidden mutation/click APIs
        self.assertIsNone(re.search(r":IsEnabled\(\)\s*(then|and|or)", text))
        self.assertIsNone(re.search(r":\s*Click\s*\(", text))


if __name__ == "__main__":
    unittest.main()
