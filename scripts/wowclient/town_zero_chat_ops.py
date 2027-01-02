"""Standalone zero-chat Mailbox Looting & Batch Equip execution flows.

Pure, mockable execution helpers backed by `BuiltinMailboxProbe` and
`BuiltinEquipProbe` (`wowclient.town_probes_client`) with zero chat `/run`
commands and zero dependency on `town.py` or live Win32 runtime I/O.
"""

from __future__ import annotations

from collections import Counter, defaultdict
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

    def _rewind_to_page_1(cur_status: dict[str, Any]) -> dict[str, Any]:
        """Rewind WoW MailFrame back to page 1 using `InboxPrevPageButton` (`prev_xy`)."""
        st_cur = cur_status
        for _ in range(10):
            pg = int(st_cur.get("page_num", 1) or 1)
            prev_xy = _xy(st_cur.get("prev_xy"))
            if pg <= 1 or not _is_valid_xy(prev_xy):
                break
            if not _click_succeeded(click_raw_fn(prev_xy, "InboxPrevPageButton")):
                break
            _sleep(sleep_fn, page_settle_s)
            refreshed = mailbox_probe.read_status()
            if refreshed is None or not refreshed.get("mail_open"):
                break
            st_cur = refreshed
        return st_cur

    status = _rewind_to_page_1(status)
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


def _read_equip_status(equip_probe: BuiltinEquipProbe, *, timeout_s: float = 4.5) -> dict[str, Any] | None:
    """Read `KIND_EQUIP_STATUS` allowing enough time for full bags+char probe cycles (~25 packets * 0.12s)."""
    try:
        return equip_probe.read_status(timeout_s=timeout_s)
    except TypeError:
        return equip_probe.read_status()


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
    """Confirm optional BoE popup (reusing verified `StaticPopup1Button1` clicker even if probe times out) and return stuck cursor item back to bag slot."""
    post = _read_equip_status(equip_probe, timeout_s=4.5)
    if post is None:
        if confirm_popup_fn is not None:
            confirm_popup_fn((0, 0))
            _sleep(sleep_fn, max(0.35, float(settle_s)))
            post = _read_equip_status(equip_probe, timeout_s=4.5)
        if post is None:
            return None
    # WoW 3.3.5a may take 0.35-0.8s after right-click before `StaticPopup1` ("Binds when equipped")
    # renders on screen. Poll briefly so BoE gear (`Dreamweave Circlet`, etc.) is never skipped!
    if not post.get("popup_shown") and int(post.get("cursor_type", 0) or 0) != CURSOR_TYPE_ITEM:
        for _poll_wait in (0.35, 0.45):
            _sleep(sleep_fn, _poll_wait)
            _poll_st = _read_equip_status(equip_probe, timeout_s=4.5)
            if _poll_st is not None:
                post = _poll_st
            if post.get("popup_shown"):
                break
    for _popup_try in range(2):
        if not post.get("popup_shown"):
            break
        popup_xy = _xy(post.get("popup_xy"))
        if confirm_popup_fn is not None:
            confirm_popup_fn(popup_xy if _is_valid_xy(popup_xy) else (0, 0))
        elif _is_valid_xy(popup_xy):
            click_raw_fn(popup_xy, "StaticPopup1Button1")
        else:
            break
        _sleep(sleep_fn, max(0.35, float(settle_s)))
        refreshed = _read_equip_status(equip_probe, timeout_s=4.5)
        if refreshed is not None:
            post = refreshed
        else:
            break
    if int(post.get("cursor_type", 0) or 0) == CURSOR_TYPE_ITEM and _is_valid_xy(bag_raw_xy):
        click_raw_fn(bag_raw_xy, bag_widget_label)
        _sleep(sleep_fn, settle_s)
        refreshed = _read_equip_status(equip_probe, timeout_s=4.5)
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
            cur_status = _read_equip_status(equip_probe, timeout_s=4.5)
            if not _is_unsafe_ui(cur_status):
                return True, cur_status
        return False, cur_status

    status = _read_equip_status(equip_probe, timeout_s=4.5)
    safe, status = _ensure_safe_ui(status)
    if not safe:
        return _abort("unsafe_ui_open")

    # Wake CharacterFrame if closed so kinds 12/13/14 are emitted.
    if status is None or not status.get("char_shown"):
        toggle_char_fn()
        opened_char = True
        _sleep(sleep_fn, settle_s)
        status = _read_equip_status(equip_probe, timeout_s=4.5)
        safe, status = _ensure_safe_ui(status)
        if not safe:
            return _abort("unsafe_ui_open")
        # If Escape closed CharacterFrame along with Merchant/Mail, reopen once.
        if status is None or not status.get("char_shown"):
            toggle_char_fn()
            opened_char = True
            _sleep(sleep_fn, settle_s)
            status = _read_equip_status(equip_probe, timeout_s=4.5)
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
    opened_all_bags_fallback_bag: int | None = None

    try:
        for bag_idx in sorted(bags_to_equip):
            bag_requests = bags_to_equip[bag_idx]
            already_open = bool(open_bags_mask & (1 << bag_idx))
            opened_this_bag = False
            try:
                if not already_open:
                    toggle_res = toggle_bag_fn(bag_idx)
                    if isinstance(toggle_res, dict) and toggle_res.get("opened_all_bags"):
                        opened_all_bags_fallback_bag = bag_idx
                        opened_this_bag = False
                        _sleep(sleep_fn, settle_s)
                        refreshed_st = _read_equip_status(equip_probe, timeout_s=4.5)
                        if refreshed_st is not None:
                            status = refreshed_st
                            open_bags_mask = int(refreshed_st.get("open_bags_mask", 0) or 0)
                        if not (open_bags_mask & (1 << bag_idx)):
                            res_mask = int(toggle_res.get("open_bags_mask", 0) or 0)
                            open_bags_mask = res_mask if res_mask > 0 else (open_bags_mask | 0b11111)
                    elif isinstance(toggle_res, dict) and toggle_res.get("ok") is False:
                        opened_this_bag = False
                        _sleep(sleep_fn, settle_s)
                    else:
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
                            open_bags_mask = int(post.get("open_bags_mask", open_bags_mask) or 0)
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
                        pickup_status = _read_equip_status(equip_probe, timeout_s=4.5)
                        if pickup_status is not None:
                            status = pickup_status
                            open_bags_mask = int(pickup_status.get("open_bags_mask", open_bags_mask) or 0)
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
                            open_bags_mask = int(post.get("open_bags_mask", open_bags_mask) or 0)
                        attempted.append((item_id, target_slot))
            finally:
                if opened_this_bag:
                    toggle_bag_fn(bag_idx)
                    _sleep(sleep_fn, settle_s)
    finally:
        if opened_all_bags_fallback_bag is not None:
            toggle_bag_fn(opened_all_bags_fallback_bag)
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


