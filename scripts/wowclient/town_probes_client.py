"""Standalone zero-chat builtin-addon probe client for WowProbeTown.lua v2 (kinds 6..14).

Pure-Python client module backed by `wowclient.town_probes_codec` with a pluggable
`packet_reader(accepted_kinds, *, timeout_s=...) -> tuple[int, bytes] | None` and
`decode_fn=decode_town_packet_v2`. Completely independent of `town.py` / runtime I/O.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Iterable

from .town_probes_codec import (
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
    decode_town_packet_v2,
    ro_hash16_lower,
    ro_hash32_lower,
)

TRAINER_VISIBLE_ROWS = 11
TRAINER_SCROLL_UP_ROW = 12
TRAINER_SCROLL_DOWN_ROW = 13
_RANK_SUM_MOD = 65521

PacketReader = Callable[..., tuple[int, bytes] | None]
DecodeFn = Callable[[int, bytes], dict[str, Any]]
ClockFn = Callable[[], float]


def _lookup_row_coord(row_coords: Any, row: int) -> tuple[int, int]:
    """Lookup 1-based trainer skill row coordinate from codec dict or 0-based sequence."""
    if isinstance(row_coords, dict):
        coord = row_coords.get(row)
        if coord is not None:
            return (int(coord[0]), int(coord[1]))
        return (0, 0)
    if isinstance(row_coords, (list, tuple)) and 1 <= row <= len(row_coords):
        coord = row_coords[row - 1]
        return (int(coord[0]), int(coord[1]))
    return (0, 0)


class _BaseBuiltinProbe:
    """Shared packet reading and decoding loop for builtin-addon v2 probes."""

    def __init__(
        self,
        packet_reader: PacketReader,
        *,
        decode_fn: DecodeFn = decode_town_packet_v2,
        clock: ClockFn = time.monotonic,
    ) -> None:
        if not callable(packet_reader):
            raise TypeError("packet_reader must be callable")
        if not callable(decode_fn):
            raise TypeError("decode_fn must be callable")
        self._packet_reader = packet_reader
        self._decode_fn = decode_fn
        self._clock = clock

    def _read_one(
        self,
        accepted_kinds: tuple[int, ...],
        *,
        remaining_s: float,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Read and decode at most one packet.

        Returns `(got_raw, decoded)`:
        - `(False, None)` when `packet_reader` returned `None` (timeout/EOF).
        - `(True, None)` when the packet had an unexpected kind or failed decode.
        - `(True, decoded)` on a valid decoded packet.
        """
        raw = self._packet_reader(accepted_kinds, timeout_s=max(0.0, remaining_s))
        if raw is None:
            return False, None
        kind, payload = raw
        if kind not in accepted_kinds:
            return True, None
        try:
            decoded = self._decode_fn(kind, payload)
        except ValueError:
            return True, None
        return True, decoded

    def _read_single_kind(
        self,
        kind: int,
        *,
        timeout_s: float,
        max_packets: int = 16,
    ) -> dict[str, Any] | None:
        accepted = (kind,)
        deadline = self._clock() + max(0.0, float(timeout_s))
        limit = max(1, int(max_packets))
        for attempt in range(limit):
            remaining = deadline - self._clock()
            if attempt > 0 and remaining <= 0.0:
                return None
            got_raw, decoded = self._read_one(accepted, remaining_s=remaining)
            if not got_raw:
                return None
            if decoded is not None and decoded.get("kind") == kind:
                return decoded
        return None


