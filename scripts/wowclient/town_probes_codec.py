"""Decoders and deterministic hashes for WowProbeTown.lua v2 packets (kinds 6..14).

Decoupled pure-Python codec module covering the zero-chat Trainer (6..8),
Mailbox (9..11), and Equip/Paperdoll (12..14) read-only micro-strip protocol.
"""

from __future__ import annotations

import struct
from typing import Any

RO_STRIP_MAGIC = 0x5A
RO_STRIP_MAX_PAYLOAD_BYTES = 85

RO_STRIP_KIND_TRAINER_STATUS = 6
RO_STRIP_KIND_TRAINER_PAGE = 7
RO_STRIP_KIND_SPELLBOOK_PAGE = 8
RO_STRIP_KIND_MAIL_STATUS = 9
RO_STRIP_KIND_MAIL_ROW = 10
RO_STRIP_KIND_OPEN_MAIL_ATTACH = 11
RO_STRIP_KIND_EQUIP_STATUS = 12
RO_STRIP_KIND_PAPERDOLL_PAGE = 13
RO_STRIP_KIND_EQUIP_BAG_PAGE = 14

RO_STRIP_V2_KINDS = frozenset(
    (
        RO_STRIP_KIND_TRAINER_STATUS,
        RO_STRIP_KIND_TRAINER_PAGE,
        RO_STRIP_KIND_SPELLBOOK_PAGE,
        RO_STRIP_KIND_MAIL_STATUS,
        RO_STRIP_KIND_MAIL_ROW,
        RO_STRIP_KIND_OPEN_MAIL_ATTACH,
        RO_STRIP_KIND_EQUIP_STATUS,
        RO_STRIP_KIND_PAPERDOLL_PAGE,
        RO_STRIP_KIND_EQUIP_BAG_PAGE,
    )
)

TRAINER_STATUS_AVAILABLE = 0
TRAINER_STATUS_UNAVAILABLE = 1
TRAINER_STATUS_USED = 2
TRAINER_STATUS_OTHER = 3
TRAINER_STATUS_NAMES = {
    TRAINER_STATUS_AVAILABLE: "available",
    TRAINER_STATUS_UNAVAILABLE: "unavailable",
    TRAINER_STATUS_USED: "used",
    TRAINER_STATUS_OTHER: "other",
}

CURSOR_TYPE_NONE = 0
CURSOR_TYPE_ITEM = 1
CURSOR_TYPE_OTHER = 2
CURSOR_TYPE_NAMES = {
    CURSOR_TYPE_NONE: "none",
    CURSOR_TYPE_ITEM: "item",
    CURSOR_TYPE_OTHER: "other",
}

PAPERDOLL_SLOT_WIDGETS = {
    1: "CharacterHeadSlot",
    2: "CharacterNeckSlot",
    3: "CharacterShoulderSlot",
    4: "CharacterShirtSlot",
    5: "CharacterChestSlot",
    6: "CharacterWaistSlot",
    7: "CharacterLegsSlot",
    8: "CharacterFeetSlot",
    9: "CharacterWristSlot",
    10: "CharacterHandsSlot",
    11: "CharacterFinger0Slot",
    12: "CharacterFinger1Slot",
    13: "CharacterTrinket0Slot",
    14: "CharacterTrinket1Slot",
    15: "CharacterBackSlot",
    16: "CharacterMainHandSlot",
    17: "CharacterSecondaryHandSlot",
    18: "CharacterRangedSlot",
    19: "CharacterTabardSlot",
}

_HASH32_MOD = 4294967291
_HASH16_MOD = 65521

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


def ro_hash32_lower(text: str | bytes | None) -> int:
    """Deterministic ASCII-folded UTF-8 32-bit hash matching Lua `hash32_lower`."""
    if not text:
        return 0
    raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    h = 0
    for b in raw:
        if 65 <= b <= 90:
            b += 32
        h = (h * 31 + b) % _HASH32_MOD
    return h


def ro_hash16_lower(text: str | bytes | None) -> int:
    """Deterministic ASCII-folded UTF-8 16-bit hash matching Lua `hash16_lower`."""
    if not text:
        return 0
    raw = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    h = 0
    for b in raw:
        if 65 <= b <= 90:
            b += 32
        h = (h * 31 + b) % _HASH16_MOD
    return h