DUAL_SLOT_PARTNERS: dict[int, int] = {11: 12, 12: 11, 13: 14, 14: 13, 16: 17, 17: 16}


def build_milestone_mail_subject_filters(
    level: int | None = None,
    *,
    subject_filter: str | Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Build strict inbox subject filter substrings for a milestone gear tier (HR-035).

    When `subject_filter` is explicitly supplied, it overrides `--level` (a comma-
    separated string is split into individual non-empty filter substrings).
    When `level` is supplied (e.g. `30`), generates tier-specific terms matching
    `Level 30 Armor` / `Level 30 Weapons` / `Lv30` / `30级` while NEVER matching
    other milestone tiers such as Level 10/20/40/50.
    """
    if subject_filter is not None:
        if isinstance(subject_filter, str):
            terms = [part.strip() for part in subject_filter.split(",") if part.strip()]
        else:
            terms = [str(part).strip() for part in subject_filter if str(part).strip()]
        return tuple(dict.fromkeys(terms))
    if level is None:
        return ()
    lvl = int(level)
    if lvl <= 0:
        raise ValueError(f"level must be positive, got {level!r}")
    return (
        f"Level {lvl}",
        f"level {lvl}",
        f"Lv{lvl}",
        f"Lv {lvl}",
        f"lv{lvl}",
        f"lv {lvl}",
        f"{lvl}级",
        f"{lvl} Armor",
        f"{lvl} Weapons",
    )


def diff_equippable_bag_items(
    before_items: Iterable[dict[str, Any]] | None,
    after_items: Iterable[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Identify newly looted equippable bag items by comparing pre/post snapshots.

    Pairs exact `(bag, slot, item_id)` entries first and subtracts remaining
    pre-existing `item_id` multiplicities so duplicate items (such as two
    identical rings) are preserved accurately while pre-existing bag gear is
    never re-equipped.
    """
    before_list = [dict(it) for it in (before_items or ()) if int(it.get("item_id", 0) or 0) > 0]
    after_list = [dict(it) for it in (after_items or ()) if int(it.get("item_id", 0) or 0) > 0]

    before_exact: Counter[tuple[int, int, int]] = Counter(
        (int(it.get("bag", 0)), int(it.get("slot", 0)), int(it["item_id"]))
        for it in before_list
    )
    unmatched_after: list[dict[str, Any]] = []
    for it in after_list:
        key = (int(it.get("bag", 0)), int(it.get("slot", 0)), int(it["item_id"]))
        if before_exact[key] > 0:
            before_exact[key] -= 1
        else:
            unmatched_after.append(it)

    remaining_before_ids: Counter[int] = Counter()
    for (_bag, _slot, iid), cnt in before_exact.items():
        if cnt > 0:
            remaining_before_ids[iid] += cnt

    delta: list[dict[str, Any]] = []
    for it in unmatched_after:
        iid = int(it["item_id"])
        if remaining_before_ids[iid] > 0:
            remaining_before_ids[iid] -= 1
        else:
            delta.append(it)

    delta.sort(key=lambda it: (int(it.get("bag", 0)), int(it.get("slot", 0)), int(it["item_id"])))
    return delta


def _read_max_hp(read_state_fn: Callable[[], dict[str, Any]] | None) -> int | None:
    if read_state_fn is None:
        return None
    st = read_state_fn() or {}
    raw = st.get("max_health")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and int(raw) > 0:
        return int(raw)
    return None


def _open_char_frame_for_snapshot(
    equip_probe: BuiltinEquipProbe,
    *,
    toggle_char_fn: Callable[[], Any],
    sleep_fn: Callable[[float], Any] | None,
    settle_s: float,
) -> tuple[bool, dict[str, Any] | None]:
    """Ensure `CharacterFrame` is open so `WowProbeTown.lua` emits kinds 12/13/14."""
    status = _read_equip_status(equip_probe, timeout_s=4.5)
    if status is not None and status.get("char_shown"):
        return False, status
    toggle_char_fn()
    _sleep(sleep_fn, settle_s)
    status = _read_equip_status(equip_probe, timeout_s=4.5)
    return True, status


def equip_newly_looted_items_builtin(
    equip_probe: BuiltinEquipProbe,
    looted_items: Iterable[dict[str, Any] | int],
    *,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    right_click_raw_fn: Callable[[tuple[int, int], int], Any],
    toggle_char_fn: Callable[[], Any],
    toggle_bag_fn: Callable[[int], Any],
    read_state_fn: Callable[[], dict[str, Any]] | None = None,
    confirm_popup_fn: Callable[[tuple[int, int]], Any] | None = None,
    close_ui_first: bool = True,
    escape_fn: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    settle_s: float = 0.25,
    lock_retry_attempts: int = 3,
    item_slot_map: dict[int, int] | None = None,
    skip_item_ids: Iterable[int] | None = None,
    convert_uiparent_to_screen: bool | None = None,
    ui_width: float | None = None,
    ui_height: float | None = None,
    screen_width: int = 1920,
    screen_height: int = 1080,
    ui_size_fn: Callable[[], tuple[float, float] | dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Zero-chat incremental equip flow with dual-slot (ring/trinket) recovery and fault isolation.

    - Handles single-slot armor, dual rings (`11`/`12`), dual trinkets (`13`/`14`),
      and main-hand/off-hand/wand (`16`/`17`/`18`) via `batch_equip_items_builtin`.
    - When right-clicking two rings or two trinkets causes the second item to displace
      the first from slot `11`/`13`, automatically runs a Pass-2 explicit slot equip
      into partner slot `12`/`14` (and does the same for duplicate identical item IDs).
    - Class-incompatible items (e.g. Leather/Mail on a Mage) or single-item equip
      failures are recorded in `skipped_items` without blocking remaining gear.
    """
    before_max_hp = _read_max_hp(read_state_fn)
    skip_set = {int(iid) for iid in (skip_item_ids or ()) if int(iid) > 0}
    slot_hints = {int(k): int(v) for k, v in (item_slot_map or {}).items()}

    raw_ids: list[int] = []
    for entry in looted_items:
        iid = int(entry) if isinstance(entry, int) else int(entry.get("item_id", 0) or 0)
        if iid > 0:
            raw_ids.append(iid)

    skipped_items: list[dict[str, Any]] = []
    candidates: list[int] = []
    for iid in raw_ids:
        if iid in skip_set:
            skipped_items.append({"item_id": iid, "reason": "proactively_skipped"})
        else:
            candidates.append(iid)

    if not candidates:
        after_max_hp = _read_max_hp(read_state_fn)
        return {
            "ok": True,
            "reason": "no_equippable_items",
            "looted_items": list(raw_ids),
            "equipped_items": [],
            "skipped_items": skipped_items,
            "paperdoll_before": {},
            "paperdoll_after": {},
            "before_max_hp": before_max_hp,
            "after_max_hp": after_max_hp,
            "max_hp_delta": (
                (after_max_hp - before_max_hp)
                if (before_max_hp is not None and after_max_hp is not None)
                else 0
            ),
            "passes": [],
            "mode": "builtin_addon",
        }

    # Build Pass-1 plan (deduplicating identical item IDs into deferred_duplicates
    # so Pass 2 can place the second copy cleanly into its dual partner slot 12/14).
    pass1_plan: list[tuple[int, int | None]] = []
    deferred_duplicates: list[int] = []
    seen_pass1: Counter[int] = Counter()
    for iid in candidates:
        seen_pass1[iid] += 1
        hint_slot = slot_hints.get(iid)
        if hint_slot is not None:
            if seen_pass1[iid] == 1:
                pass1_plan.append((iid, hint_slot))
            elif hint_slot in DUAL_SLOT_PARTNERS:
                pass1_plan.append((iid, DUAL_SLOT_PARTNERS[hint_slot]))
            else:
                deferred_duplicates.append(iid)
        elif seen_pass1[iid] == 1:
            pass1_plan.append((iid, None))
        else:
            deferred_duplicates.append(iid)

    common_kwargs = dict(
        click_raw_fn=click_raw_fn,
        right_click_raw_fn=right_click_raw_fn,
        toggle_char_fn=toggle_char_fn,
        toggle_bag_fn=toggle_bag_fn,
        confirm_popup_fn=confirm_popup_fn,
        close_ui_first=close_ui_first,
        escape_fn=escape_fn,
        sleep_fn=sleep_fn,
        settle_s=settle_s,
        lock_retry_attempts=lock_retry_attempts,
        convert_uiparent_to_screen=convert_uiparent_to_screen,
        ui_width=ui_width,
        ui_height=ui_height,
        screen_width=screen_width,
        screen_height=screen_height,
        ui_size_fn=ui_size_fn,
    )

    opened_char_outer = False
    passes: list[dict[str, Any]] = []
    paperdoll_before: dict[int, int] = {}
    paperdoll_after: dict[int, int] = {}
    aborted_reason: str | None = None

    try:
        status = _read_equip_status(equip_probe, timeout_s=4.5)
        if _is_unsafe_ui(status):
            if close_ui_first and escape_fn is not None:
                escape_fn()
                _sleep(sleep_fn, settle_s)
                status = _read_equip_status(equip_probe, timeout_s=4.5)
            if _is_unsafe_ui(status):
                aborted_reason = "unsafe_ui_open"

        if aborted_reason is None:
            if status is None or not status.get("char_shown"):
                toggle_char_fn()
                opened_char_outer = True
                _sleep(sleep_fn, max(0.55, float(settle_s)))
                status = _read_equip_status(equip_probe, timeout_s=4.5)
                if status is None:
                    _sleep(sleep_fn, 0.55)
                    status = _read_equip_status(equip_probe, timeout_s=4.5)
                elif not status.get("char_shown"):
                    _sleep(sleep_fn, 0.45)
                    toggle_char_fn()
                    _sleep(sleep_fn, 0.65)
                    status = _read_equip_status(equip_probe, timeout_s=4.5)
                if _is_unsafe_ui(status):
                    aborted_reason = "unsafe_ui_open"
                elif status is None or not status.get("char_shown"):
                    aborted_reason = "char_frame_not_open"

        if aborted_reason is not None:
            after_max_hp = _read_max_hp(read_state_fn)
            return {
                "ok": False,
                "reason": aborted_reason,
                "looted_items": list(raw_ids),
                "equipped_items": [],
                "skipped_items": skipped_items,
                "paperdoll_before": {},
                "paperdoll_after": {},
                "before_max_hp": before_max_hp,
                "after_max_hp": after_max_hp,
                "max_hp_delta": 0,
                "passes": passes,
                "mode": "builtin_addon",
            }

        paperdoll_before = _extract_worn_map(equip_probe.read_paperdoll())
        pass1_res = batch_equip_items_builtin(equip_probe, pass1_plan, **common_kwargs)
        passes.append(pass1_res)

        if pass1_res.get("reason") in ("unsafe_ui_open", "char_frame_not_open"):
            aborted_reason = str(pass1_res["reason"])
        else:
            worn_mid = _extract_worn_map(equip_probe.read_paperdoll())
            candidate_set = set(candidates)
            newly_filled_slots: set[int] = {
                sid
                for sid, wid in worn_mid.items()
                if wid in candidate_set and wid != paperdoll_before.get(sid)
            }

            # Pass 2A: Place deferred identical copies (e.g. second copy of same ring/trinket)
            # into the partner dual slot (11->12, 13->14).
            dup_plan: list[tuple[int, int | None]] = []
            reserved_partner_slots: set[int] = set()
            for dup_id in deferred_duplicates:
                placed_slot = next(
                    (
                        sid
                        for sid in (11, 13, 16, 12, 14, 17)
                        if worn_mid.get(sid) == dup_id
                        and DUAL_SLOT_PARTNERS[sid] not in newly_filled_slots
                        and DUAL_SLOT_PARTNERS[sid] not in reserved_partner_slots
                    ),
                    None,
                )
                if placed_slot is not None:
                    partner = DUAL_SLOT_PARTNERS[placed_slot]
                    reserved_partner_slots.add(partner)
                    dup_plan.append((dup_id, partner))
                else:
                    dup_plan.append((dup_id, None))

            if dup_plan:
                dup_res = batch_equip_items_builtin(equip_probe, dup_plan, **common_kwargs)
                passes.append(dup_res)
                worn_mid = _extract_worn_map(equip_probe.read_paperdoll())
                newly_filled_slots = {
                    sid
                    for sid, wid in worn_mid.items()
                    if wid in candidate_set and wid != paperdoll_before.get(sid)
                }

            # Pass 2B: Recover distinct dual-slot items displaced in Pass 1
            # (e.g. Ring B overwrote Ring A in slot 11 while slot 12 still holds old ring).
            open_dual_partners = [
                partner
                for primary, partner in ((11, 12), (13, 14), (16, 17))
                if primary in newly_filled_slots and partner not in newly_filled_slots
            ]
            unverified_auto = [
                iid
                for iid, tslot in pass1_res.get("unverified", ())
                if tslot is None
            ]
            if open_dual_partners and unverified_auto:
                cur_bag_ids = {
                    int(e["item_id"])
                    for e in (equip_probe.read_equippable_bag_items() or ())
                    if int(e.get("item_id", 0) or 0) > 0
                }
                remaining_partners = list(open_dual_partners)
                for unv_id in unverified_auto:
                    if not remaining_partners or unv_id not in cur_bag_ids:
                        continue
                    for partner_slot in list(remaining_partners):
                        rec_res = batch_equip_items_builtin(
                            equip_probe,
                            [(unv_id, partner_slot)],
                            **common_kwargs,
                        )
                        passes.append(rec_res)
                        if rec_res.get("equipped"):
                            remaining_partners.remove(partner_slot)
                            break

            paperdoll_after = _extract_worn_map(equip_probe.read_paperdoll())
    finally:
        if opened_char_outer:
            toggle_char_fn()
            _sleep(sleep_fn, settle_s)

    after_max_hp = _read_max_hp(read_state_fn)
    if aborted_reason is not None:
        return {
            "ok": False,
            "reason": aborted_reason,
            "looted_items": list(raw_ids),
            "equipped_items": [],
            "skipped_items": skipped_items,
            "paperdoll_before": paperdoll_before,
            "paperdoll_after": paperdoll_after,
            "before_max_hp": before_max_hp,
            "after_max_hp": after_max_hp,
            "max_hp_delta": (
                (after_max_hp - before_max_hp)
                if (before_max_hp is not None and after_max_hp is not None)
                else 0
            ),
            "passes": passes,
            "mode": "builtin_addon",
        }

    # Match every candidate against final verified paperdoll slots 1..19.
    equipped_items: list[dict[str, Any]] = []
    claimed_slots: set[int] = set()
    missing_ids = {iid for iid, _s in passes[0].get("missing", ())} if passes else set()

    # Prefer slots that changed during this equip flow first, then already-worn matches.
    changed_slots = [
        sid
        for sid in sorted(paperdoll_after)
        if paperdoll_after.get(sid, 0) > 0
        and paperdoll_after.get(sid) != paperdoll_before.get(sid)
    ]
    unchanged_slots = [
        sid
        for sid in sorted(paperdoll_after)
        if paperdoll_after.get(sid, 0) > 0 and sid not in changed_slots
    ]
    ordered_slots = changed_slots + unchanged_slots

    for iid in candidates:
        matched_slot = next(
            (
                sid
                for sid in ordered_slots
                if sid not in claimed_slots and paperdoll_after.get(sid) == iid
            ),
            None,
        )
        if matched_slot is not None:
            claimed_slots.add(matched_slot)
            equipped_items.append(
                {
                    "item_id": iid,
                    "slot_id": matched_slot,
                    "widget_name": PAPERDOLL_SLOT_WIDGETS.get(
                        matched_slot, f"PaperDollSlot{matched_slot}"
                    ),
                }
            )
        else:
            reason_tag = (
                "missing_from_bags"
                if iid in missing_ids
                else "equip_unverified_or_class_incompatible"
            )
            skipped_items.append({"item_id": iid, "reason": reason_tag})

    ok = len(equipped_items) > 0
    if ok and not skipped_items:
        reason = "equipped_all_looted_items"
    elif ok:
        reason = "equipped_with_skipped_items"
    else:
        reason = "no_looted_items_equipped"

    return {
        "ok": ok,
        "reason": reason,
        "looted_items": list(raw_ids),
        "equipped_items": equipped_items,
        "skipped_items": skipped_items,
        "paperdoll_before": paperdoll_before,
        "paperdoll_after": paperdoll_after,
        "before_max_hp": before_max_hp,
        "after_max_hp": after_max_hp,
        "max_hp_delta": (
            (after_max_hp - before_max_hp)
            if (before_max_hp is not None and after_max_hp is not None)
            else 0
        ),
        "passes": passes,
        "mode": "builtin_addon",
    }


def mail_equip_milestone_builtin(
    mailbox_probe: BuiltinMailboxProbe,
    equip_probe: BuiltinEquipProbe,
    *,
    open_mailbox_fn: Callable[[], dict[str, Any] | bool] | None = None,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    right_click_raw_fn: Callable[[tuple[int, int], int], Any],
    read_state_fn: Callable[[], dict[str, Any]],
    toggle_char_fn: Callable[[], Any],
    toggle_bag_fn: Callable[[int], Any],
    level: int | None = None,
    subject_filter: str | Iterable[str] | None = None,
    dry_run_audit: bool = False,
    confirm_popup_fn: Callable[[tuple[int, int]], Any] | None = None,
    escape_fn: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    max_mail_passes: int = 5,
    settle_s: float = 0.25,
    attach_settle_s: float = 0.30,
    page_settle_s: float = 0.35,
    open_mail_poll_attempts: int = 6,
    open_mail_poll_interval_s: float = 0.15,
    lock_retry_attempts: int = 3,
    item_slot_map: dict[int, int] | None = None,
    skip_item_ids: Iterable[int] | None = None,
    convert_uiparent_to_screen: bool | None = None,
    ui_width: float | None = None,
    ui_height: float | None = None,
    screen_width: int = 1920,
    screen_height: int = 1080,
    ui_size_fn: Callable[[], tuple[float, float] | dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """End-to-end zero-chat milestone mailbox loot + incremental auto-equip workflow (HR-035).

    Flow:
      1. Snapshot pre-loot equippable bag items via `BuiltinEquipProbe` (unless `dry_run_audit`).
      2. Open mailbox (`open_mailbox_fn`), read visible inbox rows via `BuiltinMailboxProbe`,
         and classify rows matching `level` / `subject_filter` vs ignored rows (e.g. Lv40/50).
      3. In `dry_run_audit=True`: close MailFrame, snapshot paperdoll + equippable bags,
         and return without looting or equipping.
      4. In live mode: refuse unfiltered looting (requires `level` or `subject_filter`),
         loot strictly matching mails via `loot_mailbox_attachments_builtin`, close MailFrame,
         snapshot post-loot equippable bag items, compute incremental delta, and equip via
         `equip_newly_looted_items_builtin`.
    """
    filters = build_milestone_mail_subject_filters(level, subject_filter=subject_filter)
    before_max_hp = _read_max_hp(read_state_fn)

    # Step 1: Pre-loot bag snapshot (while MailFrame is closed) so we know exact delta.
    bag_items_before: list[dict[str, Any]] = []
    paperdoll_before_loot: dict[int, int] = {}
    if not dry_run_audit:
        opened_pre, pre_status = _open_char_frame_for_snapshot(
            equip_probe,
            toggle_char_fn=toggle_char_fn,
            sleep_fn=sleep_fn,
            settle_s=settle_s,
        )
        try:
            if pre_status is not None and pre_status.get("char_shown"):
                paperdoll_before_loot = _extract_worn_map(equip_probe.read_paperdoll())
                bag_items_before = equip_probe.read_equippable_bag_items() or []
        finally:
            if opened_pre:
                toggle_char_fn()
                _sleep(sleep_fn, settle_s)

    # Step 2: Open mailbox if opener callback supplied.
    mailbox_open_res: Any = None
    if open_mailbox_fn is not None:
        mailbox_open_res = open_mailbox_fn()
        open_ok = (
            bool(mailbox_open_res.get("ok", False))
            if isinstance(mailbox_open_res, dict)
            else bool(mailbox_open_res)
        )
        if not open_ok:
            return {
                "ok": False,
                "reason": (
                    str(mailbox_open_res.get("reason", "mailbox_open_failed"))
                    if isinstance(mailbox_open_res, dict)
                    else "mailbox_open_failed"
                ),
                "level": level,
                "filters": filters,
                "dry_run_audit": dry_run_audit,
                "mailbox_open": mailbox_open_res,
                "inbox_rows": [],
                "matched_rows": [],
                "ignored_rows": [],
                "loot": None,
                "looted_items": [],
                "equipped_items": [],
                "skipped_items": [],
                "before_max_hp": before_max_hp,
                "after_max_hp": _read_max_hp(read_state_fn),
                "mode": "builtin_addon",
            }

    # Step 3: Audit inbox rows via BuiltinMailboxProbe (rewind to page 1 first!).
    mail_status = mailbox_probe.read_status()
    if mail_status is not None and mail_status.get("mail_open"):
        for _ in range(10):
            _pg = int(mail_status.get("page_num", 1) or 1)
            _prev_xy = _xy(mail_status.get("prev_xy"))
            if _pg <= 1 or not _is_valid_xy(_prev_xy):
                break
            if not _click_succeeded(click_raw_fn(_prev_xy, "InboxPrevPageButton")):
                break
            _sleep(sleep_fn, 0.35)
            _refreshed = mailbox_probe.read_status()
            if _refreshed is None or not _refreshed.get("mail_open"):
                break
            mail_status = _refreshed
    if mail_status is None or not mail_status.get("mail_open"):
        return {
            "ok": False,
            "reason": "mail_not_open",
            "level": level,
            "filters": filters,
            "dry_run_audit": dry_run_audit,
            "mailbox_open": mailbox_open_res,
            "inbox_rows": [],
            "matched_rows": [],
            "ignored_rows": [],
            "loot": None,
            "looted_items": [],
            "equipped_items": [],
            "skipped_items": [],
            "before_max_hp": before_max_hp,
            "after_max_hp": _read_max_hp(read_state_fn),
            "mode": "builtin_addon",
        }

    rows = mailbox_probe.read_visible_rows(mail_status) or []
    matched = (
        BuiltinMailboxProbe.find_matching_rows(rows, subject_filter=filters)
        if filters
        else []
    )
    matched_ids = {int(r.get("mail_idx", 0)) for r in matched}
    inbox_summary = [
        {
            "mail_idx": int(r.get("mail_idx", 0)),
            "row_idx": int(r.get("row_idx", 0)),
            "subject": str(r.get("subject") or ""),
            "has_item": int(r.get("has_item", 0) or 0),
            "cod": int(r.get("cod", 0) or 0),
            "matched": int(r.get("mail_idx", 0)) in matched_ids,
        }
        for r in rows
    ]
    matched_summary = [r for r in inbox_summary if r["matched"]]
    ignored_summary = [r for r in inbox_summary if not r["matched"]]

    def _close_mail_frame() -> None:
        close_xy = _xy(mail_status.get("close_xy"))
        closed = False
        if _is_valid_xy(close_xy):
            eff_click = click_raw_fn
            if _should_convert_uiparent(convert_uiparent_to_screen, ui_width, ui_height, ui_size_fn=ui_size_fn):
                eff_click = make_screen_click_adapter(
                    click_raw_fn,
                    ui_width=ui_width,
                    ui_height=ui_height,
                    ui_size_fn=ui_size_fn,
                    screen_width=screen_width,
                    screen_height=screen_height,
                )
            closed = _click_succeeded(eff_click(close_xy, "InboxCloseButton"))
        if not closed and escape_fn is not None:
            escape_fn()
        _sleep(sleep_fn, settle_s)

    if dry_run_audit:
        _close_mail_frame()
        opened_aud, aud_status = _open_char_frame_for_snapshot(
            equip_probe,
            toggle_char_fn=toggle_char_fn,
            sleep_fn=sleep_fn,
            settle_s=settle_s,
        )
        audit_paperdoll: dict[int, int] = {}
        audit_bags: list[dict[str, Any]] = []
        try:
            if aud_status is not None and aud_status.get("char_shown"):
                audit_paperdoll = _extract_worn_map(equip_probe.read_paperdoll())
                audit_bags = equip_probe.read_equippable_bag_items() or []
        finally:
            if opened_aud:
                toggle_char_fn()
                _sleep(sleep_fn, settle_s)
        return {
            "ok": True,
            "reason": "dry_run_audit",
            "level": level,
            "filters": filters,
            "dry_run_audit": True,
            "mailbox_open": mailbox_open_res,
            "inbox_rows": inbox_summary,
            "matched_rows": matched_summary,
            "ignored_rows": ignored_summary,
            "loot": None,
            "looted_items": [],
            "equipped_items": [],
            "skipped_items": [],
            "bag_equippable_items": audit_bags,
            "paperdoll_before": audit_paperdoll,
            "paperdoll_after": audit_paperdoll,
            "before_max_hp": before_max_hp,
            "after_max_hp": _read_max_hp(read_state_fn),
            "max_hp_delta": 0,
            "mode": "builtin_addon",
        }

    if not filters:
        _close_mail_frame()
        return {
            "ok": False,
            "reason": "missing_level_or_subject_filter",
            "level": level,
            "filters": filters,
            "dry_run_audit": False,
            "mailbox_open": mailbox_open_res,
            "inbox_rows": inbox_summary,
            "matched_rows": [],
            "ignored_rows": ignored_summary,
            "loot": None,
            "looted_items": [],
            "equipped_items": [],
            "skipped_items": [],
            "before_max_hp": before_max_hp,
            "after_max_hp": _read_max_hp(read_state_fn),
            "max_hp_delta": 0,
            "mode": "builtin_addon",
        }

    # Step 4: Loot strictly matching mails (NEVER opens non-matching Lv40/50 rows).
    loot_res = loot_mailbox_attachments_builtin(
        mailbox_probe,
        click_raw_fn=click_raw_fn,
        read_state_fn=read_state_fn,
        subject_filter=filters,
        close_mail_after=True,
        escape_fn=escape_fn,
        max_passes=max_mail_passes,
        sleep_fn=sleep_fn,
        attach_settle_s=attach_settle_s,
        page_settle_s=page_settle_s,
        open_mail_poll_attempts=open_mail_poll_attempts,
        open_mail_poll_interval_s=open_mail_poll_interval_s,
        convert_uiparent_to_screen=convert_uiparent_to_screen,
        ui_width=ui_width,
        ui_height=ui_height,
        screen_width=screen_width,
        screen_height=screen_height,
    )

    if not loot_res.get("ok") and int(loot_res.get("items_looted", 0) or 0) <= 0:
        return {
            "ok": False,
            "reason": str(loot_res.get("reason", "no_mail_items_looted")),
            "level": level,
            "filters": filters,
            "dry_run_audit": False,
            "mailbox_open": mailbox_open_res,
            "inbox_rows": inbox_summary,
            "matched_rows": matched_summary,
            "ignored_rows": ignored_summary,
            "loot": loot_res,
            "looted_items": [],
            "equipped_items": [],
            "skipped_items": [],
            "paperdoll_before": paperdoll_before_loot,
            "paperdoll_after": paperdoll_before_loot,
            "before_max_hp": before_max_hp,
            "after_max_hp": _read_max_hp(read_state_fn),
            "max_hp_delta": 0,
            "mode": "builtin_addon",
        }

    # Step 5: Post-loot bag snapshot & incremental delta identification.
    opened_post, post_status = _open_char_frame_for_snapshot(
        equip_probe,
        toggle_char_fn=toggle_char_fn,
        sleep_fn=sleep_fn,
        settle_s=settle_s,
    )
    bag_items_after: list[dict[str, Any]] = []
    try:
        if post_status is not None and post_status.get("char_shown"):
            bag_items_after = equip_probe.read_equippable_bag_items() or []
        delta_items = diff_equippable_bag_items(bag_items_before, bag_items_after)

        if not delta_items:
            after_max_hp = _read_max_hp(read_state_fn)
            return {
                "ok": True,
                "reason": "looted_no_equippable_delta",
                "level": level,
                "filters": filters,
                "dry_run_audit": False,
                "mailbox_open": mailbox_open_res,
                "inbox_rows": inbox_summary,
                "matched_rows": matched_summary,
                "ignored_rows": ignored_summary,
                "loot": loot_res,
                "looted_items": [],
                "equipped_items": [],
                "skipped_items": [],
                "paperdoll_before": paperdoll_before_loot,
                "paperdoll_after": paperdoll_before_loot,
                "before_max_hp": before_max_hp,
                "after_max_hp": after_max_hp,
                "max_hp_delta": (
                    (after_max_hp - before_max_hp)
                    if (before_max_hp is not None and after_max_hp is not None)
                    else 0
                ),
                "mode": "builtin_addon",
            }

        # Step 6: Equip newly looted items (CharacterFrame is already open so no extra toggle).
        equip_res = equip_newly_looted_items_builtin(
            equip_probe,
            delta_items,
            click_raw_fn=click_raw_fn,
            right_click_raw_fn=right_click_raw_fn,
            toggle_char_fn=toggle_char_fn,
            toggle_bag_fn=toggle_bag_fn,
            read_state_fn=read_state_fn,
            confirm_popup_fn=confirm_popup_fn,
            close_ui_first=True,
            escape_fn=escape_fn,
            sleep_fn=sleep_fn,
            settle_s=settle_s,
            lock_retry_attempts=lock_retry_attempts,
            item_slot_map=item_slot_map,
            skip_item_ids=skip_item_ids,
            convert_uiparent_to_screen=convert_uiparent_to_screen,
            ui_width=ui_width,
            ui_height=ui_height,
            screen_width=screen_width,
            screen_height=screen_height,
            ui_size_fn=ui_size_fn,
        )
    finally:
        if opened_post:
            toggle_char_fn()
            _sleep(sleep_fn, settle_s)

    after_max_hp = _read_max_hp(read_state_fn)
    if after_max_hp is None:
        after_max_hp = equip_res.get("after_max_hp")

    return {
        "ok": bool(equip_res.get("ok")),
        "reason": str(equip_res.get("reason", "equip_failed")),
        "level": level,
        "filters": filters,
        "dry_run_audit": False,
        "mailbox_open": mailbox_open_res,
        "inbox_rows": inbox_summary,
        "matched_rows": matched_summary,
        "ignored_rows": ignored_summary,
        "loot": loot_res,
        "looted_items": list(equip_res.get("looted_items") or []),
        "equipped_items": list(equip_res.get("equipped_items") or []),
        "skipped_items": list(equip_res.get("skipped_items") or []),
        "paperdoll_before": equip_res.get("paperdoll_before") or paperdoll_before_loot,
        "paperdoll_after": equip_res.get("paperdoll_after") or {},
        "before_max_hp": before_max_hp,
        "after_max_hp": after_max_hp,
        "max_hp_delta": (
            (after_max_hp - before_max_hp)
            if (before_max_hp is not None and after_max_hp is not None)
            else 0
        ),
        "equip": equip_res,
        "mode": "builtin_addon",
    }


COMBAT_PAPERDOLL_SLOTS: tuple[int, ...] = (1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18)


def equip_bags_builtin(
    equip_probe: BuiltinEquipProbe,
    *,
    click_raw_fn: Callable[[tuple[int, int], str], Any],
    right_click_raw_fn: Callable[[tuple[int, int], int], Any],
    read_state_fn: Callable[[], dict[str, Any]],
    toggle_char_fn: Callable[[], Any],
    toggle_bag_fn: Callable[[int], Any],
    item_ids: Iterable[int] | None = None,
    auto_all: bool = False,
    dry_run: bool = False,
    confirm_popup_fn: Callable[[tuple[int, int]], Any] | None = None,
    escape_fn: Callable[[], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    settle_s: float = 0.25,
    lock_retry_attempts: int = 3,
    item_slot_map: dict[int, int] | None = None,
    skip_item_ids: Iterable[int] | None = None,
    convert_uiparent_to_screen: bool | None = None,
    ui_width: float | None = None,
    ui_height: float | None = None,
    screen_width: int = 1920,
    screen_height: int = 1080,
    ui_size_fn: Callable[[], tuple[float, float] | dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Zero-chat in-place bag gear equip workflow (`wow_cli.py equip-bags`).

    Works anywhere safe (field or town) with ZERO chat typing (`WOWCLIENT_NO_CHAT_TYPING=1`):
      - Opens `CharacterFrame` once to inspect paperdoll (slots 1..19) and all equippable
        items across bags 0..4 (`read_equippable_bag_items()`).
      - When `item_ids` is specified, equips those exact item IDs (supporting bags 0..4,
        BoE `StaticPopup1Button1` confirmation, and dual-slot ring/trinket placement).
      - When `item_ids` is omitted: scans bags 0..4 and filters candidate equippable items
        not already worn (excluding `skip_item_ids`), prioritizing items targeting empty
        paperdoll slots first. If all combat slots are already filled and `auto_all=False`,
        refuses blind swaps unless `--auto-all` or `--item-ids` is explicitly passed.
      - When `dry_run=True`, returns the full audit snapshot without right-clicking anything.
    """
    before_max_hp = _read_max_hp(read_state_fn)
    skip_set = {int(iid) for iid in (skip_item_ids or ()) if int(iid) > 0}
    slot_hints = {int(k): int(v) for k, v in (item_slot_map or {}).items()}
    explicit_ids: list[int] = [int(iid) for iid in (item_ids or ()) if int(iid) > 0]

    opened_char_outer = False
    paperdoll_before: dict[int, int] = {}
    bag_equippable_items: list[dict[str, Any]] = []
    aborted_reason: str | None = None

    try:
        status = _read_equip_status(equip_probe, timeout_s=4.5)
        if _is_unsafe_ui(status):
            if escape_fn is not None:
                escape_fn()
                _sleep(sleep_fn, settle_s)
                status = _read_equip_status(equip_probe, timeout_s=4.5)
            if _is_unsafe_ui(status):
                aborted_reason = "unsafe_ui_open"

        if aborted_reason is None:
            if status is None or not status.get("char_shown"):
                toggle_char_fn()
                opened_char_outer = True
                _sleep(sleep_fn, max(0.55, float(settle_s)))
                status = _read_equip_status(equip_probe, timeout_s=4.5)
                if status is None:
                    _sleep(sleep_fn, 0.55)
                    status = _read_equip_status(equip_probe, timeout_s=4.5)
                elif not status.get("char_shown"):
                    _sleep(sleep_fn, 0.45)
                    toggle_char_fn()
                    _sleep(sleep_fn, 0.65)
                    status = _read_equip_status(equip_probe, timeout_s=4.5)
                if _is_unsafe_ui(status):
                    aborted_reason = "unsafe_ui_open"
                elif status is None or not status.get("char_shown"):
                    aborted_reason = "char_frame_not_open"

        if aborted_reason is not None:
            after_max_hp = _read_max_hp(read_state_fn)
            return {
                "ok": False,
                "reason": aborted_reason,
                "dry_run": bool(dry_run),
                "auto_all": bool(auto_all),
                "requested_item_ids": explicit_ids,
                "candidate_item_ids": [],
                "empty_slots": [],
                "bag_equippable_items": [],
                "equipped_items": [],
                "skipped_items": [],
                "paperdoll_before": {},
                "paperdoll_after": {},
                "before_max_hp": before_max_hp,
                "after_max_hp": after_max_hp,
                "max_hp_delta": 0,
                "mode": "builtin_addon",
            }

        paperdoll_before = _extract_worn_map(equip_probe.read_paperdoll())
        bag_equippable_items = equip_probe.read_equippable_bag_items() or []
        empty_slots = [sid for sid in COMBAT_PAPERDOLL_SLOTS if paperdoll_before.get(sid, 0) == 0]
        worn_ids = {wid for wid in paperdoll_before.values() if wid > 0}
        empty_dual_partners = {
            primary
            for primary, partner in ((11, 12), (12, 11), (13, 14), (14, 13))
            if paperdoll_before.get(primary, 0) > 0 and paperdoll_before.get(partner, 0) == 0
        }
        empty_dual_item_ids = {paperdoll_before[sid] for sid in empty_dual_partners}

        skipped_items: list[dict[str, Any]] = []
        if explicit_ids:
            candidate_ids = list(explicit_ids)
        else:
            empty_slot_set = set(empty_slots)
            empty_slot_first: list[int] = []
            other_candidates: list[int] = []
            for entry in bag_equippable_items:
                iid = int(entry.get("item_id", 0) or 0)
                if iid <= 0:
                    continue
                if iid in skip_set:
                    skipped_items.append({"item_id": iid, "reason": "proactively_skipped"})
                    continue
                if iid in worn_ids and iid not in empty_dual_item_ids:
                    skipped_items.append({"item_id": iid, "reason": "already_worn"})
                    continue
                hint_slot = slot_hints.get(iid)
                if hint_slot is not None and hint_slot in empty_slot_set:
                    empty_slot_first.append(iid)
                else:
                    other_candidates.append(iid)

            if auto_all:
                candidate_ids = empty_slot_first + other_candidates
            elif empty_slot_first:
                candidate_ids = empty_slot_first
            elif empty_slots:
                candidate_ids = other_candidates
            else:
                candidate_ids = []

        bag_summary = [
            {
                "bag": int(e.get("bag", 0)),
                "slot": int(e.get("slot", 0)),
                "item_id": int(e.get("item_id", 0)),
                "locked": bool(e.get("locked", False)),
            }
            for e in bag_equippable_items
        ]

        if dry_run:
            after_max_hp = _read_max_hp(read_state_fn)
            return {
                "ok": True,
                "reason": "dry_run",
                "dry_run": True,
                "auto_all": bool(auto_all),
                "requested_item_ids": explicit_ids,
                "candidate_item_ids": list(candidate_ids),
                "empty_slots": empty_slots,
                "bag_equippable_items": bag_summary,
                "equipped_items": [],
                "skipped_items": skipped_items,
                "paperdoll_before": paperdoll_before,
                "paperdoll_after": dict(paperdoll_before),
                "before_max_hp": before_max_hp,
                "after_max_hp": after_max_hp,
                "max_hp_delta": 0,
                "mode": "builtin_addon",
            }

        if not candidate_ids:
            after_max_hp = _read_max_hp(read_state_fn)
            no_cand_reason = (
                "no_empty_slots_use_auto_all_or_item_ids"
                if (not explicit_ids and not auto_all and not empty_slots and bag_equippable_items)
                else "no_equippable_items"
            )
            return {
                "ok": True,
                "reason": no_cand_reason,
                "dry_run": False,
                "auto_all": bool(auto_all),
                "requested_item_ids": explicit_ids,
                "candidate_item_ids": [],
                "empty_slots": empty_slots,
                "bag_equippable_items": bag_summary,
                "equipped_items": [],
                "skipped_items": skipped_items,
                "paperdoll_before": paperdoll_before,
                "paperdoll_after": dict(paperdoll_before),
                "before_max_hp": before_max_hp,
                "after_max_hp": after_max_hp,
                "max_hp_delta": 0,
                "mode": "builtin_addon",
            }

        equip_res = equip_newly_looted_items_builtin(
            equip_probe,
            candidate_ids,
            click_raw_fn=click_raw_fn,
            right_click_raw_fn=right_click_raw_fn,
            toggle_char_fn=toggle_char_fn,
            toggle_bag_fn=toggle_bag_fn,
            read_state_fn=read_state_fn,
            confirm_popup_fn=confirm_popup_fn,
            close_ui_first=True,
            escape_fn=escape_fn,
            sleep_fn=sleep_fn,
            settle_s=settle_s,
            lock_retry_attempts=lock_retry_attempts,
            item_slot_map=item_slot_map,
            skip_item_ids=skip_item_ids,
            convert_uiparent_to_screen=convert_uiparent_to_screen,
            ui_width=ui_width,
            ui_height=ui_height,
            screen_width=screen_width,
            screen_height=screen_height,
            ui_size_fn=ui_size_fn,
        )
    finally:
        if opened_char_outer:
            toggle_char_fn()
            _sleep(sleep_fn, settle_s)

    after_max_hp = _read_max_hp(read_state_fn)
    if after_max_hp is None:
        after_max_hp = equip_res.get("after_max_hp")

    combined_skipped = list(skipped_items) + list(equip_res.get("skipped_items") or [])
    equipped_items = list(equip_res.get("equipped_items") or [])
    ok = bool(equip_res.get("ok"))
    reason = str(equip_res.get("reason", "equip_failed"))
    if ok and not combined_skipped:
        reason = "equipped_all_bag_items"
    elif ok:
        reason = "equipped_bag_items_with_skips"

    return {
        "ok": ok,
        "reason": reason,
        "dry_run": False,
        "auto_all": bool(auto_all),
        "requested_item_ids": explicit_ids,
        "candidate_item_ids": list(candidate_ids),
        "empty_slots": empty_slots,
        "bag_equippable_items": bag_summary,
        "equipped_items": equipped_items,
        "skipped_items": combined_skipped,
        "paperdoll_before": equip_res.get("paperdoll_before") or paperdoll_before,
        "paperdoll_after": equip_res.get("paperdoll_after") or {},
        "before_max_hp": before_max_hp,
        "after_max_hp": after_max_hp,
        "max_hp_delta": (
            (after_max_hp - before_max_hp)
            if (before_max_hp is not None and after_max_hp is not None)
            else 0
        ),
        "equip": equip_res,
        "mode": "builtin_addon",
    }


__all__ = [
    "COMBAT_PAPERDOLL_SLOTS",
    "DUAL_SLOT_PARTNERS",
    "uiparent_to_screen_xy",
    "make_screen_click_adapter",
    "build_milestone_mail_subject_filters",
    "diff_equippable_bag_items",
    "loot_mailbox_attachments_builtin",
    "batch_equip_items_builtin",
    "equip_newly_looted_items_builtin",
    "mail_equip_milestone_builtin",
    "equip_bags_builtin",
]
