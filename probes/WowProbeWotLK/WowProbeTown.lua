-- Read-only town UI micro-strip probe for WotLK 3.3.5a (merchant, bags, trainer, mail, equip).
-- Strictly read-only: no item mutation, repair, spell action, mail mutation, or chat APIs.
-- Completely hidden during normal play (0 pixels, 0 overhead); only visible at top-center
-- while a tracked town UI frame is open, emitting only the packet families for currently
-- open frames using the Cyan-Yellow-Red ... Cyan protocol (MAGIC = 0x5A).

local MAGIC = 90
local KIND_MERCHANT_STATUS = 1
local KIND_BAG_PAGE = 2
local KIND_BAG_BAR = 3
-- Kinds 4 and 5 remain reserved for legacy strip probes.
local KIND_TRAINER_STATUS = 6
local KIND_TRAINER_PAGE = 7
local KIND_SPELLBOOK_PAGE = 8
local KIND_MAIL_STATUS = 9
local KIND_MAIL_ROW = 10
local KIND_OPEN_MAIL_ATTACH = 11
local KIND_EQUIP_STATUS = 12
local KIND_PAPERDOLL_PAGE = 13
local KIND_EQUIP_BAG_PAGE = 14
local CELL = 8
local TICK_S = 0.12

local frame = CreateFrame("Frame", "WowProbeTownFrame", UIParent)
frame:SetFrameStrata("TOOLTIP")
frame:EnableMouse(false)
frame:SetPoint("TOP", UIParent, "TOP", 0, -8)
frame:SetWidth(760)
frame:SetHeight(CELL)
frame:Hide()

local cells = {}
local tooltip = CreateFrame("GameTooltip", "WowProbeTownTooltip", nil, "GameTooltipTemplate")

local function hide_cells()
  for i = 1, #cells do
    cells[i]:Hide()
  end
end

local function set_cell(i, r, g, b)
  local t = cells[i]
  if not t then
    t = frame:CreateTexture(nil, "OVERLAY")
    t:SetWidth(CELL)
    t:SetHeight(CELL)
    t:SetPoint("TOPLEFT", (i - 1) * CELL, 0)
    cells[i] = t
  end
  t:SetTexture(r, g, b, 1)
  t:Show()
end