def _as_bytes(payload: bytes | bytearray | memoryview) -> bytes:
    if isinstance(payload, bytes):
        data = payload
    elif isinstance(payload, (bytearray, memoryview)):
        data = bytes(payload)
    else:
        raise ValueError(f"payload must be bytes-like, got {type(payload).__name__}")
    if len(data) > RO_STRIP_MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"payload length {len(data)} exceeds max {RO_STRIP_MAX_PAYLOAD_BYTES}"
        )
    return data


def _require_bool_u8(val: int, name: str) -> bool:
    if val not in (0, 1):
        raise ValueError(f"invalid boolean byte for {name}: {val}")
    return bool(val)


def _validate_page_header(
    page_idx: int, total_pages: int, count: int, max_count: int, label: str
) -> None:
    if count > max_count:
        raise ValueError(f"{label}: count {count} exceeds max {max_count}")
    if total_pages == 0:
        if page_idx != 0 or count != 0:
            raise ValueError(
                f"{label}: total_pages=0 requires page_idx=0 and count=0 "
                f"(got page_idx={page_idx}, count={count})"
            )
    else:
        if not (1 <= page_idx <= total_pages):
            raise ValueError(
                f"{label}: page_idx {page_idx} out of range 1..{total_pages}"
            )


def _decode_trainer_status(data: bytes) -> dict[str, Any]:
    if len(data) != 79:
        raise ValueError(f"trainer_status payload must be 79 bytes, got {len(data)}")
    (
        open_flag,
        num_services,
        scroll_offset,
        selected_idx,
        selected_cost,
        train_x,
        train_y,
        up_x,
        up_y,
        down_x,
        down_y,
        close_x,
        close_y,
        trainer_pages,
        spellbook_pages,
        spell_count,
        spell_digest,
    ) = _TRAINER_STATUS_HEADER_STRUCT.unpack_from(data, 0)
    is_open = _require_bool_u8(open_flag, "open")
    row_coords: dict[int, tuple[int, int]] = {}
    off = _TRAINER_STATUS_HEADER_STRUCT.size  # 35
    for row in range(1, 12):
        rx, ry = _TRAINER_ROW_XY_STRUCT.unpack_from(data, off)
        row_coords[row] = (rx, ry)
        off += 4
    return {
        "kind": RO_STRIP_KIND_TRAINER_STATUS,
        "open": is_open,
        "num_services": num_services,
        "scroll_offset": scroll_offset,
        "selected_idx": selected_idx,
        "selected_cost": selected_cost,
        "train_xy": (train_x, train_y),
        "up_xy": (up_x, up_y),
        "down_xy": (down_x, down_y),
        "close_xy": (close_x, close_y),
        "trainer_pages": trainer_pages,
        "spellbook_pages": spellbook_pages,
        "spell_count": spell_count,
        "spell_digest": spell_digest,
        "row_coords": row_coords,
    }


def _decode_trainer_page(data: bytes) -> dict[str, Any]:
    if len(data) < 3:
        raise ValueError(f"trainer_page payload too short: {len(data)}")
    page_idx, total_pages, count = data[0], data[1], data[2]
    _validate_page_header(page_idx, total_pages, count, 5, "trainer_page")
    expected_len = 3 + count * _TRAINER_PAGE_ENTRY_STRUCT.size
    if len(data) != expected_len:
        raise ValueError(
            f"trainer_page length mismatch: expected {expected_len}, got {len(data)}"
        )
    services = []
    off = 3
    for _ in range(count):
        service_idx, status, name_h32, rank_h16, cost = (
            _TRAINER_PAGE_ENTRY_STRUCT.unpack_from(data, off)
        )
        if status not in TRAINER_STATUS_NAMES:
            raise ValueError(f"trainer_page: invalid status {status}")
        services.append(
            {
                "service_idx": service_idx,
                "status": status,
                "status_name": TRAINER_STATUS_NAMES[status],
                "name_h32": name_h32,
                "rank_h16": rank_h16,
                "cost": cost,
            }
        )
        off += _TRAINER_PAGE_ENTRY_STRUCT.size
    return {
        "kind": RO_STRIP_KIND_TRAINER_PAGE,
        "page_idx": page_idx,
        "total_pages": total_pages,
        "count": count,
        "services": services,
    }


