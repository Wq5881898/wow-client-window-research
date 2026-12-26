"""Standalone zero-chat Mailbox Looting & Batch Equip execution flows.

Pure, mockable execution helpers backed by `BuiltinMailboxProbe` and
`BuiltinEquipProbe` (`wowclient.town_probes_client`) with zero chat `/run`
commands and zero dependency on `town.py` or live Win32 runtime I/O.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable, Iterable

from .town_probes_client import (
    BuiltinEquipProbe,
    BuiltinMailboxProbe,
    make_screen_click_adapter,
    uiparent_to_screen_xy,
)
from .town_probes_codec import CURSOR_TYPE_ITEM, PAPERDOLL_SLOT_WIDGETS


def _should_convert_uiparent(
    convert_uiparent_to_screen: bool | None,
    ui_width: float | None,
    ui_height: float | None,
    ui_size_fn: Callable[[], tuple[float, float] | dict[str, Any] | None] | None = None,
) -> bool:
    if convert_uiparent_to_screen is False:
        return False
    if convert_uiparent_to_screen is True:
        return True
    return ui_width is not None or ui_height is not None or ui_size_fn is not None


def _click_succeeded(result: Any) -> bool:
    """Interpret flexible mock/adapter click return values as success bool."""
    if result is None:
        return True
    if isinstance(result, dict):
        return bool(result.get("ok", True))
    if hasattr(result, "ok"):
        return bool(result.ok)
    return bool(result)


def _xy(value: Any) -> tuple[int, int]:
    """Normalize a 2-tuple/list coordinate into `(int, int)`, defaulting to `(0, 0)`."""
    if not value or len(value) < 2:
        return (0, 0)
    return (int(value[0]), int(value[1]))


def _is_valid_xy(xy: tuple[int, int]) -> bool:
    return xy[0] > 0 or xy[1] > 0


def _sleep(sleep_fn: Callable[[float], Any] | None, seconds: float) -> None:
    if sleep_fn is not None and seconds > 0.0:
        sleep_fn(seconds)


def _read_bag_items(read_state_fn: Callable[[], dict[str, Any]], fallback: int = 0) -> tuple[dict[str, Any], int]:
    state = read_state_fn() or {}
    bags = int(state.get("bag_items", fallback) or 0)
    return state, bags


def _close_open_mail_if_shown(
    status: dict[str, Any] | None,
    *,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    sleep_fn: Callable[[float], Any] | None,
    settle_s: float,
) -> bool:
    if not status or not status.get("open_mail_shown"):
        return False
    open_close_xy = _xy(status.get("open_close_xy"))
    if not _is_valid_xy(open_close_xy):
        return False
    clicked = _click_succeeded(click_raw_fn(open_close_xy, "OpenMailCloseButton"))
    if clicked:
        _sleep(sleep_fn, settle_s)
    return clicked


def loot_mailbox_attachments_builtin(
    mailbox_probe: BuiltinMailboxProbe,
    *,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    read_state_fn: Callable[[], dict[str, Any]],
    subject_filter: str | Iterable[str] | None = None,
    close_mail_after: bool = True,
    escape_fn: Callable[[], Any] | None = None,
    max_passes: int = 5,
    sleep_fn: Callable[[float], Any] | None = None,
    expected_item_count: int | None = None,
    attach_settle_s: float = 0.30,
    page_settle_s: float = 0.35,
    open_mail_poll_attempts: int = 6,
    open_mail_poll_interval_s: float = 0.15,
    convert_uiparent_to_screen: bool | None = None,
    ui_width: float | None = None,
    ui_height: float | None = None,
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> dict[str, Any]:
    """Zero-chat mailbox attachment looting backed by `BuiltinMailboxProbe`.

    Args:
        mailbox_probe: `BuiltinMailboxProbe` (or compatible mock) exposing
            `read_status()`, `read_visible_rows(status)`, and
            `read_open_mail_attachments()`.
        click_raw_fn: `click_raw_fn(raw_xy, widget_name)` for left-clicking
            mail UI widgets using raw pixel coordinates (or Win32 screen pixels
            when `convert_uiparent_to_screen=True` or `ui_width`/`ui_height` are given).
        read_state_fn: `read_state_fn() -> dict` returning player telemetry
            (notably `bag_items`, and optionally `dead`/`combat`/`game_menu`,
            `ui_width`, `ui_height`).
        subject_filter: Optional substring or iterable of substrings to match
            against `row['subject']`.
        close_mail_after: When True, closes `MailFrame` via `InboxCloseButton`
            (falling back to `escape_fn()`) after looting completes.
        escape_fn: Optional fallback callback to send Escape if closing via
            `InboxCloseButton` is unavailable or fails.
        max_passes: Maximum inbox page passes (clamped to `>= 1`).
        sleep_fn: Optional callable(seconds) invoked between clicks/polls;
            no-op when None.
        expected_item_count: Optional early-stop target for looted items.
        convert_uiparent_to_screen: When True (or when `ui_width`/`ui_height`
            are supplied and this is None), wraps `click_raw_fn` with
            `make_screen_click_adapter` to convert `WowProbeTown.lua`
            bottom-left UIParent coords into top-left Win32 screen pixels.
            Defaults to None (pass-through when no UI dimensions are provided).
        ui_width: Optional UIParent width (e.g. `1500`); falls back to
            `state['ui_width']` when `convert_uiparent_to_screen=True`.
        ui_height: Optional UIParent height (e.g. `843`); falls back to
            `state['ui_height']` when `convert_uiparent_to_screen=True`.
        screen_width: Target Win32 screen width in pixels (default `1920`).
        screen_height: Target Win32 screen height in pixels (default `1080`).

    Returns:
        `dict(ok, reason, bags_before, bags_after, items_looted, passes, mode='builtin_addon')`.
    """
    state, bags_before = _read_bag_items(read_state_fn, fallback=0)
    bags_after = bags_before

    if _should_convert_uiparent(convert_uiparent_to_screen, ui_width, ui_height):
        use_live_state = ui_width is None or ui_height is None
        if use_live_state and convert_uiparent_to_screen is None:
            # Explicit partial dimension without convert_uiparent_to_screen=True -> validate strictly.
            click_raw_fn = make_screen_click_adapter(
                click_raw_fn,
                ui_width=ui_width,
                ui_height=ui_height,
                screen_width=screen_width,
                screen_height=screen_height,
            )
        else:
            click_raw_fn = make_screen_click_adapter(
                click_raw_fn,
                ui_width=ui_width,
                ui_height=ui_height,
                ui_size_fn=(lambda: state) if use_live_state else None,
                screen_width=screen_width,
                screen_height=screen_height,
            )

    if state.get("dead") or state.get("combat") or state.get("game_menu"):
        return {
            "ok": False,
            "reason": "unsafe_state",
            "bags_before": bags_before,
            "bags_after": bags_after,
            "items_looted": 0,
            "passes": [],
            "mode": "builtin_addon",
        }

    status = mailbox_probe.read_status()
    if status is None or not status.get("mail_open"):
        return {
            "ok": False,
            "reason": "mail_not_open",
            "bags_before": bags_before,
            "bags_after": bags_after,
            "items_looted": 0,
            "passes": [],
            "mode": "builtin_addon",
        }

    last_status: dict[str, Any] = status
    passes: list[dict[str, Any]] = []
    attachments_looted = 0
    total_passes = max(1, int(max_passes))
    poll_limit = max(1, int(open_mail_poll_attempts))
    expected_target = int(expected_item_count) if expected_item_count is not None else None
    reached_target = False

    def _current_looted() -> int:
        return max(max(0, bags_after - bags_before), attachments_looted)

    for pass_idx in range(1, total_passes + 1):
        if pass_idx > 1:
            refreshed = mailbox_probe.read_status()
            if refreshed is None or not refreshed.get("mail_open"):
                break
            status = refreshed
            last_status = refreshed

        rows = mailbox_probe.read_visible_rows(status) or []
        matching = BuiltinMailboxProbe.find_matching_rows(
            rows, subject_filter=subject_filter
        )
        pass_looted = 0
        pass_rows_opened = 0
        mail_closed_mid_pass = False

        for row in matching:
            if expected_target is not None and _current_looted() >= expected_target:
                reached_target = True
                break

            row_idx = int(row["row_idx"])
            mail_idx = int(row["mail_idx"])
            btn_xy = _xy(row.get("btn_xy"))
            if not _is_valid_xy(btn_xy):
                continue

            if not _click_succeeded(click_raw_fn(btn_xy, f"MailItem{row_idx}Button")):
                continue

            opened_status: dict[str, Any] | None = None
            latest_poll: dict[str, Any] | None = None
            for attempt in range(poll_limit):
                st = mailbox_probe.read_status()
                if st is not None:
                    latest_poll = st
                    last_status = st
                    if not st.get("mail_open"):
                        mail_closed_mid_pass = True
                        break
                    if st.get("open_mail_shown") and int(st.get("open_mail_id", 0)) == mail_idx:
                        opened_status = st
                        break
                if attempt + 1 < poll_limit:
                    _sleep(sleep_fn, open_mail_poll_interval_s)

            if mail_closed_mid_pass:
                break

            if opened_status is None:
                # Never loot an unconfirmed mail; close if a different mail opened.
                _close_open_mail_if_shown(
                    latest_poll,
                    click_raw_fn=click_raw_fn,
                    sleep_fn=sleep_fn,
                    settle_s=open_mail_poll_interval_s,
                )
                continue

            pass_rows_opened += 1
            attach_pkt = mailbox_probe.read_open_mail_attachments()
            if attach_pkt is not None:
                attach_cod = int(attach_pkt.get("cod", 0) or 0)
                attach_mail_id = int(attach_pkt.get("open_mail_id", mail_idx) or 0)
                # Double-check COD guard and open_mail_id parity before clicking.
                if attach_cod == 0 and (attach_mail_id == 0 or attach_mail_id == mail_idx):
                    for att in attach_pkt.get("attachments", []):
                        attach_slot = int(att["attach_slot"])
                        att_xy = _xy(att.get("raw_xy"))
                        if not _is_valid_xy(att_xy):
                            continue
                        if _click_succeeded(
                            click_raw_fn(att_xy, f"OpenMailAttachmentButton{attach_slot}")
                        ):
                            attachments_looted += 1
                            pass_looted += 1
                            _sleep(sleep_fn, attach_settle_s)
                            state, bags_after = _read_bag_items(read_state_fn, fallback=bags_after)
                            if expected_target is not None and _current_looted() >= expected_target:
                                reached_target = True
                                break

            # Looting the last attachment on a bodyless mail auto-closes OpenMailFrame;
            # only click OpenMailCloseButton if OpenMailFrame is still shown.
            post_status = mailbox_probe.read_status()
            if post_status is not None:
                last_status = post_status
                if not post_status.get("mail_open"):
                    mail_closed_mid_pass = True
                    break
                if post_status.get("open_mail_shown"):
                    _close_open_mail_if_shown(
                        post_status,
                        click_raw_fn=click_raw_fn,
                        sleep_fn=sleep_fn,
                        settle_s=open_mail_poll_interval_s,
                    )

            if reached_target:
                break

        next_xy = _xy(last_status.get("next_xy"))
        can_advance = (
            not mail_closed_mid_pass
            and not reached_target
            and pass_idx < total_passes
            and _is_valid_xy(next_xy)
        )
        advanced_page = False
        if can_advance:
            advanced_page = _click_succeeded(click_raw_fn(next_xy, "InboxNextPageButton"))
            if advanced_page:
                _sleep(sleep_fn, page_settle_s)

        passes.append(
            {
                "pass_idx": pass_idx,
                "page_num": int(status.get("page_num", pass_idx) or pass_idx),
                "visible_rows": len(rows),
                "matched_rows": len(matching),
                "rows_opened": pass_rows_opened,
                "looted": pass_looted,
                "bags_now": bags_after,
                "advanced_page": advanced_page,
            }
        )

        if not advanced_page:
            break

    if close_mail_after and last_status.get("mail_open"):
        close_xy = _xy(last_status.get("close_xy"))
        closed = False
        if _is_valid_xy(close_xy):
            closed = _click_succeeded(click_raw_fn(close_xy, "InboxCloseButton"))
        if not closed and escape_fn is not None:
            escape_fn()
        _sleep(sleep_fn, open_mail_poll_interval_s)
        state, bags_after = _read_bag_items(read_state_fn, fallback=bags_after)

    items_looted = _current_looted()
    if expected_target is not None:
        ok = items_looted >= expected_target
        reason = (
            "looted_expected_items"
            if ok
            else ("looted_partial" if items_looted > 0 else "no_mail_items_looted")
        )
    else:
        ok = items_looted > 0
        reason = "looted_mail_items" if ok else "no_mail_items_looted"

    return {
        "ok": ok,
        "reason": reason,
        "bags_before": bags_before,
        "bags_after": bags_after,
        "items_looted": items_looted,
        "passes": passes,
        "mode": "builtin_addon",
    }


def _normalize_equip_items(
    items: Iterable[tuple[int, int | None] | int],
) -> list[tuple[int, int | None]]:
    plan: list[tuple[int, int | None]] = []
    for entry in items:
        if isinstance(entry, int):
            item_id, target_slot = int(entry), None
        else:
            item_id = int(entry[0])
            raw_slot = entry[1]
            target_slot = None if raw_slot is None else int(raw_slot)
        if item_id <= 0:
            raise ValueError(f"item_id must be positive, got {item_id}")
        if target_slot is not None and not (1 <= target_slot <= 19):
            raise ValueError(f"target_slot must be 1..19 or None, got {target_slot}")
        plan.append((item_id, target_slot))
    return plan


def _extract_worn_map(paperdoll: dict[int, dict[str, Any]] | None) -> dict[int, int]:
    worn: dict[int, int] = {}
    if not paperdoll:
        return worn
    for slot_id, info in paperdoll.items():
        sid = int(slot_id)
        worn_id = int(info.get("worn_item_id", info.get("item_id", 0)) or 0)
        worn[sid] = worn_id
    return worn


def _is_unsafe_ui(status: dict[str, Any] | None) -> bool:
    return bool(
        status is not None
        and (status.get("merchant_shown") or status.get("mail_shown"))
    )


def _handle_popup_and_cursor(
    equip_probe: BuiltinEquipProbe,
    *,
    bag_raw_xy: tuple[int, int],
    bag_widget_label: str,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    confirm_popup_fn: Callable[[tuple[int, int]], Any] | None,
    sleep_fn: Callable[[float], Any] | None,
    settle_s: float,
) -> dict[str, Any] | None:
    """Confirm optional BoE popup and return stuck cursor item back to bag slot."""
    post = equip_probe.read_status()
    if post is None:
        return None
    if post.get("popup_shown"):
        popup_xy = _xy(post.get("popup_xy"))
        if _is_valid_xy(popup_xy):
            if confirm_popup_fn is not None:
                confirm_popup_fn(popup_xy)
            else:
                click_raw_fn(popup_xy, "StaticPopup1Button1")
            _sleep(sleep_fn, settle_s)
            refreshed = equip_probe.read_status()
            if refreshed is not None:
                post = refreshed
    if int(post.get("cursor_type", 0) or 0) == CURSOR_TYPE_ITEM and _is_valid_xy(bag_raw_xy):
        click_raw_fn(bag_raw_xy, bag_widget_label)
        _sleep(sleep_fn, settle_s)
        refreshed = equip_probe.read_status()
        if refreshed is not None:
            post = refreshed
    return post


def batch_equip_items_builtin(
    equip_probe: BuiltinEquipProbe,
    items: Iterable[tuple[int, int | None] | int],
    *,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    right_click_raw_fn: Callable[[tuple[int, int], int], Any],
    toggle_char_fn: Callable[[], Any],
    toggle_bag_fn: Callable[[int], Any],
    confirm_popup_fn: Callable[[tuple[int, int]], Any] | None = None,
    close_ui_first: bool = True,
    escape_fn: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    settle_s: float = 0.25,
    lock_retry_attempts: int = 3,
    convert_uiparent_to_screen: bool | None = None,
    ui_width: float | None = None,
    ui_height: float | None = None,
    screen_width: int = 1920,
    screen_height: int = 1080,
    ui_size_fn: Callable[[], tuple[float, float] | dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Zero-chat batch gear equip flow backed by `BuiltinEquipProbe`.

    Safety invariants:
    - Verifies `not merchant_shown and not mail_shown` before ever right-clicking
      a bag slot (prevents accidental vendor sell / mail attach). Calls
      `escape_fn()` at most once when `close_ui_first=True`, aborting with
      `reason='unsafe_ui_open'` if either frame remains open.
    - Wakes `CharacterFrame` via `toggle_char_fn()` if not open so kinds 12/13/14
      stream from `WowProbeTown.lua`, and closes it again at cleanup if opened here.
    - Opens at most one bag at a time via `toggle_bag_fn(bag_idx)` and always
      closes any bag it opened before moving to the next bag or returning.
    - Re-reads `read_paperdoll()` at the end to verify every equipped item.
    - When `convert_uiparent_to_screen=True` or `ui_width`/`ui_height`/`ui_size_fn`
      are provided, wraps `click_raw_fn`, `right_click_raw_fn`, and optional
      `confirm_popup_fn` via `make_screen_click_adapter` so `WowProbeTown.lua`
      bottom-left UIParent coords are converted into Win32 top-left screen pixels.

    Returns:
        `dict(ok, reason, equipped, skipped, missing, unverified, mode='builtin_addon')`.
    """
    plan = _normalize_equip_items(items)
    if not plan:
        return {
            "ok": True,
            "reason": "no_items_requested",
            "equipped": [],
            "skipped": [],
            "missing": [],
            "unverified": [],
            "mode": "builtin_addon",
        }

    if _should_convert_uiparent(
        convert_uiparent_to_screen, ui_width, ui_height, ui_size_fn=ui_size_fn
    ):
        click_raw_fn = make_screen_click_adapter(
            click_raw_fn,
            ui_width=ui_width,
            ui_height=ui_height,
            ui_size_fn=ui_size_fn,
            screen_width=screen_width,
            screen_height=screen_height,
        )
        right_click_raw_fn = make_screen_click_adapter(
            right_click_raw_fn,
            ui_width=ui_width,
            ui_height=ui_height,
            ui_size_fn=ui_size_fn,
            screen_width=screen_width,
            screen_height=screen_height,
        )
        if confirm_popup_fn is not None:
            confirm_popup_fn = make_screen_click_adapter(
                confirm_popup_fn,
                ui_width=ui_width,
                ui_height=ui_height,
                ui_size_fn=ui_size_fn,
                screen_width=screen_width,
                screen_height=screen_height,
            )

    opened_char = False
    escaped_once = False

    def _abort(
        reason: str,
        *,
        equipped: list[tuple[int, int | None]] | None = None,
        skipped: list[tuple[int, int | None]] | None = None,
        missing: list[tuple[int, int | None]] | None = None,
        unverified: list[tuple[int, int | None]] | None = None,
    ) -> dict[str, Any]:
        if opened_char:
            toggle_char_fn()
        return {
            "ok": False,
            "reason": reason,
            "equipped": list(equipped or []),
            "skipped": list(skipped or []),
            "missing": list(missing or []),
            "unverified": list(unverified or []),
            "mode": "builtin_addon",
        }

    def _ensure_safe_ui(cur_status: dict[str, Any] | None) -> tuple[bool, dict[str, Any] | None]:
        nonlocal escaped_once
        if not _is_unsafe_ui(cur_status):
            return True, cur_status
        if close_ui_first and escape_fn is not None and not escaped_once:
            escaped_once = True
            escape_fn()
            _sleep(sleep_fn, settle_s)
            cur_status = equip_probe.read_status()
            if not _is_unsafe_ui(cur_status):
                return True, cur_status
        return False, cur_status

    status = equip_probe.read_status()
    safe, status = _ensure_safe_ui(status)
    if not safe:
        return _abort("unsafe_ui_open")

    # Wake CharacterFrame if closed so kinds 12/13/14 are emitted.
    if status is None or not status.get("char_shown"):
        toggle_char_fn()
        opened_char = True
        _sleep(sleep_fn, settle_s)
        status = equip_probe.read_status()
        safe, status = _ensure_safe_ui(status)
        if not safe:
            return _abort("unsafe_ui_open")
        # If Escape closed CharacterFrame along with Merchant/Mail, reopen once.
        if status is None or not status.get("char_shown"):
            toggle_char_fn()
            opened_char = True
            _sleep(sleep_fn, settle_s)
            status = equip_probe.read_status()
            if _is_unsafe_ui(status):
                return _abort("unsafe_ui_open")
            if status is None or not status.get("char_shown"):
                return _abort("char_frame_not_open")

    # Idempotent skip check against current paperdoll (reserve explicit slots first
    # so duplicate item IDs like [(5001, None), (5001, 12)] never steal an explicit slot).
    paperdoll = equip_probe.read_paperdoll() or {}
    worn_by_slot = _extract_worn_map(paperdoll)
    matched_worn_slots: set[int] = set()
    is_skipped: list[bool] = [False] * len(plan)

    for idx, (item_id, target_slot) in enumerate(plan):
        if target_slot is not None:
            if worn_by_slot.get(target_slot, 0) == item_id and target_slot not in matched_worn_slots:
                matched_worn_slots.add(target_slot)
                is_skipped[idx] = True

    for idx, (item_id, target_slot) in enumerate(plan):
        if target_slot is None:
            found_slot = next(
                (
                    sid
                    for sid, wid in worn_by_slot.items()
                    if wid == item_id and sid not in matched_worn_slots
                ),
                None,
            )
            if found_slot is not None:
                matched_worn_slots.add(found_slot)
                is_skipped[idx] = True

    skipped: list[tuple[int, int | None]] = [
        req for req, flag in zip(plan, is_skipped) if flag
    ]
    pending: list[tuple[int, int | None]] = [
        req for req, flag in zip(plan, is_skipped) if not flag
    ]

    if not pending:
        if opened_char:
            toggle_char_fn()
        return {
            "ok": True,
            "reason": "all_already_equipped",
            "equipped": [],
            "skipped": skipped,
            "missing": [],
            "unverified": [],
            "mode": "builtin_addon",
        }

    # Discover which bag holds each pending item (WowProbeTown emits bag/slot even when closed).
    initial_bag_items = equip_probe.read_equippable_bag_items() or []
    reserved_bag_slots: set[tuple[int, int]] = set()
    bags_to_equip: dict[int, list[tuple[int, int | None]]] = defaultdict(list)
    missing: list[tuple[int, int | None]] = []

    for item_id, target_slot in pending:
        candidate = next(
            (
                entry
                for entry in initial_bag_items
                if int(entry["item_id"]) == item_id
                and (int(entry["bag"]), int(entry["slot"])) not in reserved_bag_slots
            ),
            None,
        )
        if candidate is None:
            missing.append((item_id, target_slot))
        else:
            bag_idx = int(candidate["bag"])
            slot_idx = int(candidate["slot"])
            reserved_bag_slots.add((bag_idx, slot_idx))
            bags_to_equip[bag_idx].append((item_id, target_slot))

    attempted: list[tuple[int, int | None]] = []
    failed_during_equip: list[tuple[int, int | None]] = []
    open_bags_mask = int(status.get("open_bags_mask", 0) or 0)
    retries = max(1, int(lock_retry_attempts))

    for bag_idx in sorted(bags_to_equip):
        bag_requests = bags_to_equip[bag_idx]
        already_open = bool(open_bags_mask & (1 << bag_idx))
        opened_this_bag = False
        try:
            if not already_open:
                toggle_bag_fn(bag_idx)
                opened_this_bag = True
                _sleep(sleep_fn, settle_s)

            bag_items = equip_probe.read_equippable_bag_items() or []
            used_slots_in_bag: set[int] = set()

            for item_id, target_slot in bag_requests:
                # Re-verify safety before any bag click if latest status changed.
                if _is_unsafe_ui(status):
                    return _abort(
                        "unsafe_ui_open",
                        skipped=skipped,
                        missing=missing,
                        unverified=failed_during_equip,
                    )

                matched_entry: dict[str, Any] | None = None
                for retry in range(retries):
                    candidates = [
                        entry
                        for entry in bag_items
                        if int(entry["bag"]) == bag_idx
                        and int(entry["item_id"]) == item_id
                        and int(entry["slot"]) not in used_slots_in_bag
                    ]
                    unlocked = [
                        entry
                        for entry in candidates
                        if not entry.get("locked") and _is_valid_xy(_xy(entry.get("raw_xy")))
                    ]
                    if unlocked:
                        matched_entry = unlocked[0]
                        break
                    if not candidates or retry + 1 >= retries:
                        break
                    _sleep(sleep_fn, settle_s)
                    bag_items = equip_probe.read_equippable_bag_items() or []

                if matched_entry is None:
                    failed_during_equip.append((item_id, target_slot))
                    continue

                used_slots_in_bag.add(int(matched_entry["slot"]))
                bag_raw_xy = _xy(matched_entry.get("raw_xy"))
                frame_idx = int(matched_entry.get("frame_idx", 0) or 0)
                item_idx = int(matched_entry.get("item_idx", 0) or 0)
                bag_widget_label = (
                    f"ContainerFrame{frame_idx}Item{item_idx}"
                    if frame_idx > 0 and item_idx > 0
                    else f"Bag{bag_idx}Slot{matched_entry['slot']}"
                )

                if target_slot is None:
                    if not _click_succeeded(right_click_raw_fn(bag_raw_xy, item_id)):
                        failed_during_equip.append((item_id, None))
                        continue
                    _sleep(sleep_fn, settle_s)
                    post = _handle_popup_and_cursor(
                        equip_probe,
                        bag_raw_xy=bag_raw_xy,
                        bag_widget_label=bag_widget_label,
                        click_raw_fn=click_raw_fn,
                        confirm_popup_fn=confirm_popup_fn,
                        sleep_fn=sleep_fn,
                        settle_s=settle_s,
                    )
                    if post is not None:
                        status = post
                    attempted.append((item_id, None))
                else:
                    slot_info = paperdoll.get(target_slot) or {}
                    slot_xy = _xy(slot_info.get("raw_xy"))
                    if not _is_valid_xy(slot_xy):
                        failed_during_equip.append((item_id, target_slot))
                        continue
                    if not _click_succeeded(click_raw_fn(bag_raw_xy, bag_widget_label)):
                        failed_during_equip.append((item_id, target_slot))
                        continue
                    _sleep(sleep_fn, settle_s)
                    pickup_status = equip_probe.read_status()
                    if pickup_status is not None:
                        status = pickup_status
                        if _is_unsafe_ui(status):
                            return _abort(
                                "unsafe_ui_open",
                                skipped=skipped,
                                missing=missing,
                                unverified=failed_during_equip,
                            )
                        cursor_type = int(pickup_status.get("cursor_type", 0) or 0)
                        cursor_iid = int(pickup_status.get("cursor_item_id", 0) or 0)
                        if cursor_type != CURSOR_TYPE_ITEM or (
                            cursor_iid != 0 and cursor_iid != item_id
                        ):
                            failed_during_equip.append((item_id, target_slot))
                            continue
                    slot_widget = str(
                        slot_info.get("widget_name")
                        or PAPERDOLL_SLOT_WIDGETS.get(target_slot, f"PaperDollSlot{target_slot}")
                    )
                    if not _click_succeeded(click_raw_fn(slot_xy, slot_widget)):
                        # Attempt to return cursor item to original bag slot on click failure.
                        click_raw_fn(bag_raw_xy, bag_widget_label)
                        failed_during_equip.append((item_id, target_slot))
                        continue
                    _sleep(sleep_fn, settle_s)
                    post = _handle_popup_and_cursor(
                        equip_probe,
                        bag_raw_xy=bag_raw_xy,
                        bag_widget_label=bag_widget_label,
                        click_raw_fn=click_raw_fn,
                        confirm_popup_fn=confirm_popup_fn,
                        sleep_fn=sleep_fn,
                        settle_s=settle_s,
                    )
                    if post is not None:
                        status = post
                    attempted.append((item_id, target_slot))
        finally:
            if opened_this_bag:
                toggle_bag_fn(bag_idx)
                _sleep(sleep_fn, settle_s)

    # Re-read paperdoll while CharacterFrame is still open to verify equipped items.
    final_paperdoll = equip_probe.read_paperdoll() or {}
    final_worn = _extract_worn_map(final_paperdoll)

    if opened_char:
        toggle_char_fn()

    verified_slots: set[int] = set()
    for item_id, target_slot in skipped:
        if target_slot is not None and final_worn.get(target_slot) == item_id:
            verified_slots.add(target_slot)
    for item_id, target_slot in skipped:
        if target_slot is None:
            sid = next(
                (s for s, wid in final_worn.items() if wid == item_id and s not in verified_slots),
                None,
            )
            if sid is not None:
                verified_slots.add(sid)

    is_verified: list[bool] = [False] * len(attempted)
    for idx, (item_id, target_slot) in enumerate(attempted):
        if target_slot is not None:
            if final_worn.get(target_slot) == item_id and target_slot not in verified_slots:
                verified_slots.add(target_slot)
                is_verified[idx] = True
    for idx, (item_id, target_slot) in enumerate(attempted):
        if target_slot is None:
            sid = next(
                (s for s, wid in final_worn.items() if wid == item_id and s not in verified_slots),
                None,
            )
            if sid is not None:
                verified_slots.add(sid)
                is_verified[idx] = True

    equipped: list[tuple[int, int | None]] = [
        req for req, ok_flag in zip(attempted, is_verified) if ok_flag
    ]
    unverified: list[tuple[int, int | None]] = list(failed_during_equip) + [
        req for req, ok_flag in zip(attempted, is_verified) if not ok_flag
    ]

    ok = len(missing) == 0 and len(unverified) == 0
    if ok:
        reason = "batch_equipped" if equipped else "all_already_equipped"
    elif missing and not unverified:
        reason = "missing_items"
    elif unverified and not missing:
        reason = "equip_unverified"
    else:
        reason = "batch_equip_incomplete"

    return {
        "ok": ok,
        "reason": reason,
        "equipped": equipped,
        "skipped": skipped,
        "missing": missing,
        "unverified": unverified,
        "mode": "builtin_addon",
    }


__all__ = [
    "uiparent_to_screen_xy",
    "make_screen_click_adapter",
    "loot_mailbox_attachments_builtin",
    "batch_equip_items_builtin",
]