local function push_int(buf, val, nbytes)
  local v = math.floor(tonumber(val) or 0)
  if v < 0 then v = 0 end
  for _ = 1, nbytes do
    buf[#buf + 1] = v % 256
    v = math.floor(v / 256)
  end
end

local function append_checksum(buf)
  local c, w = 0, 0
  for i = 1, #buf do
    c = (c + buf[i]) % 256
    w = (w + i * buf[i]) % 65521
  end
  buf[#buf + 1] = c
  buf[#buf + 1] = w % 256
end

local function draw_strip(kind, seq, payload)
  hide_cells()
  local buf = {MAGIC, kind, seq, #payload}
  for i = 1, #payload do
    buf[#buf + 1] = payload[i]
  end
  append_checksum(buf)
  set_cell(1, 0, 1, 1)  -- Cyan
  set_cell(2, 1, 1, 0)  -- Yellow
  set_cell(3, 1, 0, 0)  -- Red
  for i = 1, #buf do
    local v = buf[i] / 255
    set_cell(i + 3, v, v, v)
  end
  set_cell(#buf + 4, 0, 1, 1)  -- Trailing Cyan
end

local function hash32_lower(s)
  if not s then return 0 end
  local h = 0
  for i = 1, #s do
    local b = string.byte(s, i)
    if b >= 65 and b <= 90 then
      b = b + 32
    end
    h = (h * 31 + b) % 4294967291
  end
  return h
end

local function hash16_lower(s)
  if not s then return 0 end
  local h = 0
  for i = 1, #s do
    local b = string.byte(s, i)
    if b >= 65 and b <= 90 then
      b = b + 32
    end
    h = (h * 31 + b) % 65521
  end
  return h
end

local function truncate_utf8(s, max_bytes)
  if not s or #s <= max_bytes then return s or "" end
  local cut = max_bytes
  local nxt = string.byte(s, cut + 1)
  if nxt and nxt >= 128 and nxt <= 191 then
    while cut > 0 do
      local b = string.byte(s, cut)
      cut = cut - 1
      if b < 128 or b >= 192 then
        break
      end
    end
  end
  return string.sub(s, 1, cut)
end

local function is_protected_tooltip_text(txt)
  return txt == ITEM_SOULBOUND or txt == ITEM_BIND_QUEST or txt == ITEM_CONJURED
end

local function is_lockbox_tooltip_text(txt)
  return (LOCKED and txt == LOCKED)
    or txt == "Locked"
    or txt:find("Lockpicking", 1, true) ~= nil
end

local function scan_bag_tooltip(bag, slot)
  local bound, lockpick = 0, 0
  tooltip:SetOwner(WorldFrame, "ANCHOR_NONE")
  tooltip:SetBagItem(bag, slot)
  for i = 1, tooltip:NumLines() do
    local line = _G["WowProbeTownTooltipTextLeft" .. i]
    if line then
      local txt = line:GetText() or ""
      if is_protected_tooltip_text(txt) then
        bound = 1
      end
      if is_lockbox_tooltip_text(txt) then
        lockpick = 1
      end
    end
  end
  return bound, lockpick
end

local function is_bag_item_bound(bag, slot)
  local bound = scan_bag_tooltip(bag, slot)
  return bound
end

local function raw_center(widget)
  if not widget or not widget:IsVisible() then return 0, 0 end
  local x, y = widget:GetCenter()
  local s = widget:GetEffectiveScale()
  if not x or not y or not s or s <= 0 then return 0, 0 end
  return math.floor(x * s + 0.5), math.floor(y * s + 0.5)
end

local function enabled_center(widget)
  if not widget or not widget:IsVisible() then return 0, 0 end
  if widget.IsEnabled then
    if widget:IsEnabled() == 1 then
      return raw_center(widget)
    end
    return 0, 0
  end
  return raw_center(widget)
end

local function open_bag_frame_index(bag)
  for i = 1, 5 do
    local f = _G["ContainerFrame" .. i]
    if f and f:IsShown() and f:GetID() == bag then
      return i
    end
  end
  return 0
end

local function open_bags_mask()
  local mask = 0
  for b = 0, 4 do
    if open_bag_frame_index(b) > 0 then
      mask = mask + (2 ^ b)
    end
  end
  return mask
end

local function item_flags(bag, slot, item_type, locked, readable, lootable, equip_loc)
  local is_quest = GetContainerItemQuestInfo and GetContainerItemQuestInfo(bag, slot)
  local bound, lockpick = scan_bag_tooltip(bag, slot)
  local is_equip = (equip_loc and equip_loc ~= "") and true or false
  local is_openable = (lootable and not is_equip and lockpick == 0) and true or false
  return ((is_quest or item_type == "Quest") and 1 or 0)
    + (bound == 1 and 2 or 0)
    + (item_type == "Consumable" and 4 or 0)
    + (locked and 8 or 0)
    + (readable and 16 or 0)
    + (is_openable and 64 or 0)
    + (lockpick == 1 and 128 or 0)
end

local function build_merchant_status_payload()
  local p = {}
  local shown = MerchantFrame and MerchantFrame:IsShown() and 1 or 0
  local can_rep = CanMerchantRepair and CanMerchantRepair() and 1 or 0
  local rep_cost = GetRepairAllCost and select(1, GetRepairAllCost()) or 0
  push_int(p, shown, 1)
  push_int(p, can_rep, 1)
  push_int(p, rep_cost, 4)
  push_int(p, open_bags_mask(), 1)
  for b = 0, 4 do
    push_int(p, GetContainerNumSlots and GetContainerNumSlots(b) or 0, 1)
  end
  return p
end

local BAG_BAR_NAMES = {
  "MainMenuBarBackpackButton",
  "CharacterBag0Slot",
  "CharacterBag1Slot",
  "CharacterBag2Slot",
  "CharacterBag3Slot",
}

local function build_bag_bar_payload()
  local p = {}
  for _, name in ipairs(BAG_BAR_NAMES) do
    local x, y = raw_center(_G[name])
    push_int(p, x, 2)
    push_int(p, y, 2)
  end
  return p
end

-- Hearthstone (6948), Mana Gems & Conjured Water/Food (sell_val == 0, qual == 1): emit in
-- KIND_BAG_PAGE so zero-chat Hearthstone casting & action-bar alignment can locate them in
-- bags 0..4 (still hard-protected from vendor selling by sell_val == 0, ITEM_SOULBOUND /
-- ITEM_CONJURED bound flag, and Python DEFAULT_PROTECTED_ITEM_IDS).
local ACTION_BAR_CONSUMABLE_IDS = {
  [6948] = true, -- Hearthstone
  [5514] = true, [5513] = true, [8007] = true, [8008] = true, [22044] = true, [33312] = true,
  [5350] = true, [2288] = true, [2136] = true, [3772] = true, [8077] = true, [8078] = true,
  [8079] = true, [30703] = true, [22018] = true, [34062] = true, [43518] = true, [43523] = true,
  [5349] = true, [1113] = true, [1114] = true, [1487] = true, [8075] = true, [8076] = true,
  [22895] = true, [22019] = true,
}

-- Known 1-60 (and WotLK) unlocked loot bags/clams (often sell_val == 0) so they are
-- always emitted in KIND_BAG_PAGE alongside live GetContainerItemInfo 6th-return `lootable`.
local KNOWN_OPENABLE_CONTAINER_IDS = {
  [20768] = true, -- Oozing Bag
  [20767] = true, -- Scum Covered Bag
  [20766] = true, -- Slimy Bag
  [5523]  = true, -- Small Barnacled Clam
  [5524]  = true, -- Thick-shelled Clam
  [7973]  = true, -- Big-mouth Clam
  [24476] = true, -- Jaggal Clam
  [36781] = true, -- Darkwater Clam
}

local function build_bag_pages(bag)
  local pages = {}
  local f = open_bag_frame_index(bag)
  local n = GetContainerNumSlots and GetContainerNumSlots(bag) or 0
  local cx, cy = 0, 0
  if f > 0 then
    cx, cy = raw_center(_G["ContainerFrame" .. f .. "CloseButton"])
  end
  local s0 = 1
  for _ = 1, 20 do
    local p = {bag, f, 0, 0, 0, 0}
    push_int(p, cx, 2)
    push_int(p, cy, 2)
    local k, next_s, non_grey = 0, 0, 0
    for s = s0, n do
      local link = GetContainerItemLink and GetContainerItemLink(bag, s)
      if link then
        local _, cnt, locked, _, readable, lootable = GetContainerItemInfo(bag, s)
        local _, _, qual, _, _, item_type, _, _, equip_loc, _, sell_val = GetItemInfo(link)
        local item_id = tonumber(link:match("item:(%d+)")) or 0
        local is_known_container = (item_id > 0 and KNOWN_OPENABLE_CONTAINER_IDS[item_id]) and true or false
        local pack_item = (qual ~= nil and qual <= 3 and (sell_val or 0) > 0)
          or (qual == 0)
          or (lootable and true or false)
          or is_known_container
          or (item_id > 0 and ACTION_BAR_CONSUMABLE_IDS[item_id])
        local fl = nil
        if pack_item then
          local item_idx = n + 1 - s
          local rx, ry = 0, 0
          if f > 0 then
            rx, ry = raw_center(_G["ContainerFrame" .. f .. "Item" .. item_idx])
          end
          if fl == nil then
            fl = item_flags(bag, s, item_type, locked, readable, lootable, equip_loc)
          end
          push_int(p, s, 1)
          push_int(p, item_idx, 1)
          push_int(p, rx, 2)
          push_int(p, ry, 2)
          push_int(p, item_id, 4)
          push_int(p, cnt or 1, 1)
          push_int(p, sell_val or 0, 4)
          push_int(p, qual or 1, 1)
          push_int(p, fl, 1)
          k = k + 1
          if k > 2 and s < n then
            next_s = s + 1
            break
          end
        else
          non_grey = non_grey + 1
        end
      end
    end
    p[3] = next_s
    p[4] = k
    p[5] = k + non_grey
    p[6] = non_grey
    pages[#pages + 1] = p
    if next_s == 0 or next_s <= s0 then
      break
    end
    s0 = next_s
  end
  return pages
end

local function trainer_status_code(service_type)
  if service_type == "available" then return 0 end
  if service_type == "unavailable" then return 1 end
  if service_type == "used" then return 2 end
  return 3
end

local function append_trainer_packets(items)
  local open_flag = (ClassTrainerFrame and ClassTrainerFrame:IsShown()) and 1 or 0
  local num_services = GetNumTrainerServices and (tonumber((GetNumTrainerServices())) or 0) or 0
  local scroll_offset = 0
  if FauxScrollFrame_GetOffset and ClassTrainerListScrollFrame then
    scroll_offset = tonumber((FauxScrollFrame_GetOffset(ClassTrainerListScrollFrame))) or 0
  end
  local selected_idx = GetTrainerSelectionIndex and (tonumber((GetTrainerSelectionIndex())) or 0) or 0
  local selected_cost = 0
  if selected_idx > 0 and GetTrainerServiceCost then
    selected_cost = tonumber((select(1, GetTrainerServiceCost(selected_idx))) or 0) or 0
  end

  local services = {}
  if GetTrainerServiceInfo then
    for i = 1, num_services do
      local sname, srank, stype = GetTrainerServiceInfo(i)
      if stype ~= "header" and sname and sname ~= "" then
        local cost = GetTrainerServiceCost and (tonumber((select(1, GetTrainerServiceCost(i))) or 0) or 0) or 0
        services[#services + 1] = {
          i,
          trainer_status_code(stype),
          hash32_lower(sname),
          hash16_lower(srank or ""),
          cost,
        }
      end
    end
  end

  local trainer_pages = {}
  local per_trainer_page = 5
  local total_tpages = math.max(1, math.ceil(#services / per_trainer_page))
  if total_tpages > 255 then total_tpages = 255 end
  for p_idx = 1, total_tpages do
    local first_i = (p_idx - 1) * per_trainer_page + 1
    local last_i = math.min(#services, first_i + per_trainer_page - 1)
    local cnt = (last_i >= first_i) and (last_i - first_i + 1) or 0
    local p = {}
    push_int(p, p_idx, 1)
    push_int(p, total_tpages, 1)
    push_int(p, cnt, 1)
    for k = first_i, last_i do
      local e = services[k]
      push_int(p, e[1], 2)
      push_int(p, e[2], 1)
      push_int(p, e[3], 4)
      push_int(p, e[4], 2)
      push_int(p, e[5], 4)
    end
    trainer_pages[#trainer_pages + 1] = p
  end

  local spells = {}
  local spell_digest = 0
  local n_tabs = GetNumSpellTabs and (tonumber((GetNumSpellTabs())) or 0) or 0
  if GetSpellTabInfo and GetSpellName then
    for t = 1, n_tabs do
      local _, _, tab_off, tab_cnt = GetSpellTabInfo(t)
      local o = tonumber(tab_off) or 0
      local c = tonumber(tab_cnt) or 0
      for i = o + 1, o + c do
        local n, r = GetSpellName(i, BOOKTYPE_SPELL)
        if n and n ~= "" then
          local nh = hash32_lower(n)
          local rh = hash16_lower(r or "")
          spells[#spells + 1] = {nh, rh}
          spell_digest = (spell_digest * 31 + nh + rh) % 4294967291
        end
      end
    end
  end

  local spell_pages = {}
  local per_spell_page = 12
  local total_spages = math.max(1, math.ceil(#spells / per_spell_page))
  if total_spages > 255 then total_spages = 255 end
  for p_idx = 1, total_spages do
    local first_i = (p_idx - 1) * per_spell_page + 1
    local last_i = math.min(#spells, first_i + per_spell_page - 1)
    local cnt = (last_i >= first_i) and (last_i - first_i + 1) or 0
    local p = {}
    push_int(p, p_idx, 1)
    push_int(p, total_spages, 1)
    push_int(p, cnt, 1)
    for k = first_i, last_i do
      local e = spells[k]
      push_int(p, e[1], 4)
      push_int(p, e[2], 2)
    end
    spell_pages[#spell_pages + 1] = p
  end

  local st = {}
  local train_x, train_y = enabled_center(ClassTrainerTrainButton)
  local up_x, up_y = raw_center(ClassTrainerListScrollFrameScrollBarScrollUpButton)
  local down_x, down_y = raw_center(ClassTrainerListScrollFrameScrollBarScrollDownButton)
  local close_x, close_y = raw_center(ClassTrainerFrameCloseButton)
  push_int(st, open_flag, 1)
  push_int(st, num_services, 2)
  push_int(st, scroll_offset, 2)
  push_int(st, selected_idx, 2)
  push_int(st, selected_cost, 4)
  push_int(st, train_x, 2)
  push_int(st, train_y, 2)
  push_int(st, up_x, 2)
  push_int(st, up_y, 2)
  push_int(st, down_x, 2)
  push_int(st, down_y, 2)
  push_int(st, close_x, 2)
  push_int(st, close_y, 2)
  push_int(st, total_tpages, 1)
  push_int(st, total_spages, 1)
  push_int(st, #spells, 2)
  push_int(st, spell_digest, 4)
  for r = 1, 11 do
    local rx, ry = raw_center(_G["ClassTrainerSkill" .. r])
    push_int(st, rx, 2)
    push_int(st, ry, 2)
  end

  items[#items + 1] = {kind = KIND_TRAINER_STATUS, payload = st}
  for _, p in ipairs(trainer_pages) do
    items[#items + 1] = {kind = KIND_TRAINER_PAGE, payload = p}
  end
  for _, p in ipairs(spell_pages) do
    items[#items + 1] = {kind = KIND_SPELLBOOK_PAGE, payload = p}
  end
end

local function append_mail_packets(items)
  local mail_open = (MailFrame and MailFrame:IsShown()) and 1 or 0
  local open_mail_shown = (OpenMailFrame and OpenMailFrame:IsShown()) and 1 or 0
  local num_items, total_items = 0, 0
  if GetInboxNumItems then
    local n, t = GetInboxNumItems()
    num_items = tonumber(n) or 0
    total_items = tonumber(t) or num_items
  end
  local page_num = (InboxFrame and (tonumber(InboxFrame.pageNum) or 1)) or 1
  if page_num < 1 then page_num = 1 end
  local open_mail_id = 0
  if open_mail_shown == 1 and InboxFrame then
    open_mail_id = tonumber(InboxFrame.openMailID) or 0
  end
  local first_idx = (page_num - 1) * 7 + 1
  local visible_rows = 0
  if num_items >= first_idx then
    visible_rows = math.min(7, num_items - first_idx + 1)
  end

  local prev_x, prev_y = enabled_center(InboxPrevPageButton)
  local next_x, next_y = enabled_center(InboxNextPageButton)
  local close_x, close_y = raw_center(InboxCloseButton)
  local open_close_x, open_close_y = raw_center(OpenMailCloseButton)
  local open_money_x, open_money_y = raw_center(OpenMailMoneyButton)

  local st = {}
  push_int(st, mail_open, 1)
  push_int(st, open_mail_shown, 1)
  push_int(st, num_items, 2)
  push_int(st, total_items, 2)
  push_int(st, page_num, 1)
  push_int(st, open_mail_id, 2)
  push_int(st, visible_rows, 1)
  push_int(st, prev_x, 2)
  push_int(st, prev_y, 2)
  push_int(st, next_x, 2)
  push_int(st, next_y, 2)
  push_int(st, close_x, 2)
  push_int(st, close_y, 2)
  push_int(st, open_close_x, 2)
  push_int(st, open_close_y, 2)
  push_int(st, open_money_x, 2)
  push_int(st, open_money_y, 2)
  items[#items + 1] = {kind = KIND_MAIL_STATUS, payload = st}

  for row_idx = 1, visible_rows do
    local mail_idx = first_idx + row_idx - 1
    local subject, money, cod, has_item = "", 0, 0, 0
    if GetInboxHeaderInfo then
      local _, _, _, subj, mny, cval, _, hitem = GetInboxHeaderInfo(mail_idx)
      subject = subj or ""
      money = tonumber(mny) or 0
      cod = tonumber(cval) or 0
      has_item = tonumber(hitem) or 0
    end
    if has_item > 255 then has_item = 255 end
    local bx, by = raw_center(_G["MailItem" .. row_idx .. "Button"])
    local subj_cut = truncate_utf8(subject, 60)
    local row_p = {}
    push_int(row_p, mail_idx, 2)
    push_int(row_p, row_idx, 1)
    push_int(row_p, has_item, 1)
    push_int(row_p, money, 4)
    push_int(row_p, cod, 4)
    push_int(row_p, bx, 2)
    push_int(row_p, by, 2)
    push_int(row_p, #subj_cut, 1)
    for i = 1, #subj_cut do
      row_p[#row_p + 1] = string.byte(subj_cut, i)
    end
    items[#items + 1] = {kind = KIND_MAIL_ROW, payload = row_p}
  end

  if open_mail_shown == 1 then
    local cod = 0
    if open_mail_id > 0 and GetInboxHeaderInfo then
      cod = tonumber((select(6, GetInboxHeaderInfo(open_mail_id))) or 0) or 0
    end
    local attach_mask = 0
    local entries = {}
    if open_mail_id > 0 and GetInboxItem then
      for a = 1, 12 do
        local item_name = select(1, GetInboxItem(open_mail_id, a))
        if item_name then
          attach_mask = attach_mask + (2 ^ (a - 1))
          local ax, ay = raw_center(_G["OpenMailAttachmentButton" .. a])
          entries[#entries + 1] = {a, ax, ay}
        end
      end
    end
    local ap = {}
    push_int(ap, open_mail_id, 2)
    push_int(ap, cod, 4)
    push_int(ap, attach_mask, 2)
    push_int(ap, #entries, 1)
    for _, e in ipairs(entries) do
      push_int(ap, e[1], 1)
      push_int(ap, e[2], 2)
      push_int(ap, e[3], 2)
    end
    items[#items + 1] = {kind = KIND_OPEN_MAIL_ATTACH, payload = ap}
  end
end

local PAPERDOLL_SLOT_NAMES = {
  "CharacterHeadSlot",
  "CharacterNeckSlot",
  "CharacterShoulderSlot",
  "CharacterShirtSlot",
  "CharacterChestSlot",
  "CharacterWaistSlot",
  "CharacterLegsSlot",
  "CharacterFeetSlot",
  "CharacterWristSlot",
  "CharacterHandsSlot",
  "CharacterFinger0Slot",
  "CharacterFinger1Slot",
  "CharacterTrinket0Slot",
  "CharacterTrinket1Slot",
  "CharacterBackSlot",
  "CharacterMainHandSlot",
  "CharacterSecondaryHandSlot",
  "CharacterRangedSlot",
  "CharacterTabardSlot",
}

local function is_equippable_item(item_id, link)
  if IsEquippableItem and IsEquippableItem(item_id) then
    return true
  end
  if GetItemInfo then
    local equip_loc = select(9, GetItemInfo(link or item_id))
    if equip_loc and equip_loc ~= "" then
      return true
    end
  end
  return false
end

local function build_equip_status_payload()
  local char_shown = (CharacterFrame and CharacterFrame:IsShown()) and 1 or 0
  local paperdoll_shown = (PaperDollFrame and PaperDollFrame:IsVisible()) and 1 or 0
  local merchant_shown = (MerchantFrame and MerchantFrame:IsShown()) and 1 or 0
  local mail_shown = (MailFrame and MailFrame:IsShown()) and 1 or 0
  local popup_shown = (StaticPopup1 and StaticPopup1:IsVisible()) and 1 or 0
  local popup_x, popup_y = 0, 0
  if popup_shown == 1 then
    popup_x, popup_y = raw_center(StaticPopup1Button1)
  end
  local cursor_type, cursor_item_id = 0, 0
  if GetCursorInfo then
    local ctype, c1 = GetCursorInfo()
    if ctype == "item" then
      cursor_type = 1
      cursor_item_id = tonumber(c1) or 0
    elseif ctype ~= nil then
      cursor_type = 2
    end
  end
  local ccx, ccy = raw_center(CharacterFrameCloseButton)

  local p = {}
  push_int(p, char_shown, 1)
  push_int(p, paperdoll_shown, 1)
  push_int(p, merchant_shown, 1)
  push_int(p, mail_shown, 1)
  push_int(p, popup_shown, 1)
  push_int(p, popup_x, 2)
  push_int(p, popup_y, 2)
  push_int(p, cursor_type, 1)
  push_int(p, cursor_item_id, 4)
  push_int(p, open_bags_mask(), 1)
  for b = 0, 4 do
    push_int(p, GetContainerNumSlots and GetContainerNumSlots(b) or 0, 1)
  end
  push_int(p, ccx, 2)
  push_int(p, ccy, 2)
  return p
end

local function append_paperdoll_pages(items)
  local ranges = {{1, 8}, {9, 16}, {17, 19}}
  for page_idx = 1, 3 do
    local s0, s1 = ranges[page_idx][1], ranges[page_idx][2]
    local p = {}
    push_int(p, page_idx, 1)
    push_int(p, 3, 1)
    push_int(p, s1 - s0 + 1, 1)
    for slot_id = s0, s1 do
      local raw_worn = GetInventoryItemID and GetInventoryItemID("player", slot_id) or nil
      local worn_id = tonumber(raw_worn) or 0
      local rx, ry = raw_center(_G[PAPERDOLL_SLOT_NAMES[slot_id]])
      push_int(p, slot_id, 1)
      push_int(p, worn_id, 4)
      push_int(p, rx, 2)
      push_int(p, ry, 2)
    end
    items[#items + 1] = {kind = KIND_PAPERDOLL_PAGE, payload = p}
  end
end

local function append_equip_bag_pages(items)
  local equip_items = {}
  for b = 0, 4 do
    local raw_n = GetContainerNumSlots and GetContainerNumSlots(b) or nil
    local n = tonumber(raw_n) or 0
    local f = open_bag_frame_index(b)
    for s = 1, n do
      local link = GetContainerItemLink and GetContainerItemLink(b, s)
      local raw_iid = GetContainerItemID and GetContainerItemID(b, s) or nil
      local item_id = tonumber(raw_iid) or 0
      if item_id == 0 and link then
        item_id = tonumber(link:match("item:(%d+)")) or 0
      end
      if item_id > 0 and is_equippable_item(item_id, link) then
        local locked = false
        if GetContainerItemInfo then
          local _, _, lck = GetContainerItemInfo(b, s)
          locked = lck and true or false
        end
        local item_idx = n + 1 - s
        local rx, ry = 0, 0
        if f > 0 then
          rx, ry = raw_center(_G["ContainerFrame" .. f .. "Item" .. item_idx])
        end
        equip_items[#equip_items + 1] = {b, s, f, item_idx, rx, ry, item_id, locked and 1 or 0}
      end
    end
  end

  local per_page = 5
  local total_pages = math.max(1, math.ceil(#equip_items / per_page))
  if total_pages > 255 then total_pages = 255 end
  for page_idx = 1, total_pages do
    local first_i = (page_idx - 1) * per_page + 1
    local last_i = math.min(#equip_items, first_i + per_page - 1)
    local cnt = (last_i >= first_i) and (last_i - first_i + 1) or 0
    local p = {}
    push_int(p, page_idx, 1)
    push_int(p, total_pages, 1)
    push_int(p, cnt, 1)
    for k = first_i, last_i do
      local e = equip_items[k]
      push_int(p, e[1], 1)
      push_int(p, e[2], 1)
      push_int(p, e[3], 1)
      push_int(p, e[4], 1)
      push_int(p, e[5], 2)
      push_int(p, e[6], 2)
      push_int(p, e[7], 4)
      push_int(p, e[8], 1)
    end
    items[#items + 1] = {kind = KIND_EQUIP_BAG_PAGE, payload = p}
  end
end

local seq = 0
local elapsed = 0
local queue = {}
local q_idx = 1
local last_ui_mask = 0

local function active_ui_flags()
  local merchant_open = (MerchantFrame and MerchantFrame:IsShown()) and true or false
  local trainer_open = (ClassTrainerFrame and ClassTrainerFrame:IsShown()) and true or false
  local mail_open = (MailFrame and MailFrame:IsShown()) and true or false
  local open_mail_open = (OpenMailFrame and OpenMailFrame:IsShown()) and true or false
  local char_open = (CharacterFrame and CharacterFrame:IsShown()) and true or false
  local popup_open = (StaticPopup1 and StaticPopup1:IsVisible()) and true or false
  local bags_open = open_bags_mask() > 0
  local mask = (merchant_open and 1 or 0)
    + (trainer_open and 2 or 0)
    + (mail_open and 4 or 0)
    + (open_mail_open and 8 or 0)
    + (char_open and 16 or 0)
    + (popup_open and 32 or 0)
    + (bags_open and 64 or 0)
  return merchant_open, trainer_open, mail_open, char_open, popup_open, bags_open, mask
end

local function rebuild_cycle(merchant_open, trainer_open, mail_open, char_open, popup_open, bags_open)
  local items = {}
  local emitted_bag_bar = false

  if merchant_open or bags_open then
    items[#items + 1] = {kind = KIND_MERCHANT_STATUS, payload = build_merchant_status_payload()}
    items[#items + 1] = {kind = KIND_BAG_BAR, payload = build_bag_bar_payload()}
    emitted_bag_bar = true
    for b = 0, 4 do
      if (GetContainerNumSlots(b) or 0) > 0 then
        local pages = build_bag_pages(b)
        for _, p in ipairs(pages) do
          items[#items + 1] = {kind = KIND_BAG_PAGE, payload = p}
        end
      end
    end
  end

  if trainer_open then
    append_trainer_packets(items)
  end

  if mail_open then
    append_mail_packets(items)
  end

  if char_open or popup_open then
    items[#items + 1] = {kind = KIND_EQUIP_STATUS, payload = build_equip_status_payload()}
    if char_open then
      append_paperdoll_pages(items)
      if not emitted_bag_bar then
        items[#items + 1] = {kind = KIND_BAG_BAR, payload = build_bag_bar_payload()}
      end
      append_equip_bag_pages(items)
    end
  end

  queue = items
  q_idx = 1
end

local watcher = CreateFrame("Frame", "WowProbeTownWatcher", UIParent)
watcher:SetScript("OnUpdate", function(_, dt)
  local merchant_open, trainer_open, mail_open, char_open, popup_open, bags_open, ui_mask = active_ui_flags()
  local shown = merchant_open or trainer_open or mail_open or char_open or popup_open or bags_open
  if not shown then
    if frame:IsShown() then
      hide_cells()
      frame:Hide()
      queue = {}
      q_idx = 1
      last_ui_mask = 0
    end
    return
  end
  if not frame:IsShown() then
    frame:Show()
    elapsed = TICK_S
    queue = {}
    q_idx = 1
    last_ui_mask = ui_mask
  elseif ui_mask ~= last_ui_mask then
    last_ui_mask = ui_mask
    queue = {}
    q_idx = 1
    elapsed = TICK_S
  end
  elapsed = elapsed + dt
  if elapsed < TICK_S then return end
  elapsed = 0
  if q_idx > #queue or #queue == 0 then
    rebuild_cycle(merchant_open, trainer_open, mail_open, char_open, popup_open, bags_open)
  end
  local entry = queue[q_idx]
  q_idx = q_idx + 1
  if entry then
    seq = (seq % 250) + 1
    draw_strip(entry.kind, seq, entry.payload)
  end
end)