def _decode_spellbook_page(data: bytes) -> dict[str, Any]:
    if len(data) < 3:
        raise ValueError(f"spellbook_page payload too short: {len(data)}")
    page_idx, total_pages, count = data[0], data[1], data[2]
    _validate_page_header(page_idx, total_pages, count, 12, "spellbook_page")
    expected_len = 3 + count * _SPELLBOOK_ENTRY_STRUCT.size
    if len(data) != expected_len:
        raise ValueError(
            f"spellbook_page length mismatch: expected {expected_len}, got {len(data)}"
        )
    spells = []
    off = 3
    for _ in range(count):
        name_h32, rank_h16 = _SPELLBOOK_ENTRY_STRUCT.unpack_from(data, off)
        spells.append({"name_h32": name_h32, "rank_h16": rank_h16})
        off += _SPELLBOOK_ENTRY_STRUCT.size
    return {
        "kind": RO_STRIP_KIND_SPELLBOOK_PAGE,
        "page_idx": page_idx,
        "total_pages": total_pages,
        "count": count,
        "spells": spells,
    }


def _decode_mail_status(data: bytes) -> dict[str, Any]:
    if len(data) != 30:
        raise ValueError(f"mail_status payload must be 30 bytes, got {len(data)}")
    (
        mail_open,
        open_mail_shown,
        num_items,
        total_items,
        page_num,
        open_mail_id,
        visible_rows,
        prev_x,
        prev_y,
        next_x,
        next_y,
        close_x,
        close_y,
        open_close_x,
        open_close_y,
        open_money_x,
        open_money_y,
    ) = _MAIL_STATUS_STRUCT.unpack_from(data, 0)
    is_mail_open = _require_bool_u8(mail_open, "mail_open")
    is_open_mail = _require_bool_u8(open_mail_shown, "open_mail_shown")
    if visible_rows > 7:
        raise ValueError(f"mail_status: visible_rows {visible_rows} exceeds 7")
    return {
        "kind": RO_STRIP_KIND_MAIL_STATUS,
        "mail_open": is_mail_open,
        "open_mail_shown": is_open_mail,
        "num_items": num_items,
        "total_items": total_items,
        "page_num": page_num,
        "open_mail_id": open_mail_id,
        "visible_rows": visible_rows,
        "prev_xy": (prev_x, prev_y),
        "next_xy": (next_x, next_y),
        "close_xy": (close_x, close_y),
        "open_close_xy": (open_close_x, open_close_y),
        "open_money_xy": (open_money_x, open_money_y),
    }


def _decode_mail_row(data: bytes) -> dict[str, Any]:
    if len(data) < _MAIL_ROW_HEADER_STRUCT.size:
        raise ValueError(f"mail_row payload too short: {len(data)}")
    mail_idx, row_idx, has_item, money, cod, btn_x, btn_y, subj_len = (
        _MAIL_ROW_HEADER_STRUCT.unpack_from(data, 0)
    )
    if not (1 <= row_idx <= 7):
        raise ValueError(f"mail_row: row_idx {row_idx} out of range 1..7")
    if subj_len > 60:
        raise ValueError(f"mail_row: subj_len {subj_len} exceeds 60")
    expected_len = _MAIL_ROW_HEADER_STRUCT.size + subj_len
    if len(data) != expected_len:
        raise ValueError(
            f"mail_row length mismatch: expected {expected_len}, got {len(data)}"
        )
    raw_subj = data[_MAIL_ROW_HEADER_STRUCT.size : expected_len]
    subject = raw_subj.decode("utf-8", errors="ignore")
    return {
        "kind": RO_STRIP_KIND_MAIL_ROW,
        "mail_idx": mail_idx,
        "row_idx": row_idx,
        "has_item": has_item,
        "money": money,
        "cod": cod,
        "btn_xy": (btn_x, btn_y),
        "subject_len": subj_len,
        "subject": subject,
    }


def _decode_open_mail_attach(data: bytes) -> dict[str, Any]:
    if len(data) < _OPEN_MAIL_ATTACH_HEADER_STRUCT.size:
        raise ValueError(f"open_mail_attach payload too short: {len(data)}")
    open_mail_id, cod, attach_mask, count = (
        _OPEN_MAIL_ATTACH_HEADER_STRUCT.unpack_from(data, 0)
    )
    if attach_mask > 0x0FFF:
        raise ValueError(f"open_mail_attach: attach_mask 0x{attach_mask:x} out of range")
    if count > 12:
        raise ValueError(f"open_mail_attach: count {count} exceeds 12")
    expected_len = (
        _OPEN_MAIL_ATTACH_HEADER_STRUCT.size
        + count * _OPEN_MAIL_ATTACH_ENTRY_STRUCT.size
    )
    if len(data) != expected_len:
        raise ValueError(
            f"open_mail_attach length mismatch: expected {expected_len}, got {len(data)}"
        )
    attachments = []
    seen_slots: set[int] = set()
    off = _OPEN_MAIL_ATTACH_HEADER_STRUCT.size
    for _ in range(count):
        attach_slot, rx, ry = _OPEN_MAIL_ATTACH_ENTRY_STRUCT.unpack_from(data, off)
        if not (1 <= attach_slot <= 12):
            raise ValueError(
                f"open_mail_attach: attach_slot {attach_slot} out of range 1..12"
            )
        if attach_slot in seen_slots:
            raise ValueError(f"open_mail_attach: duplicate attach_slot {attach_slot}")
        seen_slots.add(attach_slot)
        attachments.append({"attach_slot": attach_slot, "raw_xy": (rx, ry)})
        off += _OPEN_MAIL_ATTACH_ENTRY_STRUCT.size
    return {
        "kind": RO_STRIP_KIND_OPEN_MAIL_ATTACH,
        "open_mail_id": open_mail_id,
        "cod": cod,
        "attach_mask": attach_mask,
        "count": count,
        "attachments": attachments,
    }


