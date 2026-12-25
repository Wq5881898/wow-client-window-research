# Design Spec: 100% Zero-Chat Migration for Trainer, Mailbox, and Batch Equip

Target files (design only; no files modified):
- `probes/WowProbeWotLK/WowProbeTown.lua`
- `scripts/wowclient/town.py` (`_TrainerControlProbe`, `train_named_spell`, `loot_mailbox_attachments`, `batch_equip_items`)
- `scripts/probe_wotlk_static_check.py`

---

## 1. Exact Read-Only `WowProbeTown.lua` Packet Kinds

### Backward Compatibility & Framing Invariants
- Existing protocol (`MAGIC = 0x5A`, `CELL = 8`, `frame:SetWidth(760)` = 95 cells max, `payload_len <= 85` bytes, `TICK_S = 0.12`, Cyan-Yellow-Red ... Cyan + 2-byte checksum) is **unchanged**.
- Existing packet kinds remain untouched:
  - `1 = KIND_MERCHANT_STATUS`, `2 = KIND_BAG_PAGE`, `3 = KIND_BAG_BAR` (backward compatible with vendor & HR-001).
  - `4` (legacy `_TaxiControlProbe`) and `5` (legacy `_TrainerControlProbe`) remain reserved so legacy `scanner_mode='chat_run'` unit tests never collide.
- **Visibility & conditional cycle scheduling** (`OnUpdate` + `rebuild_cycle`):
  - Show strip when `merchant_open or trainer_open or mail_open or char_open or popup_open or bags_open`.
  - Emit only the packet family for currently open UI frames (keeps cycle latency `< 1.5s` and avoids wasting ticks on merchant/bag pages when only trainer or mail is open):
    - `merchant_open or bags_open` -> `1, 3, 2` (identical to today).
    - `trainer_open` -> `6, 7*, 8*`.
    - `mail_open` -> `9, 10*` (+ `11` only while `OpenMailFrame:IsShown()`).
    - `char_open or popup_open` -> `12, 13*` (+ `3, 14*` while `char_open`).

### Deterministic Locale-Safe String Hashing (Lua 5.1 & Python Identical)
Because Lua cannot receive target strings via `/run`, both Lua and Python compute identical ASCII-folded UTF-8 hashes (matching WoW 3.3.5a `string.lower` behavior across enUS/zhCN without `bit` library dependency):
- `hash32_lower(s)`: `h = 0; for byte b in utf8(s): if 65<=b<=90: b+=32; h = (h * 31 + b) % 4294967291` (`< 2^32`, exact in Lua IEEE-754 double since `4294967291 * 31 < 2^53`).
- `hash16_lower(s)`: `h = 0; for byte b in utf8(s): if 65<=b<=90: b+=32; h = (h * 31 + b) % 65521` (identical to existing `_WNH`, returning `0` for `""`).

### New Packet Schemas (All Little-Endian, All `<= 79` Bytes / `<= 712px < 760px`)

