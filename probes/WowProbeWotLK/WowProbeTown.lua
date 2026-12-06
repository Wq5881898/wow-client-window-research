-- Read-only merchant & bag slot micro-strip probe for WotLK 3.3.5a.
-- Strictly read-only: no item use, repair, spell cast, or chat send APIs.
-- Completely hidden during normal play (0 pixels, 0 overhead); only visible at top-center
-- while MerchantFrame is open, cycling MERCHANT_STATUS -> BAG_BAR -> open bag grey-item pages
-- using the Cyan-Yellow-Red ... Cyan protocol (RO_STRIP_MAGIC = 0x5A) decoded by wowclient.town.

local MAGIC = 90
local KIND_MERCHANT_STATUS = 1
local KIND_BAG_PAGE = 2
local KIND_BAG_BAR = 3
local CELL = 8
local TICK_S = 0.25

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

local function is_protected_tooltip_text(txt)
  return txt == ITEM_SOULBOUND or txt == ITEM_BIND_QUEST or txt == ITEM_CONJURED
end

local function is_bag_item_bound(bag, slot)
  tooltip:SetOwner(WorldFrame, "ANCHOR_NONE")
  tooltip:SetBagItem(bag, slot)
  for i = 1, tooltip:NumLines() do
    local line = _G["WowProbeTownTooltipTextLeft" .. i]
    if line and is_protected_tooltip_text(line:GetText() or "") then
      return 1
    end
  end
  return 0
end

local function raw_center(widget)
  if not widget or not widget:IsVisible() then return 0, 0 end
  local x, y = widget:GetCenter()
  local s = widget:GetEffectiveScale()
  if not x or not y or not s or s <= 0 then return 0, 0 end
  return math.floor(x * s + 0.5), math.floor(y * s + 0.5)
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

local function item_flags(bag, slot, item_type, locked, readable)
  local is_quest = GetContainerItemQuestInfo and GetContainerItemQuestInfo(bag, slot)
  return ((is_quest or item_type == "Quest") and 1 or 0)
    + (is_bag_item_bound(bag, slot) == 1 and 2 or 0)
    + (item_type == "Consumable" and 4 or 0)
    + (locked and 8 or 0)
    + (readable and 16 or 0)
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
        local _, cnt, locked, _, readable = GetContainerItemInfo(bag, s)
        local _, _, qual, _, _, item_type, _, _, _, _, sell_val = GetItemInfo(link)
        local pack_item = (qual == 0)
        local fl = nil
        if not pack_item and qual == 1 and (sell_val or 0) > 0 and item_type ~= "Quest" and item_type ~= "Consumable" then
          fl = item_flags(bag, s, item_type, locked, readable)
          if fl == 0 then
            pack_item = true
          end
        end
        if pack_item then
          local item_idx = n + 1 - s
          local rx, ry = 0, 0
          if f > 0 then
            rx, ry = raw_center(_G["ContainerFrame" .. f .. "Item" .. item_idx])
          end
          local item_id = tonumber(link:match("item:(%d+)")) or 0
          if fl == nil then
            fl = item_flags(bag, s, item_type, locked, readable)
          end
          push_int(p, s, 1)
          push_int(p, item_idx, 1)
          push_int(p, rx, 2)
          push_int(p, ry, 2)
          push_int(p, item_id, 4)
          push_int(p, cnt or 1, 1)
          push_int(p, sell_val or 0, 4)
          push_int(p, qual, 1)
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

local seq = 0
local elapsed = 0
local queue = {}
local q_idx = 1

local function rebuild_cycle()
  local items = {
    {kind = KIND_MERCHANT_STATUS, payload = build_merchant_status_payload()},
    {kind = KIND_BAG_BAR, payload = build_bag_bar_payload()},
  }
  for b = 0, 4 do
    if (GetContainerNumSlots(b) or 0) > 0 then
      local pages = build_bag_pages(b)
      for _, p in ipairs(pages) do
        items[#items + 1] = {kind = KIND_BAG_PAGE, payload = p}
      end
    end
  end
  queue = items
  q_idx = 1
end

local watcher = CreateFrame("Frame", "WowProbeTownWatcher", UIParent)
watcher:SetScript("OnUpdate", function(_, dt)
  local shown = MerchantFrame and MerchantFrame:IsShown()
  if not shown then
    if frame:IsShown() then
      hide_cells()
      frame:Hide()
      queue = {}
      q_idx = 1
    end
    return
  end
  if not frame:IsShown() then
    frame:Show()
    elapsed = TICK_S
    queue = {}
    q_idx = 1
  end
  elapsed = elapsed + dt
  if elapsed < TICK_S then return end
  elapsed = 0
  if q_idx > #queue or #queue == 0 then
    rebuild_cycle()
  end
  local entry = queue[q_idx]
  q_idx = q_idx + 1
  if entry then
    seq = (seq % 250) + 1
    draw_strip(entry.kind, seq, entry.payload)
  end
end)