def _decode_equip_status(data: bytes) -> dict[str, Any]:
    if len(data) != 24:
        raise ValueError(f"equip_status payload must be 24 bytes, got {len(data)}")
    (
        char_shown,
        paperdoll_shown,
        merchant_shown,
        mail_shown,
        popup_shown,
        popup_x,
        popup_y,
        cursor_type,
        cursor_item_id,
        open_bags_mask,
        b0,
        b1,
        b2,
        b3,
        b4,
        char_close_x,
        char_close_y,
    ) = _EQUIP_STATUS_STRUCT.unpack_from(data, 0)
    is_char = _require_bool_u8(char_shown, "char_shown")
    is_paperdoll = _require_bool_u8(paperdoll_shown, "paperdoll_shown")
    is_merchant = _require_bool_u8(merchant_shown, "merchant_shown")
    is_mail = _require_bool_u8(mail_shown, "mail_shown")
    is_popup = _require_bool_u8(popup_shown, "popup_shown")
    if cursor_type not in CURSOR_TYPE_NAMES:
        raise ValueError(f"equip_status: invalid cursor_type {cursor_type}")
    if open_bags_mask > 0x1F:
        raise ValueError(
            f"equip_status: open_bags_mask 0x{open_bags_mask:x} exceeds 0x1f"
        )
    return {
        "kind": RO_STRIP_KIND_EQUIP_STATUS,
        "char_shown": is_char,
        "paperdoll_shown": is_paperdoll,
        "merchant_shown": is_merchant,
        "mail_shown": is_mail,
        "popup_shown": is_popup,
        "popup_xy": (popup_x, popup_y),
        "cursor_type": cursor_type,
        "cursor_type_name": CURSOR_TYPE_NAMES[cursor_type],
        "cursor_item_id": cursor_item_id,
        "open_bags_mask": open_bags_mask,
        "bag_slots": [b0, b1, b2, b3, b4],
        "char_close_xy": (char_close_x, char_close_y),
    }


def _decode_paperdoll_page(data: bytes) -> dict[str, Any]:
    if len(data) < 3:
        raise ValueError(f"paperdoll_page payload too short: {len(data)}")
    page_idx, total_pages, count = data[0], data[1], data[2]
    if total_pages != 3:
        raise ValueError(f"paperdoll_page: total_pages must be 3, got {total_pages}")
    _validate_page_header(page_idx, total_pages, count, 8, "paperdoll_page")
    expected_len = 3 + count * _PAPERDOLL_ENTRY_STRUCT.size
    if len(data) != expected_len:
        raise ValueError(
            f"paperdoll_page length mismatch: expected {expected_len}, got {len(data)}"
        )
    slots = []
    seen_slots: set[int] = set()
    off = 3
    for _ in range(count):
        slot_id, worn_item_id, rx, ry = _PAPERDOLL_ENTRY_STRUCT.unpack_from(data, off)
        if not (1 <= slot_id <= 19):
            raise ValueError(f"paperdoll_page: slot_id {slot_id} out of range 1..19")
        if slot_id in seen_slots:
            raise ValueError(f"paperdoll_page: duplicate slot_id {slot_id}")
        seen_slots.add(slot_id)
        slots.append(
            {
                "slot_id": slot_id,
                "worn_item_id": worn_item_id,
                "raw_xy": (rx, ry),
                "widget_name": PAPERDOLL_SLOT_WIDGETS[slot_id],
            }
        )
        off += _PAPERDOLL_ENTRY_STRUCT.size
    return {
        "kind": RO_STRIP_KIND_PAPERDOLL_PAGE,
        "page_idx": page_idx,
        "total_pages": total_pages,
        "count": count,
        "slots": slots,
    }