| Kind | Constant | Trigger | Max Size | Binary Layout |
|---:|---|---|---:|---|
| `6` | `KIND_TRAINER_STATUS` | `ClassTrainerFrame:IsShown()` | `79 B` | `u8 open`, `u16 num_services`, `u16 scroll_offset`, `u16 selected_idx`, `u32 selected_cost`, `u16 train_x,y`, `u16 up_x,y`, `u16 down_x,y`, `u16 close_x,y`, `u8 trainer_pages`, `u8 spellbook_pages`, `u16 spell_count`, `u32 spell_digest`, `11 × (u16 row_x, u16 row_y)` for `ClassTrainerSkill1..11` |
| `7` | `KIND_TRAINER_PAGE` | `ClassTrainerFrame:IsShown()` | `68 B` | `u8 page_idx`, `u8 total_pages`, `u8 count` (`<=5`) + `count × (u16 service_idx, u8 status, u32 name_h32, u16 rank_h16, u32 cost)` (`13 B`/entry; headers skipped; `status`: `0=available, 1=unavailable, 2=used, 3=other`) |
| `8` | `KIND_SPELLBOOK_PAGE` | `ClassTrainerFrame:IsShown()` | `75 B` | `u8 page_idx`, `u8 total_pages`, `u8 count` (`<=12`) + `count × (u32 name_h32, u16 rank_h16)` (`6 B`/entry across `1..GetNumSpellTabs()`) |
| `9` | `KIND_MAIL_STATUS` | `MailFrame:IsShown()` | `30 B` | `u8 mail_open`, `u8 open_mail_shown`, `u16 num_items`, `u16 total_items`, `u8 page_num`, `u16 open_mail_id`, `u8 visible_rows`, `u16 prev_x,y`, `u16 next_x,y`, `u16 close_x,y`, `u16 open_close_x,y`, `u16 open_money_x,y` (`prev`/`next` emit `0,0` unless `:IsEnabled() == 1`) |
| `10` | `KIND_MAIL_ROW` | `MailFrame:IsShown()` (visible page `1..7` only) | `77 B` | `u16 mail_idx`, `u8 row_idx (1..7)`, `u8 has_item`, `u32 money`, `u32 cod`, `u16 btn_x,y` (`MailItem{row}Button`), `u8 subj_len (<=60)`, `u8[subj_len] subject_utf8` (raw UTF-8 bytes so Python performs exact `subject_filter` substring matching) |
| `11` | `KIND_OPEN_MAIL_ATTACH` | `OpenMailFrame:IsShown()` | `69 B` | `u16 open_mail_id`, `u32 cod`, `u16 attach_mask (bits 0..11)`, `u8 count (<=12)` + `count × (u8 attach_slot 1..12, u16 rx, u16 ry)` (`OpenMailAttachmentButton{slot}`; all 12 attachments fit in 1 packet) |
| `12` | `KIND_EQUIP_STATUS` | `CharacterFrame` or `StaticPopup1` shown | `24 B` | `u8 char_shown`, `u8 paperdoll_shown`, `u8 merchant_shown`, `u8 mail_shown`, `u8 popup_shown`, `u16 popup_x,y` (`StaticPopup1Button1`), `u8 cursor_type (0=none,1=item,2=other)`, `u32 cursor_item_id`, `u8 open_bags_mask`, `u8[5] bag_slots`, `u16 char_close_x,y` |
| `13` | `KIND_PAPERDOLL_PAGE` | `CharacterFrame:IsShown()` | `75 B` | `u8 page_idx (1..3)`, `u8 total_pages (3)`, `u8 count (<=8)` + `count × (u8 slot_id 1..19, u32 worn_item_id, u16 rx, u16 ry)` (`9 B`/slot; 3 pages cover slots `1..8`, `9..16`, `17..19`) |
| `14` | `KIND_EQUIP_BAG_PAGE` | `CharacterFrame:IsShown()` | `68 B` | `u8 page_idx`, `u8 total_pages`, `u8 count (<=5)` + `count × (u8 bag, u8 slot, u8 frame_idx, u8 item_idx, u16 rx, u16 ry, u32 item_id, u8 locked)` (`13 B`/item; includes **all** equippable items regardless of quality `0..7` or `sell_val == 0`, without altering `KIND_BAG_PAGE`) |

---

## 2. Minimal WotLK 3.3.5a Lua APIs Used (0 Protected Calls / 0 Chat `/run`)