class BuiltinTrainerProbe(_BaseBuiltinProbe):
    """Zero-chat trainer & spellbook probe backed by packet kinds 6, 7, and 8."""

    ACCEPTED_KINDS = (
        RO_STRIP_KIND_TRAINER_STATUS,
        RO_STRIP_KIND_TRAINER_PAGE,
        RO_STRIP_KIND_SPELLBOOK_PAGE,
    )

    def __init__(
        self,
        packet_reader: PacketReader,
        *,
        decode_fn: DecodeFn = decode_town_packet_v2,
        clock: ClockFn = time.monotonic,
    ) -> None:
        super().__init__(packet_reader, decode_fn=decode_fn, clock=clock)
        self._target_name: str = ""
        self._target_rank: str = ""
        self._target_name_h32: int = 0
        self._target_rank_h16: int = 0

        self._cached_trainer_num_services: int | None = None
        self._cached_trainer_services: list[dict[str, Any]] | None = None

        self._cached_spell_sig: tuple[int, int] | None = None
        self._cached_spells: list[dict[str, Any]] | None = None

    @property
    def target_name_h32(self) -> int:
        return self._target_name_h32

    @property
    def target_rank_h16(self) -> int:
        return self._target_rank_h16

    def set_target(self, name: str, rank: str | None = None) -> None:
        """Store local deterministic hashes for target spell name & optional rank."""
        rank_text = rank or ""
        self._target_name = name
        self._target_rank = rank_text
        self._target_name_h32 = ro_hash32_lower(name)
        self._target_rank_h16 = ro_hash16_lower(rank_text)

    def clear_cache(self) -> None:
        """Clear cached trainer service pages and spellbook pages."""
        self._cached_trainer_num_services = None
        self._cached_trainer_services = None
        self._cached_spell_sig = None
        self._cached_spells = None

    def _matches_target(self, name_h32: int, rank_h16: int) -> bool:
        if self._target_name_h32 == 0 and not self._target_name:
            return False
        if name_h32 != self._target_name_h32:
            return False
        if self._target_rank:
            return rank_h16 == self._target_rank_h16
        return True

    def _closed_snapshot(
        self, *, known: int = 0, rank_sum: int = 0
    ) -> dict[str, Any]:
        return {
            "open": False,
            "index": 0,
            "available": 0,
            "listed": 0,
            "row": 0,
            "point": (0, 0),
            "selected": 0,
            "cost": 0,
            "train_point": (0, 0),
            "known": known,
            "rank_sum": rank_sum,
            "num_services": 0,
            "scroll_offset": 0,
            "close_xy": (0, 0),
        }

    def _compute_spellbook_stats(
        self, spells: Iterable[dict[str, Any]]
    ) -> tuple[int, int]:
        known = 0
        rank_sum = 0
        for spell in spells:
            if self._matches_target(spell["name_h32"], spell["rank_h16"]):
                known += 1
                rank_sum = (rank_sum + int(spell["rank_h16"])) % _RANK_SUM_MOD
        return known, rank_sum

    @staticmethod
    def _flatten_pages(
        pages: dict[int, dict[str, Any]], items_key: str
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page_idx in sorted(pages):
            out.extend(pages[page_idx][items_key])
        return out

    def snapshot(
        self,
        *,
        timeout_s: float = 2.5,
        max_packets: int = 60,
        force_spellbook: bool = False,
        force_trainer_pages: bool = False,
    ) -> dict[str, Any]:
        """Collect trainer status, trainer pages (cached), and spellbook pages.

        Returns the exact `_TrainerControlProbe.snapshot()` contract:
        `open, index, available, listed, row, point, selected, cost, train_point,
        known, rank_sum` plus `num_services, scroll_offset, close_xy`.
        """
        deadline = self._clock() + max(0.0, float(timeout_s))
        packet_budget = max(1, int(max_packets))

        status: dict[str, Any] | None = None
        pending_trainer_pages: dict[int, dict[str, Any]] = {}
        pending_spellbook_pages: dict[int, dict[str, Any]] = {}

        collected_trainer_pages: dict[int, dict[str, Any]] = {}
        collected_spellbook_pages: dict[int, dict[str, Any]] = {}
        need_trainer_pages = False
        need_spellbook_pages = False
        trainer_pages_expected = 0
        spellbook_pages_expected = 0
        trainer_services: list[dict[str, Any]] = []
        spells: list[dict[str, Any]] = []

        def _init_from_status(st: dict[str, Any]) -> None:
            nonlocal need_trainer_pages, need_spellbook_pages
            nonlocal trainer_pages_expected, spellbook_pages_expected
            nonlocal trainer_services, spells

            trainer_pages_expected = int(st["trainer_pages"])
            num_services = int(st["num_services"])
            if trainer_pages_expected == 0:
                trainer_services = []
                self._cached_trainer_num_services = num_services
                self._cached_trainer_services = []
                need_trainer_pages = False
            elif (
                not force_trainer_pages
                and self._cached_trainer_services is not None
                and self._cached_trainer_num_services == num_services
            ):
                trainer_services = self._cached_trainer_services
                need_trainer_pages = False
            else:
                for p_idx, pkt in pending_trainer_pages.items():
                    if (
                        pkt["total_pages"] == trainer_pages_expected
                        and 1 <= p_idx <= trainer_pages_expected
                    ):
                        collected_trainer_pages[p_idx] = pkt
                need_trainer_pages = (
                    len(collected_trainer_pages) < trainer_pages_expected
                )
                if not need_trainer_pages:
                    trainer_services = self._flatten_pages(
                        collected_trainer_pages, "services"
                    )
                    self._cached_trainer_num_services = num_services
                    self._cached_trainer_services = trainer_services

            spellbook_pages_expected = int(st["spellbook_pages"])
            spell_sig = (int(st["spell_count"]), int(st["spell_digest"]))
            if spellbook_pages_expected == 0:
                spells = []
                self._cached_spell_sig = spell_sig
                self._cached_spells = []
                need_spellbook_pages = False
            elif (
                not force_spellbook
                and self._cached_spells is not None
                and self._cached_spell_sig == spell_sig
            ):
                spells = self._cached_spells
                need_spellbook_pages = False
            else:
                for p_idx, pkt in pending_spellbook_pages.items():
                    if (
                        pkt["total_pages"] == spellbook_pages_expected
                        and 1 <= p_idx <= spellbook_pages_expected
                    ):
                        collected_spellbook_pages[p_idx] = pkt
                need_spellbook_pages = (
                    len(collected_spellbook_pages) < spellbook_pages_expected
                )
                if not need_spellbook_pages:
                    spells = self._flatten_pages(
                        collected_spellbook_pages, "spells"
                    )
                    self._cached_spell_sig = spell_sig
                    self._cached_spells = spells

        for attempt in range(packet_budget):
            remaining = deadline - self._clock()
            if attempt > 0 and remaining <= 0.0:
                break

            if status is None:
                wanted_list = [RO_STRIP_KIND_TRAINER_STATUS]
                if force_trainer_pages or self._cached_trainer_services is None:
                    wanted_list.append(RO_STRIP_KIND_TRAINER_PAGE)
                if force_spellbook or self._cached_spells is None:
                    wanted_list.append(RO_STRIP_KIND_SPELLBOOK_PAGE)
                wanted = tuple(wanted_list)
            else:
                wanted_list = []
                if need_trainer_pages:
                    wanted_list.append(RO_STRIP_KIND_TRAINER_PAGE)
                if need_spellbook_pages:
                    wanted_list.append(RO_STRIP_KIND_SPELLBOOK_PAGE)
                if not wanted_list:
                    break
                wanted = tuple(wanted_list)

            got_raw, decoded = self._read_one(wanted, remaining_s=remaining)
            if not got_raw:
                break
            if decoded is None:
                continue

            kind = decoded.get("kind")
            if kind == RO_STRIP_KIND_TRAINER_STATUS and status is None:
                status = decoded
                if not status["open"]:
                    spell_sig = (
                        int(status["spell_count"]),
                        int(status["spell_digest"]),
                    )
                    if (
                        self._cached_spells is not None
                        and self._cached_spell_sig == spell_sig
                    ):
                        known, rank_sum = self._compute_spellbook_stats(
                            self._cached_spells
                        )
                        return self._closed_snapshot(
                            known=known, rank_sum=rank_sum
                        )
                    return self._closed_snapshot()
                _init_from_status(status)
                if not need_trainer_pages and not need_spellbook_pages:
                    break
            elif kind == RO_STRIP_KIND_TRAINER_PAGE:
                p_idx = int(decoded["page_idx"])
                t_pages = int(decoded["total_pages"])
                if status is None:
                    if t_pages > 0 and 1 <= p_idx <= t_pages:
                        pending_trainer_pages[p_idx] = decoded
                elif (
                    need_trainer_pages
                    and t_pages == trainer_pages_expected
                    and 1 <= p_idx <= trainer_pages_expected
                ):
                    collected_trainer_pages[p_idx] = decoded
                    if len(collected_trainer_pages) >= trainer_pages_expected:
                        trainer_services = self._flatten_pages(
                            collected_trainer_pages, "services"
                        )
                        self._cached_trainer_num_services = int(
                            status["num_services"]
                        )
                        self._cached_trainer_services = trainer_services
                        need_trainer_pages = False
                        if not need_spellbook_pages:
                            break
            elif kind == RO_STRIP_KIND_SPELLBOOK_PAGE:
                p_idx = int(decoded["page_idx"])
                t_pages = int(decoded["total_pages"])
                if status is None:
                    if t_pages > 0 and 1 <= p_idx <= t_pages:
                        pending_spellbook_pages[p_idx] = decoded
                elif (
                    need_spellbook_pages
                    and t_pages == spellbook_pages_expected
                    and 1 <= p_idx <= spellbook_pages_expected
                ):
                    collected_spellbook_pages[p_idx] = decoded
                    if (
                        len(collected_spellbook_pages)
                        >= spellbook_pages_expected
                    ):
                        spells = self._flatten_pages(
                            collected_spellbook_pages, "spells"
                        )
                        self._cached_spell_sig = (
                            int(status["spell_count"]),
                            int(status["spell_digest"]),
                        )
                        self._cached_spells = spells
                        need_spellbook_pages = False
                        if not need_trainer_pages:
                            break

        if status is None or not status["open"]:
            return self._closed_snapshot()

        if need_trainer_pages and collected_trainer_pages:
            trainer_services = self._flatten_pages(
                collected_trainer_pages, "services"
            )
        if need_spellbook_pages and collected_spellbook_pages:
            spells = self._flatten_pages(collected_spellbook_pages, "spells")

        index = 0
        available = 0
        listed = 0
        cost = 0
        for svc in trainer_services:
            if self._matches_target(svc["name_h32"], svc["rank_h16"]):
                listed += 1
                if svc["status"] == TRAINER_STATUS_AVAILABLE:
                    index = int(svc["service_idx"])
                    available += 1
                    cost = int(svc["cost"])

        scroll_offset = int(status["scroll_offset"])
        if index <= 0:
            row = 0
            point = (0, 0)
        else:
            rel_row = index - scroll_offset
            if rel_row < 1:
                row = TRAINER_SCROLL_UP_ROW
                point = tuple(status["up_xy"])
            elif rel_row > TRAINER_VISIBLE_ROWS:
                row = TRAINER_SCROLL_DOWN_ROW
                point = tuple(status["down_xy"])
            else:
                row = rel_row
                point = _lookup_row_coord(status["row_coords"], rel_row)

        known, rank_sum = self._compute_spellbook_stats(spells)

        return {
            "open": True,
            "index": index,
            "available": available,
            "listed": listed,
            "row": row,
            "point": point,
            "selected": int(status["selected_idx"]),
            "cost": cost,
            "train_point": tuple(status["train_xy"]),
            "known": known,
            "rank_sum": rank_sum,
            "num_services": int(status["num_services"]),
            "scroll_offset": scroll_offset,
            "close_xy": tuple(status["close_xy"]),
        }


class BuiltinMailboxProbe(_BaseBuiltinProbe):
    """Zero-chat mailbox probe backed by packet kinds 9, 10, and 11."""

    ACCEPTED_KINDS = (
        RO_STRIP_KIND_MAIL_STATUS,
        RO_STRIP_KIND_MAIL_ROW,
        RO_STRIP_KIND_OPEN_MAIL_ATTACH,
    )

    def read_status(self, *, timeout_s: float = 2.5) -> dict[str, Any] | None:
        """Read a single `KIND_MAIL_STATUS (9)` packet."""
        return self._read_single_kind(
            RO_STRIP_KIND_MAIL_STATUS, timeout_s=timeout_s
        )

    def read_visible_rows(
        self,
        status: dict[str, Any] | None = None,
        *,
        timeout_s: float = 3.5,
        max_packets: int = 40,
    ) -> list[dict[str, Any]]:
        """Collect `KIND_MAIL_ROW (10)` packets for `row_idx in 1..visible_rows`."""
        deadline = self._clock() + max(0.0, float(timeout_s))
        packet_budget = max(1, int(max_packets))

        if status is None:
            remaining = max(0.0, deadline - self._clock())
            status = self.read_status(timeout_s=remaining)
            if status is None:
                return []
            packet_budget = max(1, packet_budget - 1)

        if not status.get("mail_open", True):
            return []

        visible_rows = int(status.get("visible_rows", 0))
        if visible_rows <= 0:
            return []

        rows_by_idx: dict[int, dict[str, Any]] = {}
        accepted = (RO_STRIP_KIND_MAIL_ROW,)
        for attempt in range(packet_budget):
            remaining = deadline - self._clock()
            if attempt > 0 and remaining <= 0.0:
                break
            got_raw, decoded = self._read_one(accepted, remaining_s=remaining)
            if not got_raw:
                break
            if decoded is None or decoded.get("kind") != RO_STRIP_KIND_MAIL_ROW:
                continue
            row_idx = int(decoded["row_idx"])
            if 1 <= row_idx <= visible_rows:
                rows_by_idx[row_idx] = decoded
                if len(rows_by_idx) >= visible_rows:
                    break

        return [rows_by_idx[idx] for idx in sorted(rows_by_idx)]

    def read_open_mail_attachments(
        self, *, timeout_s: float = 2.5
    ) -> dict[str, Any] | None:
        """Read a single `KIND_OPEN_MAIL_ATTACH (11)` packet."""
        return self._read_single_kind(
            RO_STRIP_KIND_OPEN_MAIL_ATTACH, timeout_s=timeout_s
        )

    @staticmethod
    def find_matching_rows(
        rows: Iterable[dict[str, Any]],
        *,
        subject_filter: str | Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Filter rows to non-COD mails with attachments matching `subject_filter`."""
        terms: list[str] = []
        if subject_filter is not None:
            if isinstance(subject_filter, str):
                if subject_filter:
                    terms = [subject_filter]
            else:
                terms = [str(term) for term in subject_filter if term]

        matched: list[dict[str, Any]] = []
        for row in rows:
            if int(row.get("has_item", 0) or 0) <= 0:
                continue
            if int(row.get("cod", 0) or 0) != 0:
                continue
            if terms:
                subject = str(row.get("subject") or "")
                if not any(term in subject for term in terms):
                    continue
            matched.append(row)
        return matched


class BuiltinEquipProbe(_BaseBuiltinProbe):
    """Zero-chat character paperdoll & equippable bag probe (kinds 12, 13, 14)."""

    ACCEPTED_KINDS = (
        RO_STRIP_KIND_EQUIP_STATUS,
        RO_STRIP_KIND_PAPERDOLL_PAGE,
        RO_STRIP_KIND_EQUIP_BAG_PAGE,
    )

    def read_status(self, *, timeout_s: float = 2.5) -> dict[str, Any] | None:
        """Read a single `KIND_EQUIP_STATUS (12)` packet."""
        return self._read_single_kind(
            RO_STRIP_KIND_EQUIP_STATUS, timeout_s=timeout_s
        )

    def read_paperdoll(
        self, *, timeout_s: float = 12.0, max_packets: int = 120
    ) -> dict[int, dict[str, Any]]:
        """Collect `KIND_PAPERDOLL_PAGE (13)` pages 1..3 into `{slot_id: slot_dict}`."""
        deadline = self._clock() + max(0.0, float(timeout_s))
        packet_budget = max(1, int(max_packets))

        pages: dict[int, dict[str, Any]] = {}
        expected_total = 3
        accepted = (RO_STRIP_KIND_PAPERDOLL_PAGE,)

        for attempt in range(packet_budget):
            remaining = deadline - self._clock()
            if attempt > 0 and remaining <= 0.0:
                break
            got_raw, decoded = self._read_one(accepted, remaining_s=remaining)
            if not got_raw:
                break
            if (
                decoded is None
                or decoded.get("kind") != RO_STRIP_KIND_PAPERDOLL_PAGE
            ):
                continue
            total_pages = int(decoded["total_pages"])
            page_idx = int(decoded["page_idx"])
            if total_pages > 0 and 1 <= page_idx <= total_pages:
                expected_total = total_pages
                pages[page_idx] = decoded
                if len(pages) >= expected_total:
                    break

        slots: dict[int, dict[str, Any]] = {}
        for page_idx in sorted(pages):
            for slot_info in pages[page_idx]["slots"]:
                slot_id = int(slot_info["slot_id"])
                entry = dict(slot_info)
                worn_id = int(
                    entry.get("worn_item_id", entry.get("item_id", 0))
                )
                entry["worn_item_id"] = worn_id
                entry["item_id"] = worn_id
                slots[slot_id] = entry

        return dict(sorted(slots.items()))

    def read_equippable_bag_items(
        self, *, timeout_s: float = 14.0, max_packets: int = 140
    ) -> list[dict[str, Any]]:
        """Collect `KIND_EQUIP_BAG_PAGE (14)` pages `1..total_pages`.

        Tolerates both `(page_idx=0, total_pages=0, count=0)` and single empty
        page `(page_idx=1, total_pages=1, count=0)`.
        """
        deadline = self._clock() + max(0.0, float(timeout_s))
        packet_budget = max(1, int(max_packets))

        pages: dict[int, dict[str, Any]] = {}
        expected_total: int | None = None
        accepted = (RO_STRIP_KIND_EQUIP_BAG_PAGE,)

        for attempt in range(packet_budget):
            remaining = deadline - self._clock()
            if attempt > 0 and remaining <= 0.0:
                break
            got_raw, decoded = self._read_one(accepted, remaining_s=remaining)
            if not got_raw:
                break
            if (
                decoded is None
                or decoded.get("kind") != RO_STRIP_KIND_EQUIP_BAG_PAGE
            ):
                continue
            total_pages = int(decoded["total_pages"])
            page_idx = int(decoded["page_idx"])
            if total_pages == 0:
                return []
            if 1 <= page_idx <= total_pages:
                if expected_total is not None and total_pages != expected_total:
                    pages.clear()
                expected_total = total_pages
                pages[page_idx] = decoded
                if len(pages) >= expected_total:
                    break

        items: list[dict[str, Any]] = []
        for page_idx in sorted(pages):
            items.extend(pages[page_idx]["items"])
        return items


def uiparent_to_screen_xy(
    ui_xy: tuple[float, float] | list[float] | None,
    *,
    ui_width: float,
    ui_height: float,
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> tuple[int, int]:
    """Convert `WowProbeTown.lua` UIParent bottom-left coords to Win32 top-left screen pixels.

    `WowProbeTown.lua` emits widget centers (`btn_xy`, `prev_xy`, `next_xy`,
    `close_xy`, `open_close_xy`, `raw_xy`, `popup_xy`) via
    `widget:GetCenter() * widget:GetEffectiveScale()`, which spans
    `(0..ui_width, 0..ui_height)` with bottom-left origin (e.g. `1500x843`).
    Win32 `SetCursorPos` expects raw screen pixels with top-left origin
    `(0..screen_width-1, 0..screen_height-1)` (e.g. `1920x1080`).

    Invalid/hidden `(0, 0)` coordinates pass through unchanged as `(0, 0)`.
    """
    ui_w = float(ui_width)
    ui_h = float(ui_height)
    scr_w = int(screen_width)
    scr_h = int(screen_height)
    if ui_w <= 0.0 or ui_h <= 0.0:
        raise ValueError(f"ui_width and ui_height must be positive, got ({ui_w}, {ui_h})")
    if scr_w <= 0 or scr_h <= 0:
        raise ValueError(f"screen_width and screen_height must be positive, got ({scr_w}, {scr_h})")
    if not ui_xy or len(ui_xy) < 2:
        return (0, 0)
    ux = float(ui_xy[0])
    uy = float(ui_xy[1])
    if ux <= 0.0 and uy <= 0.0:
        return (0, 0)
    sx = int(round(ux * float(scr_w) / ui_w))
    sy = int(round((ui_h - uy) * float(scr_h) / ui_h))
    sx = max(0, min(scr_w - 1, sx))
    sy = max(0, min(scr_h - 1, sy))
    return (sx, sy)


def _extract_ui_dimensions(
    source: Any,
    fallback_width: float | None = None,
    fallback_height: float | None = None,
) -> tuple[float, float]:
    """Extract positive `(ui_width, ui_height)` from a dict or 2-tuple, with optional fallback."""
    ui_w: float | None = None
    ui_h: float | None = None
    if isinstance(source, dict):
        raw_w = source.get("ui_width")
        raw_h = source.get("ui_height")
        if raw_w is not None and raw_h is not None:
            ui_w, ui_h = float(raw_w), float(raw_h)
    elif isinstance(source, (tuple, list)) and len(source) >= 2:
        if source[0] is not None and source[1] is not None:
            ui_w, ui_h = float(source[0]), float(source[1])
    if (ui_w is None or ui_w <= 0.0) and fallback_width is not None:
        ui_w = float(fallback_width)
    if (ui_h is None or ui_h <= 0.0) and fallback_height is not None:
        ui_h = float(fallback_height)
    if ui_w is None or ui_h is None or ui_w <= 0.0 or ui_h <= 0.0:
        raise ValueError(
            f"positive (ui_width, ui_height) required for UIParent->screen conversion, got ({ui_w}, {ui_h})"
        )
    return (ui_w, ui_h)


def make_screen_click_adapter(
    click_screen_fn: Callable[..., Any],
    *,
    ui_width: float | None = None,
    ui_height: float | None = None,
    ui_size_fn: Callable[[], tuple[float, float] | dict[str, Any] | None] | None = None,
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> Callable[..., Any]:
    """Wrap a Win32 screen-pixel click callback so it accepts `WowProbeTown.lua` UIParent coords.

    Supports both static `(ui_width, ui_height)` (e.g. `1500, 843`) and a live
    `ui_size_fn()` returning either `(ui_width, ui_height)` or a telemetry dict
    containing `'ui_width'` and `'ui_height'`. Preserves all positional/keyword
    arguments after the leading `(x, y)` coordinate so the same adapter works for
    `click_raw_fn(xy, widget)`, `right_click_raw_fn(xy, item_id)`, and
    `confirm_popup_fn(xy)`.
    """
    if not callable(click_screen_fn):
        raise TypeError("click_screen_fn must be callable")
    scr_w = int(screen_width)
    scr_h = int(screen_height)
    if scr_w <= 0 or scr_h <= 0:
        raise ValueError(f"screen_width and screen_height must be positive, got ({scr_w}, {scr_h})")
    if ui_size_fn is not None and not callable(ui_size_fn):
        raise TypeError("ui_size_fn must be callable when provided")
    if ui_size_fn is None:
        _extract_ui_dimensions(None, ui_width, ui_height)

    def _adapted(ui_xy: tuple[float, float] | list[float], *args: Any, **kwargs: Any) -> Any:
        dims = ui_size_fn() if ui_size_fn is not None else None
        cur_w, cur_h = _extract_ui_dimensions(dims, ui_width, ui_height)
        screen_xy = uiparent_to_screen_xy(
            ui_xy,
            ui_width=cur_w,
            ui_height=cur_h,
            screen_width=scr_w,
            screen_height=scr_h,
        )
        return click_screen_fn(screen_xy, *args, **kwargs)

    return _adapted


__all__ = [
    "TRAINER_VISIBLE_ROWS",
    "TRAINER_SCROLL_UP_ROW",
    "TRAINER_SCROLL_DOWN_ROW",
    "uiparent_to_screen_xy",
    "make_screen_click_adapter",
    "BuiltinTrainerProbe",
    "BuiltinMailboxProbe",
    "BuiltinEquipProbe",
]