def _decode_equip_bag_page(data: bytes) -> dict[str, Any]:
    if len(data) < 3:
        raise ValueError(f"equip_bag_page payload too short: {len(data)}")
    page_idx, total_pages, count = data[0], data[1], data[2]
    _validate_page_header(page_idx, total_pages, count, 5, "equip_bag_page")
    expected_len = 3 + count * _EQUIP_BAG_ENTRY_STRUCT.size
    if len(data) != expected_len:
        raise ValueError(
            f"equip_bag_page length mismatch: expected {expected_len}, got {len(data)}"
        )
    items = []
    off = 3
    for _ in range(count):
        bag, slot, frame_idx, item_idx, rx, ry, item_id, locked = (
            _EQUIP_BAG_ENTRY_STRUCT.unpack_from(data, off)
        )
        if bag > 4:
            raise ValueError(f"equip_bag_page: bag {bag} out of range 0..4")
        if frame_idx > 5:
            raise ValueError(f"equip_bag_page: frame_idx {frame_idx} out of range 0..5")
        is_locked = _require_bool_u8(locked, "locked")
        items.append(
            {
                "bag": bag,
                "slot": slot,
                "frame_idx": frame_idx,
                "item_idx": item_idx,
                "raw_xy": (rx, ry),
                "item_id": item_id,
                "locked": is_locked,
            }
        )
        off += _EQUIP_BAG_ENTRY_STRUCT.size
    return {
        "kind": RO_STRIP_KIND_EQUIP_BAG_PAGE,
        "page_idx": page_idx,
        "total_pages": total_pages,
        "count": count,
        "items": items,
    }


_DECODERS = {
    RO_STRIP_KIND_TRAINER_STATUS: _decode_trainer_status,
    RO_STRIP_KIND_TRAINER_PAGE: _decode_trainer_page,
    RO_STRIP_KIND_SPELLBOOK_PAGE: _decode_spellbook_page,
    RO_STRIP_KIND_MAIL_STATUS: _decode_mail_status,
    RO_STRIP_KIND_MAIL_ROW: _decode_mail_row,
    RO_STRIP_KIND_OPEN_MAIL_ATTACH: _decode_open_mail_attach,
    RO_STRIP_KIND_EQUIP_STATUS: _decode_equip_status,
    RO_STRIP_KIND_PAPERDOLL_PAGE: _decode_paperdoll_page,
    RO_STRIP_KIND_EQUIP_BAG_PAGE: _decode_equip_bag_page,
}


def decode_town_packet_v2(
    kind: int, payload: bytes | bytearray | memoryview
) -> dict[str, Any]:
    """Decode a WowProbeTown.lua v2 packet (kinds 6..14) with strict bounds checks."""
    decoder = _DECODERS.get(kind)
    if decoder is None:
        raise ValueError(f"unsupported town v2 packet kind: {kind}")
    return decoder(_as_bytes(payload))


__all__ = [
    "RO_STRIP_MAGIC",
    "RO_STRIP_MAX_PAYLOAD_BYTES",
    "RO_STRIP_KIND_TRAINER_STATUS",
    "RO_STRIP_KIND_TRAINER_PAGE",
    "RO_STRIP_KIND_SPELLBOOK_PAGE",
    "RO_STRIP_KIND_MAIL_STATUS",
    "RO_STRIP_KIND_MAIL_ROW",
    "RO_STRIP_KIND_OPEN_MAIL_ATTACH",
    "RO_STRIP_KIND_EQUIP_STATUS",
    "RO_STRIP_KIND_PAPERDOLL_PAGE",
    "RO_STRIP_KIND_EQUIP_BAG_PAGE",
    "RO_STRIP_V2_KINDS",
    "TRAINER_STATUS_AVAILABLE",
    "TRAINER_STATUS_UNAVAILABLE",
    "TRAINER_STATUS_USED",
    "TRAINER_STATUS_OTHER",
    "TRAINER_STATUS_NAMES",
    "CURSOR_TYPE_NONE",
    "CURSOR_TYPE_ITEM",
    "CURSOR_TYPE_OTHER",
    "CURSOR_TYPE_NAMES",
    "PAPERDOLL_SLOT_WIDGETS",
    "ro_hash32_lower",
    "ro_hash16_lower",
    "decode_town_packet_v2",
]