| Subsystem | Read-Only Lua APIs & Widget Reads | Explicitly Excluded Mutation/Protected APIs |
|---|---|---|
| **Trainer** | `ClassTrainerFrame:IsShown()/:IsVisible()`, `GetNumTrainerServices()`, `GetTrainerServiceInfo(i)`, `GetTrainerServiceCost(i)`, `GetTrainerSelectionIndex()`, `FauxScrollFrame_GetOffset(ClassTrainerListScrollFrame)`, `GetNumSpellTabs()`, `GetSpellTabInfo(t)`, `GetSpellName(i, BOOKTYPE_SPELL)`, `raw_center(ClassTrainerTrainButton / ScrollUp / ScrollDown / CloseButton / ClassTrainerSkill1..11)` | `BuyTrainerService`, `SelectTrainerService`, `:Click()`, `SendChatMessage`, `/run` |
| **Mailbox** | `MailFrame:IsShown()`, `OpenMailFrame:IsShown()`, `InboxFrame.pageNum`, `InboxFrame.openMailID`, `GetInboxNumItems()`, `GetInboxHeaderInfo(i)` (nil-safe: `tonumber(hasItem) or 0`, `tonumber(cod) or 0`, `subject or ""`), `GetInboxItem(id, a)`, `btn:IsEnabled() == 1`, `raw_center(MailItem1..7Button / InboxPrevPageButton / InboxNextPageButton / InboxCloseButton / OpenMailCloseButton / OpenMailMoneyButton / OpenMailAttachmentButton1..12)` | `AutoLootMailItem`, `TakeInboxItem`, `TakeInboxMoney`, `DeleteInboxItem`, `CloseMail`, `CloseAllBags`, `:Click()` |
| **Equip / Paperdoll** | `CharacterFrame:IsShown()`, `PaperDollFrame:IsVisible()`, `StaticPopup1:IsVisible()`, `StaticPopup1Button1:IsVisible()`, `GetCursorInfo()`, `GetInventoryItemID("player", 1..19)`, `GetContainerNumSlots(b)`, `GetContainerItemID(b, s)`, `GetContainerItemInfo(b, s)`, `IsEquippableItem(id)` + `select(9, GetItemInfo(id)) ~= ""` fallback, `raw_center(CharacterHeadSlot..CharacterTabardSlot, StaticPopup1Button1, CharacterFrameCloseButton, ContainerFrame{f}Item{idx})` | `PickupContainerItem`, `UseContainerItem`, `EquipCursorItem`, `AutoEquipCursorItem`, `EquipPendingItem`, `EquipItemByName`, `ClearCursor`, `CloseAllBags`, `:Click()` |

Paperdoll slot widget table (`1..19`, standard WoW 3.3.5a `PaperDollFrame.xml`):
`CharacterHeadSlot`, `CharacterNeckSlot`, `CharacterShoulderSlot`, `CharacterShirtSlot`, `CharacterChestSlot`, `CharacterWaistSlot`, `CharacterLegsSlot`, `CharacterFeetSlot`, `CharacterWristSlot`, `CharacterHandsSlot`, `CharacterFinger0Slot`, `CharacterFinger1Slot`, `CharacterTrinket0Slot`, `CharacterTrinket1Slot`, `CharacterBackSlot`, `CharacterMainHandSlot`, `CharacterSecondaryHandSlot`, `CharacterRangedSlot`, `CharacterTabardSlot`.

---

## 3. Concrete Python Migration Plan (`scripts/wowclient/town.py`)

Add constants `RO_STRIP_KIND_TRAINER_STATUS = 6` .. `RO_STRIP_KIND_EQUIP_BAG_PAGE = 14`, helper `_ro_hash32_lower` / `_ro_hash16_lower`, and `VK_C = 0x43` (in `constants.py` / `town.py`). Update `ReadOnlyLuaMerchantScanner._detect_builtin_strip()` to recognize kinds `1..3` and `6..14` (or let each probe subclass specify its `ACCEPTED_KINDS`).

### A. `_TrainerControlProbe` & `train_named_spell` (lines 3217–3328)
1. **Default to zero-chat**: Change `train_named_spell(..., scanner_mode='builtin_addon')` (instantiate `_TrainerControlProbe(runtime, scanner_mode=scanner_mode)` instead of hardcoded `'chat_run'`).
2. **`_TrainerControlProbe` builtin mode** (preserves exact `snapshot()` dict contract `{open, index, available, listed, row, point, selected, cost, train_point, known, rank_sum}` so `train_named_spell` logic and `test_named_trainer.py` stay intact):
   - `set_target(name, rank)`: when `self._builtin`, compute and store `self._target_name_h32 = _ro_hash32_lower(name)` and `self._target_rank_h16 = _ro_hash16_lower(rank or '')` locally (0 chat).
   - `snapshot()`:
     - Wait for `KIND_TRAINER_STATUS (6)` (timeout -> return `dict(open=False, known=0, rank_sum=0)` if trainer closed).
     - Collect `KIND_TRAINER_PAGE (7)` pages `1..trainer_pages` (cache across scroll steps once `num_services` is unchanged!) and `KIND_SPELLBOOK_PAGE (8)` pages `1..spellbook_pages` (re-read only on first snapshot and post-train verification, or whenever `spell_count`/`spell_digest` in kind `6` changes!).
     - Compute `index, available, listed` in Python by matching `(name_h32, rank_h16)` against trainer pages; compute `row = index - scroll_offset` (`12` if `< 1` using `up_xy`, `13` if `> 11` using `down_xy`, else `row_coords[row]`); compute `known, rank_sum` from spellbook pages.
3. **Click & Verify**: Unchanged external clicks (`click_named_button` on `ScrollUp`/`ScrollDown`, `ClassTrainerSkill{row}`, `ClassTrainerTrainButton`), verified by `selected == index` + `book_changed` + `spent == cost`.

### B. `loot_mailbox_attachments` (lines 4387–4489)
1. Add `_MailboxControlProbe(ReadOnlyLuaMerchantScanner)` (`ACCEPTED_KINDS = (9, 10, 11)`, default `scanner_mode='builtin_addon'`):
   - `read_status()` -> decodes `KIND_MAIL_STATUS (9)`.
   - `read_visible_rows(status)` -> collects `KIND_MAIL_ROW (10)` for `row_idx in 1..status['visible_rows']` (bounded to `<= 7` packets, `~0.9s`).
   - `read_open_mail_attachments()` -> decodes `KIND_OPEN_MAIL_ATTACH (11)`.
2. **Zero-chat loot loop** (replaces `send_chat_command(loot_cmd)`):
   - Confirm `MailFrame` open via `read_status()`; never open bags during mail looting (preserves anti-occlusion for `WowProbeLive`).
   - Normalize `subject_filter` into `terms` (`str` or iterable of substrings); filter rows where `has_item > 0` and `cod == 0` and (no filter or any `term in row['subject']`).
   - For each matching visible row:
     1. Left-click `MailItem{row_idx}Button` via `click_named_button(..., coord_space='raw')`.
     2. Poll `KIND_MAIL_STATUS (9)` until `open_mail_shown == True` and `open_mail_id == row['mail_idx']`, then read `KIND_OPEN_MAIL_ATTACH (11)` (re-check `cod == 0`).
     3. For each populated `attach_slot` in `attachments`: left-click `OpenMailAttachmentButton{attach_slot}` via `click_named_button(..., coord_space='raw')`, brief settle (`0.25–0.40s`), and stop early once `bag_items - bags_before >= expected_item_count` (or `OpenMailFrame` auto-closes when the last item on a bodyless mail is looted).
     4. If `OpenMailFrame` remains shown after looting attachments, click `OpenMailCloseButton` (`open_close_x, open_close_y`).
   - If no matching rows remain on the current page and `next_xy != (0, 0)`, click `InboxNextPageButton` (`click_named_button`) and repeat up to `max_passes`.
   - When `close_mail_after=True`: click `InboxCloseButton` (`close_x, close_y`, gated by `mouse_focus_hash == name_hash('InboxCloseButton')`), falling back to `_tap_key_unoccluded(runtime, VK_ESCAPE)` if needed — **0 `/run CloseMail()CloseAllBags()`**.
3. Preserve return dict shape (`ok, reason, bags_before, bags_after, items_looted, passes, elapsed_s, state`) and keep `build_mailbox_loot_lua` only as deprecated/legacy helper (gated behind explicit `scanner_mode='chat_run'` and blocked if `is_chat_typing_disabled()`).

### C. `batch_equip_items` (lines 4492–4569)
1. Add `_EquipControlProbe(ReadOnlyLuaMerchantScanner)` (`ACCEPTED_KINDS = (12, 13, 14, 3)`, default `scanner_mode='builtin_addon'`):
   - `read_status()` -> `KIND_EQUIP_STATUS (12)`.
   - `read_paperdoll()` -> collects `KIND_PAPERDOLL_PAGE (13)` pages `1..3` -> `{slot_id: {item_id, raw_xy}}` for slots `1..19`.
   - `read_equippable_bag_items()` -> collects `KIND_EQUIP_BAG_PAGE (14)` pages `1..total_pages` -> list of `{bag, slot, frame_idx, item_idx, raw_xy, item_id, locked}`.
2. **Zero-chat equip flow** (replaces `Q`/`E`/`verify` chat commands):
   - **Pre-close safety (`close_ui_first=True`)**: If `MailFrame` or `MerchantFrame` is open, close via `InboxCloseButton`/`MerchantFrameCloseButton` or `VK_ESCAPE`; assert `not merchant_shown and not mail_shown` before ever right-clicking a bag item (prevents accidental vendor sell / mail attach!).
   - **Wake CharacterFrame**: Tap `VK_C` (`0x43`) if `not char_shown` (opens `CharacterFrame` at top-left, clear of both pixel strips, waking kinds `12/13/14`). Confirm `paperdoll_shown == True`.
   - **Idempotent skip**: Read `paperdoll`; skip `(iid, slot)` already equipped in the target slot (or any slot if `slot is None`, accounting for duplicate item IDs if needed).
   - **Bag-grouped execution** (open **one bag at a time** via `bag_bar_coords` / `_toggle_bag_via_bar`, closing it after equipping its items to avoid telemetry occlusion):
     - Locate `(iid, target_slot)` in `read_equippable_bag_items()` (ensure `not locked` and `raw_xy != (0, 0)`).
     - **Case 1 (`target_slot is None`, auto-equip)**: Right-click `ContainerFrame{frame_idx}Item{item_idx}` via `click_named_button(..., button='right', coord_space='raw')`.
     - **Case 2 (`target_slot in 1..19`, explicit dual ring/trinket/weapon)**:
       1. Left-click `ContainerFrame{frame_idx}Item{item_idx}` to pick up onto cursor; confirm `cursor_type == 1 and cursor_item_id == iid` via `KIND_EQUIP_STATUS (12)`.
       2. Left-click `PAPERDOLL_SLOT_WIDGETS[target_slot]` using exact `paperdoll[target_slot]['raw_xy']` via `click_named_button(..., button='left', coord_space='raw')`.
     - **BoE confirmation (zero chat)**: Poll `KIND_EQUIP_STATUS (12)` briefly (`~0.25s`); if `popup_shown and popup_xy != (0, 0)`, left-click `StaticPopup1Button1` at exact `popup_xy` via `click_named_button(..., coord_space='raw')`.
     - **Stuck-cursor recovery**: If `cursor_type == 1` persists after equipping (e.g. level/class restriction), click the original bag slot (or press `VK_ESCAPE` only after returning item) so the cursor is never left holding gear.
   - **Zero-chat verification (`verify_equipped=True`)**: Re-read `read_paperdoll()` (`KIND_PAPERDOLL_PAGE (13)`) and assert every `(iid, slot)` is present in `worn_slots` (for explicit `slot`, `worn[slot] == iid`; for auto, `iid in worn.values()`).
   - **Cleanup**: Close any bag opened during equip and tap `VK_C` to close `CharacterFrame` if opened by this call.
3. **Caller & Test Updates**:
   - `loot_mail_and_equip_items` automatically becomes 100% zero-chat once both callees default to `scanner_mode='builtin_addon'`.
   - Update `scripts/test_named_trainer.py` (add builtin packet decode tests for kinds `6/7/8`) and `scripts/test_phase2_p0.py` (add zero-chat pixel-strip tests for `loot_mailbox_attachments` & `batch_equip_items`; pass `scanner_mode='chat_run'` only on tests explicitly verifying legacy command builders).

---

## 4. Edge Cases, Risks & `scripts/probe_wotlk_static_check.py` Verification

### Key Edge Cases & Mitigations
1. **WotLK 3.3.5a `Button:IsEnabled()` truthiness trap**: Returns `1` or `0` (not `bool`). In Lua, `0` is truthy — `WowProbeTown.lua` **must** check `btn:IsEnabled() == 1` for `InboxPrevPageButton` / `InboxNextPageButton` (and `ClassTrainerTrainButton`), never `if btn:IsEnabled() then`.
2. **Nil-safe `GetInboxHeaderInfo` / `GetTrainerServiceCost`**: `hasItem` (return #8) is `nil` when empty; `serviceSubText` (rank) is `nil` for rankless spells; `GetTrainerSelectionIndex()` can be `0`/`nil`. Always coerce with `tonumber(...) or 0` / `or ""`.
3. **C.O.D. mail guard**: Never click attachments on a mail with `cod > 0` (`select(6, GetInboxHeaderInfo(i))`), avoiding accidental gold drain.
4. **Right-click safety during `batch_equip_items`**: Always verify `merchant_shown == 0 and mail_shown == 0` in `KIND_EQUIP_STATUS` before right-clicking any bag slot.
5. **Trainer `ClassTrainerSkill{r}` vs scroll offset**: In `Blizzard_TrainerUI`, visible rows map `row = service_idx - scroll_offset` (`1..11`), and `ClassTrainerTrainButton` is disabled if `already_known`/insufficient money. Always confirm `selected_idx == target_idx` after clicking `ClassTrainerSkill{row}` before clicking `ClassTrainerTrainButton`.
6. **UTF-8 multi-byte subject truncation**: Truncating `subject` at 60 raw bytes in `KIND_MAIL_ROW` can split a trailing 3-byte zhCN UTF-8 codepoint; Python must decode with `errors='ignore'` (and/or Lua backs off continuation bytes `0x80..0xBF` at the cut boundary).
7. **Equipped item cache / `IsEquippableItem`**: Items in bags are normally cached, but fallback `select(9, GetItemInfo(id)) ~= ""` ensures no false misses; keep `KIND_BAG_PAGE (2)` completely unchanged so merchant/HR-001 behavior never regresses.
8. **Empty `OpenMailFrame` auto-close & item-locked slots**: Looting the last attachment on a bodyless mail immediately closes `OpenMailFrame` (treat `open_mail_shown == 0` mid-mail as completion, not an error); wait briefly if a bag slot reports `locked == 1` between equips.

### Additions to `scripts/probe_wotlk_static_check.py`
Extend `FORBIDDEN` and add a dedicated `check_town_source(town_text)` check run in `main()`:
1. **Expand `FORBIDDEN` regexes** (scanned across `WowProbeWotLK.lua`, `WowProbeLive.lua`, and `WowProbeTown.lua`):
   - `\bBuyTrainerService\b`, `\bSelectTrainerService\b`
   - `\bAutoLootMailItem\b`, `\bTakeInboxItem\b`, `\bTakeInboxMoney\b`, `\bDeleteInboxItem\b`, `\bCloseMail\b`, `\bCloseAllBags\b`
   - `\bEquipCursorItem\b`, `\bAutoEquipCursorItem\b`, `\bEquipPendingItem\b`, `\bEquipItemByName\b`
   - `:\s*Click\s*\(` (forbids programmatic widget clicks from any probe addon)
2. **Add `check_town_source(town_text)` invariants**:
   - **Kind sync**: Parse `local KIND_* = <N>` from `WowProbeTown.lua` and assert 1:1 parity with `RO_STRIP_KIND_*` in `scripts/wowclient/town.py` (rejecting collisions with legacy kinds `4, 5`).
   - **3.3.5a anti-patterns**: Reject bare `IsEnabled()` without `== 1` (`:IsEnabled\(\)\s*(then|and|or)`), and reject bare `has_item > 0` / `h > 0` without nil-guard.
   - **Strip width guard**: Verify `frame:SetWidth(W)` and `local CELL = C` satisfy `W // C >= 95` (accommodating max payload `79 B + 10 = 89` cells with margin).
   - **Run verification**: `python scripts/probe_wotlk_static_check.py` (expect `forbidden_hits: 0`, `live_issues: 0`, `ok`) + `python -m unittest scripts/test_named_trainer.py scripts/test_phase2_p0.py` + `WOWCLIENT_NO_CHAT_TYPING=1` end-to-end smoke check.